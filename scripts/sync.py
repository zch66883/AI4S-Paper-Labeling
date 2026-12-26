"""Single-branch Git transactions. Never stage or check out files in the user's worktree."""
import hashlib
import json
import os
import random
import re
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from cache import Metadata
from common import ROOT, manifest, require, result_path, state_path, workspace
from monitor import board, inspect

MAIN = "refs/heads/main"
INPUTS = ["config.json", "rules", "scripts"]
TRANSIENT = (b"ssl_error_syscall", b"connection reset", b"early eof", b"unexpected disconnect",
             b"could not resolve host", b"failed to connect", b"operation timed out",
             b"curl 18 ", b"curl 56 ", b"curl 92 ", b"error: 502", b"error: 503", b"error: 504",
             b"error: 408", b"error: 429", b"error: 500", b"could not resolve proxy",
             b"network is unreachable", b"connection timed out", b"broken pipe", b"tls connection",
             b"empty reply from server", b"remote end hung up unexpectedly", b"unexpected eof",
             b"connection refused", b"recv failure", b"couldn't connect to server")
RECOVERY_SECONDS = 300
READ_RETRIES = 5
# A compare-and-swap mismatch or a competing .lock file on a local fetch
# destination. Exclude broken refs, directory/file collisions and unrelated locks.
REF_RACE = re.compile(
    rb"^error: (?:cannot lock ref|cannot update ref) '(refs/remotes/origin/main|refs/ai4s/[0-9a-f]{32})': "
    rb"(?:is at [0-9a-f]+ but expected [0-9a-f]+|reference already exists|"
    rb"unable to create '[^\n]*?/\1\.lock': file exists)[.]?$", re.MULTILINE)
DENIED = (b"authentication failed", b"permission denied", b"error: 401", b"error: 403",
          b"repository not found", b"certificate problem", b"could not read username",
          b"access denied", b"invalid username or token")


class NetworkError(RuntimeError):
    """A recoverable read or transport interruption, distinct from permissions errors."""


class NetworkTimeout(RuntimeError):
    pass


def failure(stderr):
    """Only return known literals. Raw stderr may include credentials or hook output."""
    text = stderr.lower()
    for marker in DENIED:
        if marker in text:
            return "access", marker.decode()
    for marker in TRANSIENT:
        if marker in text:
            return "network", marker.decode().strip()
    if b"commit graph file but not in the object database" in text:
        return "object_race", "commit graph mismatch"
    race = REF_RACE.search(text)
    if race:
        return "ref_conflict", "origin/main" if race[1].endswith(b"/main") else "private_ref"
    if b"non-fast-forward" in text or b"(fetch first)" in text:
        return "push_conflict", "remote advanced"
    return "git_error", "unclassified"


def temporary(stderr):
    return failure(stderr)[0] == "network"


