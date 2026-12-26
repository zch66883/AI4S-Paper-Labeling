"""One desktop scheduler, independent ephemeral Codex sessions, one per batch."""
import argparse
import concurrent.futures as jobs
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import threading
from pathlib import Path

from claim import finish, owned, reserve, heartbeat, HEARTBEAT
from common import CONFIG, ROOT, YEAR, dump, manifest, require, save, state_path
from monitor import inspect, render
from sync import NetworkError, NetworkTimeout, Repo
from validate import annotate, inputs

LOCAL = ROOT / ".local"
LOCK = LOCAL / "scheduler.lock"
INFO = LOCAL / "scheduler.json"
MAINTENANCE_CHECK = 3600


def acquire(handle):
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def scheduler_lock():
    # A detached worker keeps the launcher's lock. Direct CLI use must take
    # exactly the same lock before it can request a batch from the remote.
    inherited = os.environ.pop("AI4S_SCHEDULER_FD", None)
    if inherited is None:
        return LOCK.open("a+b")
    fd = int(inherited)
    require(os.path.samestat(os.fstat(fd), LOCK.stat()), "本机调度锁与项目不匹配")
    os.set_inheritable(fd, False)
    return os.fdopen(fd, "a+b")


def codex_executable():
    # The desktop app's bundled CLI may be outside a normal Terminal PATH.
    cli = shutil.which("codex")
    if not cli and sys.platform == "darwin":
        for apps in (Path("/Applications"), Path.home() / "Applications"):
            candidate = apps / "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                cli = str(candidate)
                break
    require(cli, "找不到 Codex CLI")
    return str(Path(cli).absolute())


def quota_error(events, stderr):
    # Only inspect CLI diagnostics, never the model's answer or paper contents.
    failure = [e for e in events if e.get("type") in ("error", "turn.failed")]
    message = (json.dumps(failure, ensure_ascii=False) + " " + stderr).lower()
    return any(marker in message for marker in (
        "usage_limit_reached", "usage limit", "insufficient_quota", "quota exceeded",
        "exceeded your current quota", "no remaining credits", "out of credits",
        "credit balance is too low", "额度已用完", "已达到使用上限", "额度不足"))


class Abort:
    """The first fatal interruption cancels every local, uncommitted block."""
    def __init__(self, owner=None):
        self.owner = owner
        self.reason = ""
        self.lock = threading.RLock()

    def set(self, reason):
        with self.lock:
            self.reason = self.reason or reason

    def __call__(self):
        if self.owner and not self.reason:
            try:
                os.kill(self.owner, 0)
            except ProcessLookupError:
                self.set("app_closed")
        return self.reason


class SessionError(Exception):
    pass


