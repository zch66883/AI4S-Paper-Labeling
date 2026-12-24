"""Single-branch Git transactions. Never stage or check out files in the user's worktree."""
import hashlib
import json
import os
import random
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from common import ROOT, manifest, require, result_path, state_path, workspace
from monitor import board, inspect

MAIN = "refs/heads/main"
INPUTS = ["config.json", "rules", "scripts"]
TRANSIENT = (b"ssl_error_syscall", b"connection reset", b"early eof", b"unexpected disconnect",
             b"could not resolve host", b"failed to connect", b"operation timed out",
             b"curl 18 ", b"curl 56 ", b"curl 92 ", b"error: 502", b"error: 503", b"error: 504")


def git(*args, data=None, env=None, check=True):
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if env:
        e.update(env)
    # cat-file can fetch missing blobs in a partial clone. Never replay a push here.
    deadline = time.monotonic() + 150
    for attempt in range(3):
        p = subprocess.run(["git", *args], cwd=ROOT, env=e, input=data, capture_output=True,
                           timeout=max(.1, deadline - time.monotonic()))
        if not p.returncode or args[0] not in ("fetch", "cat-file") or attempt == 2:
            break
        error = p.stderr.lower()
        delay = 1 + attempt
        if time.monotonic() + delay >= deadline or not any(msg in error for msg in TRANSIENT):
            break
        time.sleep(delay)
    if check and p.returncode:
        # Do not print URLs with embedded credentials or raw hook output.
        raise RuntimeError(f"git {args[0]} 失败 ({p.returncode})，请检查网络、仓库和权限")
    return p


def blob(content, algo="sha1"):
    return hashlib.new(algo, b"blob %d\0" % len(content) + content).hexdigest()


class Remote:
    """One private ref and a temporary index per coordinator, shared remote main."""
    def __init__(self):
        self.ref = "refs/ai4s/" + uuid.uuid4().hex
        require(Path(git("rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
                == ROOT.resolve(), "请在项目独立仓库中运行")
        require(b"origin" in git("remote").stdout.splitlines(), "尚未连接 GitHub，请先配置仓库 origin")
        fetch = git("remote", "get-url", "--all", "origin").stdout.splitlines()
        push = git("remote", "get-url", "--push", "--all", "origin").stdout.splitlines()
        require(len(fetch) == 1 and fetch == push, "origin 必须指向唯一且相同的读写仓库")
        self.algo = git("rev-parse", "--show-object-format").stdout.decode().strip()
        self.env = {}
        # Full checkouts use an isolated blobless cache. Do not turn a user's
        # ordinary Git repository into a partial clone or fetch its full data.
        partial = git("config", "--get", "remote.origin.partialclonefilter", check=False)
        if partial.stdout.strip() != b"blob:none":
            cache = ROOT / ".local" / "catalog.git"
            if not (cache / "HEAD").exists():
                git("init", "--bare", "--quiet", "--object-format="+self.algo, str(cache))
            self.env = dict(GIT_DIR=str(cache),
                            GIT_ALTERNATE_OBJECT_DIRECTORIES=str(ROOT / ".git" / "objects"),
                            GIT_CONFIG_COUNT="3", GIT_CONFIG_KEY_0="remote.origin.url",
                            GIT_CONFIG_VALUE_0=fetch[0].decode(), GIT_CONFIG_KEY_1="remote.origin.promisor",
                            GIT_CONFIG_VALUE_1="true", GIT_CONFIG_KEY_2="remote.origin.partialclonefilter",
                            GIT_CONFIG_VALUE_2="blob:none")
        self.last_sent = 0.

    def git(self, *args, env=None, **kw):
        return git(*args, env={**self.env, **(env or {})}, **kw)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.git("update-ref", "-d", self.ref, check=False)

    def fetch(self):
        self.git("fetch", "--filter=blob:none", "--quiet", "--no-recurse-submodules", "--no-tags", "--no-write-fetch-head",
            "origin", f"{MAIN}:{self.ref}")
        return self.git("rev-parse", self.ref).stdout.decode().strip()

    def directories(self, base):
        raw = self.git("ls-tree", "-dz", "--name-only", base + ":data").stdout
        return [workspace(item.decode()) for item in raw.split(b"\0") if item and not item.startswith(b".")]

    def read(self, base, path):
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
    min_gap = 11

    def __init__(self, name):
        super().__init__()
        self.name = workspace(name)
        self.m = None
        self.head = git("rev-parse", "HEAD").stdout.decode().strip()
        require(not git("diff", "--quiet", "HEAD", "--", *INPUTS, check=False).returncode
                and not git("ls-files", "--others", "--exclude-standard", "--", *INPUTS).stdout,
                "本地有未提交的配置、规则或脚本变更")

    def load_batch(self, base, batch):
        require(batch in self.m["batches"], "非法块编号")
        return self.read(base, f"data/{self.name}/{batch}.jsonl")

    def snapshot(self, base=None):
        base = base or self.fetch()
        require(self.git("diff", "--quiet", self.head, base, "--", *INPUTS,
                    check=False).returncode == 0, "远端脚本或输入已变更，请先同步 main")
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
            env = {"GIT_INDEX_FILE": str(Path(td) / "index")}
            self.git("read-tree", base, env=env)
            changes = bytearray()
            for path, data in files.items():
                if data is None:
                    line = f"0 {'0'*len(base)}\t{path}\n"
                else:
                    obj = self.git("hash-object", "-w", "--stdin", data=data).stdout.decode().strip()
                    line = f"100644 {obj}\t{path}\n"
                changes.extend(line.encode())
            self.git("update-index", "--index-info", data=bytes(changes), env=env)
            tree = self.git("write-tree", "--missing-ok", env=env).stdout.decode().strip()
            author = {}
            for role in ("AUTHOR", "COMMITTER"):
                author["GIT_" + role + "_NAME"] = "AI4S scheduler"
                author["GIT_" + role + "_EMAIL"] = "ai4s@users.noreply.github.com"
            return self.git("commit-tree", tree, "-p", base, "-m", title,
                       env=author).stdout.decode().strip()

    def change(self, title, edit, cancelled=None, urgent=None):
        """Regenerate a lost race from scratch. Never merge stale task decisions."""
        for attempt in range(10):
            # Local coordinators batch claims and stagger pushes independently.
            delay = self.last_sent + self.min_gap - time.monotonic()
            while delay > 0 and not (urgent and urgent()):
                time.sleep(min(.25, delay))
                delay = self.last_sent + self.min_gap - time.monotonic()
            base, s = self.snapshot()
            now = int(time.time())
            files, result = edit(s, now)
            if not files:
                return result
            s["updated"] = now
            files.update(board(s, self.read(base, "README.md"), self.summaries(base, self.name)))
            commit = self.commit(base, files, title)
            if cancelled and cancelled():
                continue  # Recheck stop or abort before pushing the prepared change.
            self.last_sent = time.monotonic()
            try:
                p = self.git("push", "--quiet", "origin", f"{commit}:{MAIN}", check=False)
                if p.returncode == 0:
                    return result
            except subprocess.TimeoutExpired:
                pass
            # A connection can drop *after* acceptance. Do not submit two claims.
            tip = self.fetch()
            if self.git("merge-base", "--is-ancestor", commit, tip, check=False).returncode == 0:
                return result
            require(tip != base, "main 未接受提交，请检查写权限或分支保护")
            time.sleep(random.uniform(0.3, min(8, 1 + attempt)))
        raise RuntimeError("多次提交冲突，停止本机本次调度")
