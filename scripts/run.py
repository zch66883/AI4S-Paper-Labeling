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

from common import CONFIG, LOCAL, YEAR, dump, require, save
from dbclient import Database, NetworkError, NetworkTimeout, entries, listing
from validate import annotate, inputs

LOCK = LOCAL / "scheduler.lock"
INFO = LOCAL / "scheduler.json"
HEARTBEAT = CONFIG["heartbeat_seconds"]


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


def check_login(exe):
    # Confirm local CLI authentication before booking any work. Do not log account output.
    try:
        auth = subprocess.run([exe, "login", "status"], timeout=12, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ValueError("Codex 登录检查超时，请在终端运行 codex login status。") from None
    require(auth.returncode == 0, "请先在终端运行 codex login 登录，再开始标注。")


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


def session(exe, ticket, service, raw, abort):
    start = time.monotonic()
    rep = dict(ticket=ticket, usage={}, calls=0)
    try:
        if abort():
            raise SessionError(abort())
        require(re.fullmatch("[a-f0-9]{32}", ticket["claim"]), "领取号格式无效")
        folder = LOCAL / ticket["claim"]
        folder.mkdir(parents=True, exist_ok=False, mode=0o700)
        save(folder / "ticket.json", dump(dict(workspace=service.name, **ticket)))
        b = ticket["batch"]
        require(raw is not None, "领取已失效")
        rows = inputs(b, service.m, raw)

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


class Slot:
    """An expired ticket stops its own model, not the whole machine."""
    def __init__(self, ticket, abort):
        self.ticket = ticket
        self.abort = abort
        self.lost = threading.Event()

    def __call__(self):
        return self.abort() or ("stale" if self.lost.is_set() else "")

    def set(self, reason):
        self.abort.set(reason)


def schedule(service, args, exe):
    stop = LOCAL / ("STOP-" + args.device)
    abort = Abort(args.owner_pid)
    halt = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: abort.set("interrupted"))
    issued = completed = failed = requeued = 0
    pending = {}
    active = {}
    exhausted = False
    reason = ""
    next_beat = time.monotonic() + HEARTBEAT

    def blocked():
        return halt.is_set() or stop.exists() or bool(abort())

    def update(phase):
        save(LOCAL / "run-state.json", dump(dict(
            pid=os.getpid(), workspace=service.name, phase=phase, issued=issued,
            completed=completed, failed=failed, requeued=requeued, reason=reason)))

    def network_state(waiting):
        nonlocal next_beat
        if waiting:
            print("连接中断，暂停领取，最多等待 5 分钟。", flush=True)
            update("waiting")
        else:
            print("已恢复连接。", flush=True)
            next_beat = 0
            update("draining" if blocked() else "running")

    def renew_if_due():
        nonlocal next_beat
        if not active or abort() or time.monotonic() < next_beat:
            return
        slots = [slot for slot in active.values() if not slot.lost.is_set()]
        if slots:
            renewed = service.heartbeat(slot.ticket for slot in slots)["renewed"]
            for slot in slots:
                if slot.ticket["batch"] not in renewed:
                    slot.lost.set()
        next_beat = time.monotonic() + HEARTBEAT

    def enter():
        service.on_wait = network_state
        # An unanswered reservation may already be committed. Recover it even after Stop.
        service.cancel_wait = lambda: bool(abort())
        state = service.snapshot()
        # A red block is eligible only with its original claim. A newly red claim
        # cannot re-enter the queue on this run, even if another device reported it.
        retry = {b:t["claim"] for b,t in state["tasks"].items() if t["status"] == "error"}
        target = None
        if args.replace_block is not None:
            old = state["tasks"].get(args.replace_block)
            require(old and old["status"] == "done", "请指定一个已完成块的编号")
            target = (args.replace_block, old["claim"])
        return retry, target

    def execute(slot, raw):
        report = session(exe, slot.ticket, service, raw, slot)
        if report.get("error") and not report.get("batch_only") and not slot.lost.is_set():
            halt.set()
        return report

    update("running")
    remaining = []
    unresolved = set()
    with jobs.ThreadPoolExecutor(max_workers=args.workers) as pool:
        try:
            eligible, replacement = enter()
            assigned = entries()
            if not replacement and len(assigned) > 1 and not blocked():
                spaces = service.recover(lambda timeout: listing(min(8,timeout)))
                order = [s["name"] for s in spaces if s["name"] in assigned and not s.get("issue")]
                if service.name in order:
                    start = order.index(service.name)
                    remaining = order[start+1:] + order[:start]

            while True:
                renew_if_due()
                slots = args.workers - len(pending)
                if args.blocks is not None:
                    slots = min(slots, args.blocks-issued)
                if not blocked() and not exhausted and slots > 0:
                    tickets = service.reserve(slots, blocked, eligible, replacement)
                    if not tickets:
                        exhausted = True
                    else:
                        issued += len(tickets)
                        for t in tickets:
                            active[t["claim"]] = Slot(t, abort)
                        update("running")
                        for t in tickets:
                            slot = active[t["claim"]]
                            renew_if_due()
                            raw = None if slot() else service.download(t)
                            renew_if_due()
                            if raw is None and not abort():
                                slot.lost.set()
                            print(f"{service.name}/{t['batch']}  已领取", flush=True)
                            pending[pool.submit(execute, slot, raw)] = slot
                            del raw
                if not pending:
                    if exhausted and remaining and not blocked() and (args.blocks is None or issued < args.blocks):
                        service = Database(remaining.pop(0))
                        update("running")
                        print(f"继续领取工作区 {service.name}", flush=True)
                        eligible, replacement = enter()
                        exhausted = False
                        next_beat = time.monotonic() + HEARTBEAT
                        continue
                    break
                ready, _ = jobs.wait(pending, timeout=max(.2, next_beat-time.monotonic()),
                                     return_when=jobs.FIRST_COMPLETED)
                if not ready:
                    continue
                for future in list(pending):
                    if not future.done():
                        continue
                    slot = pending[future]
                    report = future.result()
                    t = slot.ticket
                    renew_if_due()
                    status = "stale" if slot.lost.is_set() else service.finish(report, abort())
                    del pending[future], active[t["claim"]]
                    # A completion can unlock the retry queue, including our own first failure.
                    exhausted = False
                    print(f"{service.name}/{t['batch']}  {status}  {abort() or report.get('error','')}", flush=True)
                    key = (service.name, t["batch"])
                    unresolved.discard(key)
                    if status == "done":
                        completed += 1
                        if not cleanup_receipts(t, service.name):
                            print(f"{service.name}/{t['batch']}  已提交，请检查本机回执目录", flush=True)
                    else:
                        if status == "pending":
                            requeued += 1
                            unresolved.add(key)
                        else:
                            failed += 1
                        if status != "stale" and report.get("error") and not report.get("batch_only"):
                            halt.set()
                            reason = "error"
                    update("draining" if blocked() else "running")
                del ready, future, report
        except (NetworkTimeout, NetworkError) as exc:
            if not abort():
                abort.set("network_timeout")
                print(str(exc), flush=True)
            failed += len(active)
        except BaseException:
            abort.set("sync_error")
            for slot in active.values():
                if not slot.lost.is_set():
                    try:
                        service.finish(dict(ticket=slot.ticket), abort())
                    except Exception:
                        pass
            reason = abort()
            failed += len(active)
            update("finished")
            raise
    if abort():
        reason = "quota" if abort() == "quota_exhausted" else abort()
    if not reason:
        reason = "stopped" if blocked() else ("empty" if exhausted else "limit")
    update("finished")
    print(f"本机共领取 {issued} 块，完成 {completed} 块，首次失败回队 {requeued} 次，未完成 {failed} 块。")
    return int(failed > 0 or bool(abort()) or bool(reason == "error") or (reason == "limit" and bool(unresolved)))