def run_cli(exe, prompt, folder, attempt, abort, report):
    if abort():
        raise SessionError(abort())
    output = folder / f"answer-{attempt}.jsonl"
    event = folder / f"events-{attempt}.jsonl"
    stderr = folder / f"stderr-{attempt}.log"
    cmd = [exe, "exec", "--no-subagents", "--no-read-memories", "--ephemeral",
           "--web-search", "disabled", "--skip-git-repo-check", "-s", "read-only",
           "-m", CONFIG["model"], "--effort", CONFIG["effort"], "--json",
           "-o", str(output), "-"]
    report["calls"] = attempt
    with tempfile.TemporaryDirectory() as wd, tempfile.TemporaryFile() as stdin, \
            event.open("wb") as out, stderr.open("wb") as err:
        stdin.write(prompt)
        stdin.seek(0)
        proc = subprocess.Popen(cmd, cwd=wd, stdin=stdin, stdout=out, stderr=err,
                                start_new_session=True)
        deadline = time.monotonic() + CONFIG["timeout_seconds"]
        while proc.poll() is None:
            if abort() or time.monotonic() >= deadline:
                # Terminate only our isolated Codex process group, including child processes.
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=1)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                if abort():
                    raise SessionError(abort())
                raise TimeoutError("会话超时")
            time.sleep(.15)
    events = []
    for line in event.read_bytes().splitlines():
        try:
            e = json.loads(line)
            if isinstance(e, dict):
                events.append(e)
        except ValueError:
            continue
    completed = [x for x in events if x.get("type") == "turn.completed"]
    if completed:
        for k, v in (completed[-1].get("usage") or {}).items():
            if k in ("input_tokens", "output_tokens", "cached_input_tokens",
                     "reasoning_output_tokens") and type(v) is int and v >= 0:
                report["usage"][k] = report["usage"].get(k, 0) + v
    if proc.returncode or len(completed) != 1 or any(x.get("type") == "turn.failed" for x in events):
        diagnostic = stderr.read_text(errors="replace")
        if quota_error(events, diagnostic):
            abort.set("quota_exhausted")
        if abort():
            raise SessionError(abort())
        failures = [e for e in events if e.get("type") in ("error", "turn.failed")]
        message = (json.dumps(failures, ensure_ascii=False) + " " + diagnostic).lower()
        if any(k in message for k in ("not logged in", "unauthorized", "authentication failed",
                                      "invalid_api_key", "invalid api key", "please run codex login",
                                      "token_expired", "refresh_token_reused", "model_not_found",
                                      "unsupported model", "unknown option", "unexpected argument",
                                      "未登录", "登录已过期")):
            raise SessionError("请检查模型登录或配置")
        # One interrupted session does not invalidate other workers' claims.
        raise ValueError(f"会话未正常完成，退出码 {proc.returncode}")
    if any(x.get("item", {}).get("type") in
           ("command_execution", "mcp_tool_call", "file_change", "web_search", "collab_tool_call")
           for x in events):
        raise SessionError("调用了非标注工具")
    if not output.is_file():
        raise ValueError("会话没有生成结果文件")
    answer = output.read_bytes()
    require(answer.strip(), "会话结果文件为空")
    return answer


def session(exe, ticket, repo, raw, abort):
    start = time.monotonic()
    rep = dict(ticket=ticket, usage={}, calls=0)
    try:
        if abort():
            raise SessionError(abort())
        folder = LOCAL / ticket["claim"]
        folder.mkdir(parents=True, exist_ok=False, mode=0o700)
        save(folder / "ticket.json", dump(dict(workspace=repo.name, **ticket)))
        b = ticket["batch"]
        require(raw is not None, "领取已失效")
        rows = inputs(b, repo.m, raw)
        rep["ids"] = [i for i, _ in rows]

        def call(prompt):
            return run_cli(exe, prompt, folder, rep["calls"]+1, abort, rep)

        rep["items"] = annotate(rows, call)
    except (ValueError, TimeoutError, KeyError, TypeError) as exc:
        rep.update(error=str(exc)[:120], batch_only=True)
    except SessionError as exc:
        rep["error"] = str(exc)
    except Exception as exc:
        rep["error"] = "本地执行失败 " + type(exc).__name__
    rep["seconds"] = round(time.monotonic()-start, 1)
    return rep


def cleanup_receipts(ticket, workspace):
    """Only remove known files of a confirmed, locally created success."""
    claim = ticket["claim"]
    folder = LOCAL / claim
    try:
        if not re.fullmatch("[a-f0-9]{32}", claim) or folder.is_symlink():
            return False
        record = folder / "ticket.json"
        if record.is_symlink() or json.loads(record.read_bytes()) != dict(workspace=workspace, **ticket):
            return False
        for attempt in (1, 2):
            for name in ("answer-{}.jsonl", "events-{}.jsonl", "stderr-{}.log"):
                (folder / name.format(attempt)).unlink(missing_ok=True)
        record.unlink()
        folder.rmdir()
        return True
    except (OSError, ValueError):
        return False