def sync_log(source, command, event, attempt, code=None, category=None, detail=None, delay=None):
    # One append per record across processes. Diagnostics must never abort a task.
    try:
        folder = ROOT / ".local"
        folder.mkdir(mode=0o700, exist_ok=True)
        record = dict(time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                      pid=os.getpid(), source=source, command=command, event=event,
                      attempt=attempt, code=code, category=category, detail=detail,
                      delay_seconds=round(delay, 3) if delay is not None else None)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(folder / "sync.jsonl", flags, 0o600)
        try:
            os.write(fd, (json.dumps(record) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def git(*args, data=None, env=None, check=True, until=None, source="git"):
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    # Never borrow the launcher's object store, alternate repositories or index.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        e.pop(key, None)
    if env:
        e.update(env)
    # Also cover lazy fetch subprocesses and commands other than explicit fetch.
    opts = ["-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "gc.autoDetach=false",
            "-c", "maintenance.autoDetach=false", "-c", "push.followTags=false"]
    # Only retry reads. Repo.change verifies the remote history after an uncertain push.
    cmd = args[0]
    reading = cmd in ("fetch", "cat-file")
    deadline = min(time.monotonic() + 150, until if until is not None else float("inf"))
    read_retries = net_retries = 0
    while True:
        attempt = 1 + read_retries + net_retries
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sync_log(source, cmd, "failed", attempt, category="timeout", detail="deadline")
            raise NetworkTimeout("等待同步恢复超时")
        try:
            p = subprocess.run(["git", *opts, *args], cwd=ROOT, env=e, input=data, capture_output=True,
                               timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            sync_log(source, cmd, "failed", attempt, category="timeout", detail="git timeout")
            if reading:
                raise NetworkError("GitHub 读取超时") from exc
            raise
        if not p.returncode:
            if attempt > 1:
                sync_log(source, cmd, "recovered", attempt, code=0)
            return p

        category, detail = failure(p.stderr)
        delay = None
        if ((cmd == "fetch" and category == "ref_conflict") or
                (reading and category == "object_race")) and read_retries < READ_RETRIES:
            delay = random.uniform(.4, .6) * (2 ** read_retries)
            read_retries += 1
        elif reading and category == "network" and net_retries < 2:
            net_retries += 1
            delay = net_retries
        if delay is not None and time.monotonic() + delay < deadline:
            sync_log(source, cmd, "retry", attempt, p.returncode, category, detail, delay)
            time.sleep(delay)
            continue

        # Other unchecked commands include normal probes such as diff --quiet.
        if check or reading or cmd == "push":
            sync_log(source, cmd, "failed", attempt, p.returncode, category, detail)
        if not check:
            return p
        if reading and category in ("network", "object_race"):
            raise NetworkError("本地对象读取冲突" if category == "object_race" else "GitHub 暂时无法连接")
        hint = {"ref_conflict": "本地 Git 引用冲突，请稍后重试",
                "access": "请检查仓库、访问权限和证书"}.get(category, "请检查仓库和本机同步日志")
        raise RuntimeError(f"git {cmd} 失败 ({p.returncode})，{hint}")


def blob(content, algo="sha1"):
    return hashlib.new(algo, b"blob %d\0" % len(content) + content).hexdigest()


class Remote:
    """One private ref and a temporary index per coordinator, shared remote main."""
    source = "catalog"

    def __init__(self):
        self.ref = "refs/ai4s/" + uuid.uuid4().hex
        require(Path(git("rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
                == ROOT.resolve(), "请在项目独立仓库中运行")
        require(b"origin" in git("remote").stdout.splitlines(), "尚未连接 GitHub，请先配置仓库 origin")
        fetch = git("remote", "get-url", "--all", "origin").stdout.splitlines()
        push = git("remote", "get-url", "--push", "--all", "origin").stdout.splitlines()
        require(len(fetch) == 1 and fetch == push, "origin 必须指向唯一且相同的读写仓库")
        self.algo = git("rev-parse", "--show-object-format").stdout.decode().strip()
        self.cache = Metadata(ROOT, self.algo, fetch[0].decode())
        self.env = self.cache.env
        self.tip = None
        self.last_sent = 0.
        self.deadline = None

    def git(self, *args, env=None, **kw):
        if args[0] in ("fetch", "cat-file", "push"):
            kw["until"] = self.deadline
        return git(*args, env={**self.env, **(env or {})}, source=self.source, **kw)

    def __enter__(self):
        self.cache.open(git)
        return self

    def maintain(self):
        try:
            return self.cache.idle(self.git, self.tip)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            sync_log(self.source, "gc", "failed", 1, category="maintenance", detail="idle maintenance")
            return False

    def __exit__(self, *exc):
        try:
            self.git("update-ref", "-d", self.ref, check=False)
            self.maintain()
        finally:
            self.cache.close()

    def fetch(self):
        # An explicit destination alone still lets remote.origin.fetch update
        # origin/main. A dashboard and scheduler in one clone must not share it.
        self.git("fetch", "--no-auto-maintenance", "--filter=blob:none", "--quiet", "--no-recurse-submodules",
                 "--no-tags", "--no-write-fetch-head", "--refmap=", "origin", f"{MAIN}:{self.ref}")
        self.tip = self.git("rev-parse", self.ref).stdout.decode().strip()
        return self.tip

    def directories(self, base):
        raw = self.git("ls-tree", "-dz", "--name-only", base + ":data").stdout
        return [workspace(item.decode()) for item in raw.split(b"\0") if item and not item.startswith(b".")]

    def read(self, base, path):
        if path.startswith("results/") or (path.startswith("data/") and path.endswith(".jsonl")):
            # Resolve the exact object in the verified tree. Never fault a paper
            # or a result into either long-lived Git object store.
            entry = self.git("ls-tree", "-z", base, "--", path).stdout
            info, _, filename = entry.partition(b"\t")
            require(filename == path.encode() + b"\0" and info.startswith(b"100644 blob "),
                    "远端数据文件不存在或类型异常")
            oid = info.split()[-1].decode()
            with tempfile.TemporaryDirectory() as td:
                git("init", "--bare", "--quiet", "--object-format="+self.algo, td)
                isolated = {"GIT_DIR": td, "GIT_NO_LAZY_FETCH": "1"}
                self.git("fetch", "--no-auto-maintenance", "--filter=blob:none", "--quiet",
                         "--no-recurse-submodules", "--no-tags", "--no-write-fetch-head",
                         "--refmap=", "origin", oid, env=isolated)
                data = self.git("cat-file", "blob", oid, env=isolated).stdout
                require(blob(data, self.algo) == oid, "下载对象与指定提交不符")
                return data
        return self.git("cat-file", "blob", f"{base}:{path}").stdout

    def summaries(self, base, skip=None):
        paths = self.git("ls-tree", "-rz", "--name-only", base, "--", "monitor/progress.json",
                         "monitor/workspaces").stdout.split(b"\0")
        existing = set(paths)
        for name in self.directories(base):
            if name != skip and state_path(name).encode() in existing:
                state = json.loads(self.read(base, state_path(name)))
                require(state["year"] == name, "工作区与进度不符")
                yield state

    def listing(self):
        base = self.fetch()
        states = {s["year"]: s for s in self.summaries(base)}
        data = []
        for name in self.directories(base):
            item = dict(name=name, blocks=0, count=0, completed=0, done=0, errors=0, running=0, size=0)
            try:
                m = manifest(name, self.read(base, f"data/{name}/manifest.json"))
                s = states[name]
                require(list(m["batches"]) == list(s["tasks"]), "分块不匹配")
                d = s["totals"]
                item.update(blocks=len(m["batches"]), count=m["count"], size=m["size"],
                            completed=d["done"]["papers"], done=d["done"]["batches"],
                            errors=d["error"]["batches"], running=d["running"]["batches"])
            except (RuntimeError, ValueError, KeyError):
                item["issue"] = "请检查线上工作区的分块清单和进度文件"
            data.append(item)
        return data


class Repo(Remote):
    source = "workspace"
    min_gap = 11
    on_wait = None  # Only the scheduler opts in. Dashboard refreshes stay short.
    cancel_wait = None

    def recover(self, operation):
        """Retry one coordinator operation with a single deadline, never a model call."""
        waiting = False
        if self.on_wait:
            self.deadline = time.monotonic() + RECOVERY_SECONDS
        delay = 3
        try:
            while True:
                try:
                    result = operation()
                except NetworkError:
                    if not self.on_wait or (self.cancel_wait and self.cancel_wait()):
                        raise
                    if not waiting:
                        waiting = True
                        self.on_wait(True)
                    wake = min(self.deadline, time.monotonic() + delay)
                    while time.monotonic() < wake:
                        if self.cancel_wait and self.cancel_wait():
                            raise
                        time.sleep(min(.2, max(0, wake - time.monotonic())))
                    if time.monotonic() >= self.deadline:
                        raise NetworkTimeout("同步持续失败，已停止调度") from None
                    delay = min(20, delay * 2)
                else:
                    if waiting:
                        self.on_wait(False)
                    return result
        finally:
            self.deadline = None

    def __init__(self, name):
        super().__init__()
        self.name = workspace(name)
        self.m = None
        self.inputs = git("ls-tree", "-z", "HEAD", "--", *INPUTS).stdout
        self.outbox = {}
        require(not git("diff", "--quiet", "HEAD", "--", *INPUTS, check=False).returncode
                and not git("ls-files", "--others", "--exclude-standard", "--", *INPUTS).stdout,
                "本地有未提交的配置、规则或脚本变更")

    def load_batch(self, base, batch):
        require(batch in self.m["batches"], "非法块编号")
        return self.read(base, f"data/{self.name}/{batch}.jsonl")

    def snapshot(self, base=None):
        base = base or self.fetch()
        require(self.git("ls-tree", "-z", base, "--", *INPUTS).stdout == self.inputs,
                "远端脚本或输入已变更，请先同步 main")
        m = manifest(self.name, self.read(base, f"data/{self.name}/manifest.json"))
        require(self.m is None or self.m == m, "当前工作区分块清单已变更")
        self.m = m
        state = json.loads(self.read(base, state_path(self.name)))
        expected = inspect(state, self.m)
        # A previous output can coexist with a pending, active or failed rerun.
        # Keep the blob until finish() validates and commits a replacement.
        previous = {result_path(self.name, b) for b, t in state["tasks"].items()
                    if t["status"] != "done"}
        files = {}
        raw = self.git("ls-tree", "-rz", base, "--", f"monitor/locks/{self.name}",
                  f"monitor/errors/{self.name}", f"results/{self.name}").stdout
        for line in raw.split(b"\0"):
            if line and not line.endswith(b"/.gitkeep"):
                info, path = line.split(b"\t", 1)
                name = path.decode()
                if name in previous and info.startswith(b"100644 blob "):
                    continue
                files[name] = info.split()[-1].decode()
        require(files.keys() == expected.keys(), "远端进度与文件列表不一致，拒绝写入")
        for path, value in expected.items():
            if isinstance(value, bytes):
                want = blob(value, self.algo)
            else:
                want = state["tasks"][Path(path).stem]["oid"]
            require(files[path] == want, f"{path} 远端内容与记录不符")
        return base, state

    def commit(self, base, files, title):
        # Workspace names are single path components without tabs or newlines.
        with tempfile.TemporaryDirectory() as td:
            env = {**self.outbox, "GIT_INDEX_FILE": str(Path(td) / "index")}
            self.git("read-tree", base, env=env)
            changes = bytearray()
            for path, data in files.items():
                if data is None:
                    line = f"0 {'0'*len(base)}\t{path}\n"
                else:
                    obj = self.git("hash-object", "-w", "--stdin", data=data, env=env).stdout.decode().strip()
                    line = f"100644 {obj}\t{path}\n"
                changes.extend(line.encode())
            self.git("update-index", "--index-info", data=bytes(changes), env=env)
            tree = self.git("write-tree", "--missing-ok", env=env).stdout.decode().strip()
            author = dict(env)
            for role in ("AUTHOR", "COMMITTER"):
                author["GIT_" + role + "_NAME"] = "AI4S scheduler"
                author["GIT_" + role + "_EMAIL"] = "ai4s@users.noreply.github.com"
            return self.git("commit-tree", tree, "-p", base, "-m", title,
                       env=author).stdout.decode().strip()

    def change(self, title, edit, cancelled=None, urgent=None):
        """Keep an unconfirmed push until its exact commit has been checked."""
        uncertain = None
        sent = {}
        conflicts = 0

        def transact():
            nonlocal uncertain, conflicts
            while conflicts < 10:
                delay = 0 if uncertain else self.last_sent + self.min_gap - time.monotonic()
                while delay > 0 and not (urgent and urgent()):
                    time.sleep(min(.25, delay))
                    delay = self.last_sent + self.min_gap - time.monotonic()
                # Rebuild from the live ledger after every interruption or conflict.
                base, s = self.snapshot()
                # A delayed first push may have won while the client was offline.
                for prior, prior_result in sent.items():
                    known = self.git("merge-base", "--is-ancestor", prior, base, check=False, env=self.outbox)
                    require(known.returncode in (0, 1), "无法确认上次提交，已停止重复提交")
                    if known.returncode == 0:
                        return prior_result
                if uncertain is not None:
                    parent, retryable = uncertain
                    uncertain = None
                    if base == parent:
                        if not retryable:
                            raise RuntimeError("main 未接受提交，请检查写权限或分支保护")
                        raise NetworkError("提交未到达 GitHub")
                    conflicts += 1
                    time.sleep(random.uniform(.3, min(8, 2 + conflicts)))
                    continue
                now = int(time.time())
                expires = min((t["until"] for t in s["tasks"].values()
                               if t["status"] == "running" and t["until"] > now), default=float("inf"))
                files, result = edit(s, now)
                if not files:
                    return result
                s["updated"] = now
                files.update(board(s, self.read(base, "README.md"), self.summaries(base, self.name)))
                commit = self.commit(base, files, title)
                # A slow lazy download must not extend a lease past its expiry.
                if time.time() >= expires or (cancelled and cancelled()):
                    continue
                self.last_sent = time.monotonic()
                try:
                    # Delta compression against remote-only blobs would require
                    # downloading the previous results during a replacement.
                    p = self.git("push", "--no-thin", "--quiet", "origin", f"{commit}:{MAIN}",
                                 check=False, env=self.outbox)
                    if p.returncode == 0:
                        return result
                    retryable = temporary(p.stderr)
                except (subprocess.TimeoutExpired, NetworkError):
                    retryable = True
                sent[commit] = result
                uncertain = (base, retryable)
            raise RuntimeError("多次提交冲突，停止本机本次调度")

        # Keep proposed commits only for this transaction, including the
        # ancestry check after a lost acknowledgement. No fetch uses this overlay.
        with tempfile.TemporaryDirectory() as td:
            self.outbox = dict(GIT_OBJECT_DIRECTORY=td, GIT_NO_LAZY_FETCH="1",
                               GIT_ALTERNATE_OBJECT_DIRECTORIES=str(self.cache.path / "objects"))
            try:
                return self.recover(transact)
            finally:
                self.outbox = {}