def main():
    p = argparse.ArgumentParser(description="默认只读查询服务器工作区")
    p.add_argument("--workspace", default=YEAR, help="起始工作区，自动接续后续工作区")
    p.add_argument("--workers", type=int, default=CONFIG["default_workers"])
    p.add_argument("--device", help="设备代号")
    p.add_argument("--owner-pid", type=int, help=argparse.SUPPRESS)
    stop = p.add_mutually_exclusive_group()
    stop.add_argument("--blocks", type=int, help="本机本次合计领取上限")
    stop.add_argument("--until-empty", action="store_true")
    stop.add_argument("--replace-block", metavar="BLOCK", help="只重标指定的已完成块，校验通过后替换同名结果")
    p.add_argument("--execute", action="store_true")
    a = p.parse_args()
    if a.replace_block is not None:
        require(re.fullmatch("[0-9]{3,}", a.replace_block),
                "请单独指定已完成块的完整编号，例如 037")
        a.blocks = a.workers = 1
    require(a.workers > 0 and (a.blocks is None or a.blocks > 0), "并行数和指定块数须为正整数")
    if not a.execute:
        space = next((w for w in listing() if w["name"] == a.workspace), None)
        require(space, "未找到该工作区")
        print(a.workspace, CONFIG["model"], CONFIG["effort"], "并发上限", a.workers)
        print(f"已完成 {space['done']} / {space['blocks']} 块，异常 {space['errors']} 块。")
        return 0
    service = Database(a.workspace, a.device)
    a.device = service.device
    require(a.owner_pid is None or a.owner_pid > 1, "应用进程号无效")
    require(CONFIG["model"] == "gpt-6.3-astra" and CONFIG["effort"] == "low", "请核实模型配置")
    exe = codex_executable()
    LOCAL.mkdir(exist_ok=True, mode=0o700)
    foreground = "AI4S_SCHEDULER_FD" not in os.environ
    with scheduler_lock() as lock:
        require(acquire(lock), "本目录已有调度器，未重复领取")
        if foreground:
            check_login(exe)
            (LOCAL / ("STOP-" + a.device)).unlink(missing_ok=True)
            save(INFO, dump(dict(device=a.device, workers=a.workers, batches=a.blocks,
                                 pid=os.getpid(), workspace=a.workspace)))
        return schedule(service, a, exe)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("已停止。", exc, file=sys.stderr)
        sys.exit(2)