def schedule(repo, args, exe):
    stop = LOCAL / ("STOP-" + args.device)
    abort = Abort(args.owner_pid)
    halt = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: abort.set("interrupted"))
    issued = completed = failed = 0
    pending = {}
    unconfirmed = []
    exhausted = False
    reason = ""

    def blocked():
        return halt.is_set() or stop.exists() or bool(abort())

    def update(phase):
        save(LOCAL / "run-state.json", dump(dict(
            pid=os.getpid(), workspace=repo.name, phase=phase, issued=issued,
            completed=completed, failed=failed, reason=reason)))

    next_beat = time.monotonic() + HEARTBEAT
    next_check = time.monotonic() + MAINTENANCE_CHECK
    draining_cache = False

    def network_state(waiting):
        nonlocal next_beat
        if waiting:
            print("同步中断，暂停领取，最多等待 5 分钟。", flush=True)
            update("waiting")
        else:
            print("同步连接已恢复，继续调度。", flush=True)
            next_beat = 0  # Renew outstanding valid claims before the next refill.
            update("draining" if blocked() else "running")

    repo.on_wait = network_state
    repo.cancel_wait = lambda: bool(abort()) or (stop.exists() and not pending and not unconfirmed)

    def download(tickets):
        # The coordinator alone performs network operations. After reconnecting,
        # reload the ledger before downloading any inputs or starting a model.
        base, current = repo.snapshot()
        blocks = {}
        for t in tickets:
            b = t["batch"]
            cur = current["tasks"][b]
            if owned(t, cur) and cur["until"] > time.time() and not abort():
                blocks[b] = repo.load_batch(base, b)
        return [blocks.get(t["batch"]) if current["tasks"][t["batch"]].get("until", 0) > time.time()
                else None for t in tickets]

    def execute(t, raw):
        report = session(exe, t, repo, raw, abort)
        if report.get("error") and not report.get("batch_only"):
            halt.set()
        return report

    update("running")
    eligible = {}
    replacement = None
    with jobs.ThreadPoolExecutor(max_workers=args.workers) as pool:
        try:
            if args.replace_block is not None and not blocked():
                _, state = repo.recover(repo.snapshot)
                previous = state["tasks"].get(args.replace_block)
                require(previous and previous["status"] == "done", "请指定一个已完成块的编号")
                replacement = (args.replace_block, previous["claim"])
            if args.retry_errors and not blocked():
                heartbeat(repo)
                _, state = repo.recover(repo.snapshot)
                eligible = {b: t["claim"] for b,t in state["tasks"].items() if t["status"] == "error"}

            while True:
                if pending and time.monotonic() >= next_beat and not abort():
                    heartbeat(repo, list(pending.values()))
                    next_beat = time.monotonic() + HEARTBEAT
                slots = args.workers - len(pending)
                if args.blocks is not None:
                    slots = min(slots, args.blocks-issued)
                if not blocked() and not exhausted and slots > 0 and time.monotonic() >= next_check:
                    # Long runs get an idle window. Finish and renew all current
                    # claims first, never hold a lease over maintenance.
                    if not draining_cache:
                        try:
                            draining_cache = repo.cache.due()
                        except OSError:
                            draining_cache = False
                    if draining_cache and pending:
                        slots = 0
                    else:
                        if draining_cache:
                            update("maintenance")
                            repo.maintain()
                            update("running")
                            draining_cache = False
                        next_check = time.monotonic() + MAINTENANCE_CHECK
                if not blocked() and not exhausted and slots > 0:
                    tickets = reserve(repo, args.device, slots, cancelled=blocked, eligible=eligible,
                                      replacement=replacement)
                    if not tickets:
                        exhausted = True
                    else:
                        unconfirmed = tickets
                        blocks = repo.recover(lambda: download(tickets))
                        for t, raw in zip(tickets, blocks):
                            b = t["batch"]
                            print(f"{repo.name}/{b}  已领取 {t['count']} 篇", flush=True)
                            pending[pool.submit(execute, t, raw)] = t
                            issued += 1
                        del blocks, raw
                        unconfirmed = []
                        update("running")
                if not pending:
                    break
                ready, _ = jobs.wait(pending, timeout=max(.2, next_beat-time.monotonic()),
                                     return_when=jobs.FIRST_COMPLETED)
                if not ready:
                    continue
                if len(ready) < len(pending) and not abort():
                    time.sleep(.3)
                reports = [f.result() for f in pending if f.done()]
                outcome = finish(repo, reports, abort)
                for report in reports:
                    b = report["ticket"]["batch"]
                    status = outcome[b]
                    print(f"{repo.name}/{b}  {status}  {abort() or report.get('error','')}", flush=True)
                    if status == "done":
                        completed += 1
                        if not cleanup_receipts(report["ticket"], repo.name):
                            print(f"{repo.name}/{b}  已提交，请检查本机回执目录", flush=True)
                    else:
                        failed += 1
                        if report.get("error") and not report.get("batch_only"):
                            halt.set()
                            reason = "error"
                settled = {r["ticket"]["claim"] for r in reports}
                pending = {f:t for f,t in pending.items() if t["claim"] not in settled}
                del reports, report, ready
                update("draining" if blocked() else "running")
        except (NetworkTimeout, NetworkError) as exc:
            # No second wait or late replay after the recovery window. The
            # remote sweep will expire any unresolved leases.
            if not abort() and not (stop.exists() and not pending and not unconfirmed):
                abort.set("network_timeout")
                print(str(exc), flush=True)
            failed += len(pending)
        except BaseException:
            abort.set("sync_error")
            # Try to release confirmed claims. On a broken network, lease expiry
            # handles them without ever submitting a partial answer.
            unsettled = {t["claim"]: t for t in [*pending.values(), *unconfirmed]}
            if unsettled:
                try:
                    finish(repo, [dict(ticket=t) for t in unsettled.values()], abort)
                except Exception:
                    pass
            reason = abort()
            failed += len(pending)
            update("finished")
            raise
    if abort():
        reason = "quota" if abort() == "quota_exhausted" else abort()
    if not reason:
        reason = "stopped" if blocked() else ("empty" if exhausted else "limit")
    update("finished")
    print(f"本机共领取 {issued} 块，完成 {completed} 块，未计入 {failed} 块。")
    return int(failed > 0 or bool(abort()))


def main():
    p = argparse.ArgumentParser(description="默认只读预览本地工作区")
    p.add_argument("--workspace", default=YEAR)
    p.add_argument("--workers", type=int, default=CONFIG["default_workers"])
    p.add_argument("--device", help="设备代号")
    p.add_argument("--owner-pid", type=int, help=argparse.SUPPRESS)
    p.add_argument("--retry-errors", action="store_true", help="正常任务后允许处理启动时已有的异常块")
    stop = p.add_mutually_exclusive_group()
    stop.add_argument("--blocks", type=int, help="本机本次合计领取上限")
    stop.add_argument("--until-empty", action="store_true")
    stop.add_argument("--replace-block", metavar="BLOCK", help="只重标指定的已完成块，校验通过后替换同名结果")
    p.add_argument("--execute", action="store_true")
    a = p.parse_args()
    if a.replace_block is not None:
        require(not a.retry_errors and re.fullmatch("[0-9]{3,}", a.replace_block),
                "请单独指定已完成块的完整编号，例如 037")
        a.blocks = a.workers = 1
    require(a.workers > 0 and (a.blocks is None or a.blocks > 0), "并行数和指定块数须为正整数")
    if not a.execute:
        m = manifest(a.workspace)
        state = json.loads((ROOT / state_path(a.workspace)).read_bytes())
        inspect(state, m)
        print("本地预览，未联网、未领取、未调用模型。")
        print(a.workspace, CONFIG["model"], CONFIG["effort"], "并发上限", a.workers)
        if a.replace_block is not None:
            print("仅重标已完成块", a.replace_block)
        else:
            print("允许处理已有异常块" if a.retry_errors else "仅待领取块")
            print("持续领取" if a.blocks is None else f"最多领取 {a.blocks} 块")
        print(render(state))
        return 0
    require(a.device and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", a.device), "请指定有效设备代号")
    require(a.owner_pid is None or a.owner_pid > 1, "应用进程号无效")
    require(CONFIG["model"] == "gpt-6.3-astra" and CONFIG["effort"] == "low", "请核实模型配置")
    exe = codex_executable()
    LOCAL.mkdir(exist_ok=True, mode=0o700)
    foreground = "AI4S_SCHEDULER_FD" not in os.environ
    with scheduler_lock() as lock:
        require(acquire(lock), "本目录已有调度器，未重复领取")
        with Repo(a.workspace) as repo:
            if foreground:
                (LOCAL / ("STOP-" + a.device)).unlink(missing_ok=True)
                save(INFO, dump(dict(device=a.device, workers=a.workers, batches=a.blocks,
                                     pid=os.getpid(), workspace=a.workspace, retry=a.retry_errors)))
            return schedule(repo, a, exe)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("已停止。", exc, file=sys.stderr)
        sys.exit(2)
