"""One desktop scheduler, one lease per slot and fresh Codex sessions per group."""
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

from common import CONFIG, LOCAL, YEAR, dump, require, save, sha
from dbclient import AccessDenied, Database, NetworkError, NetworkTimeout, additional, device_entry, entries, listing
from quota import read_weekly
import resilience as policy
from tunnel import ensure_tunnel
from validate import InputRejected, PaperTooLong, annotate, inputs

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
    if "disk quota exceeded" in message:
        return False
    return any(marker in message for marker in (
        "usage_limit_reached", "usage limit", "insufficient_quota", "quota exceeded",
        "exceeded your current quota", "no remaining credits", "out of credits",
        "credit balance is too low", "usage_limit_exceeded", "quota_exhausted", "额度已用完", "已达到使用上限", "额度不足"))


class Abort:
    """A fatal interruption cancels computations, never a validated report."""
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
    """An error category that is safe to store in the database."""


class CLIError(Exception):
    """Distinguish an incomplete model stream from a malformed label."""


def run_cli(exe, prompt, folder, attempt, abort, report):
    if abort():
        raise SessionError(abort())
    output = folder / f"answer-{attempt}.jsonl"
    # A retry of the same step must produce its own output, even if the failed
    # CLI left a complete-looking file behind before its stream disconnected.
    output.unlink(missing_ok=True)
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
        kind = policy.kind_of_cli_error(message)
        if kind == "input_too_large":
            raise InputRejected()
        if kind in ("login", "configuration", "storage"):
            raise SessionError(kind)
        raise CLIError(kind)
    if any(x.get("item", {}).get("type") in
           ("command_execution", "mcp_tool_call", "file_change", "web_search", "collab_tool_call")
           for x in events):
        raise SessionError("configuration")
    if not output.is_file():
        raise CLIError("missing_output")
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
        root = LOCAL / "inflight"
        require(not root.is_symlink(), "临时任务目录无效")
        root.mkdir(mode=0o700, exist_ok=True)
        folder = root / ticket["claim"]
        folder.mkdir(parents=True, exist_ok=False, mode=0o700)
        save(folder / "ticket.json", dump(dict(workspace=service.name, **ticket)))
        b = ticket["batch"]
        require(raw is not None, "领取已失效")
        rows = inputs(b, service.m, raw)

        def call(prompt):
            try:
                return run_cli(exe, prompt, folder, rep["calls"] + 1, abort, rep)
            except CLIError as exc:
                if str(exc) not in policy.TEMPORARY:
                    raise
                # A transient failure gets one retry of the same step and same lease.
                # The scheduler must renew ownership before authorizing that retry.
                abort.wait_for_retry(str(exc))
                return run_cli(exe, prompt, folder, rep["calls"] + 1, abort, rep)

        rep["items"] = annotate(rows, call)
    except PaperTooLong as exc:
        print(f"{service.name}/{ticket['batch']}  {exc}", flush=True)
        rep.update(error="paper_too_long", batch_only=True)
    except CLIError as exc:
        rep.update(error=str(exc), batch_only=True)
    except TimeoutError:
        rep.update(error="timeout", batch_only=True)
    except (ValueError, KeyError, TypeError):
        rep.update(error="invalid_labels", batch_only=True)
    except SessionError as exc:
        reason = str(exc)
        rep.update(error=reason, batch_only=reason in ("stale", "device_offline"))
    except OSError:
        rep["error"] = "storage"
    except Exception:
        rep["error"] = "local_error"
    rep["seconds"] = round(time.monotonic()-start, 1)
    return rep


def cleanup_receipts(ticket, workspace):
    """Remove only the known, ticket-matched scratch files in this version’s private tree."""
    claim = ticket["claim"]
    folder = LOCAL / "inflight" / claim
    try:
        if folder.parent.is_symlink():
            return False
        if not re.fullmatch("[a-f0-9]{32}", claim) or folder.is_symlink():
            return False
        record = folder / "ticket.json"
        if record.is_symlink() or json.loads(record.read_bytes()) != dict(workspace=workspace, **ticket):
            return False
        for file in folder.iterdir():
            if re.fullmatch(r"(?:(?:answer|events)-[1-9]\d*\.jsonl|stderr-[1-9]\d*\.log)", file.name):
                file.unlink(missing_ok=True)
        record.unlink()
        folder.rmdir()
        return True
    except (OSError, ValueError):
        return False


class Slot:
    """Only the scheduler may release a retry after checking this particular lease."""
    def __init__(self, ticket, abort, lane, probe):
        self.ticket = ticket
        self.abort = abort
        self.lane = lane
        self.probe = probe
        self.interrupted = ""
        self.retry_kind = ""
        self.retry_at = 0
        self.ready = threading.Event()

    def __call__(self):
        return self.interrupted or self.abort()

    def set(self, reason):
        self.abort.set(reason)

    def wait_for_retry(self, kind):
        self.ready.clear()
        self.retry_at = time.monotonic() + policy.RETRY_DELAY
        self.retry_kind = kind
        while not self.ready.wait(.2):
            if self():
                raise SessionError(self())
        if self():
            raise SessionError(self())


def clean_interrupted():
    """Run under the same exclusive lock as scheduling, never inside an active worker."""
    root = LOCAL / "inflight"
    if root.is_dir() and not root.is_symlink():
        for folder in root.iterdir():
            if folder.is_symlink() or not re.fullmatch("[a-f0-9]{32}", folder.name):
                continue
            record = folder / "ticket.json"
            if not record.is_file() or record.is_symlink():
                continue
            try:
                data = json.loads(record.read_bytes())
                if data.get("claim") == folder.name:
                    name = data.pop("workspace")
                    cleanup_receipts(data, name)
            except (AttributeError, OSError, ValueError, KeyError):
                continue
    outbox = LOCAL / "outbox"
    if outbox.is_dir() and not outbox.is_symlink():
        for path in outbox.glob(".staging-*"):
            if path.is_file() and not path.is_symlink() and re.fullmatch(r"\.staging-[a-z0-9_]{8}", path.name):
                path.unlink()


def flush_pending(attach=None, *, only=None):
    """Scheduler lock required. A crash recovery pass never makes a new claim."""
    clean_interrupted()
    services = {}
    unmatched = False
    assigned = entries() if (LOCAL / "outbox").exists() else {}
    for data in policy.deliveries(LOCAL):
        name = data["workspace"]
        ticket = data["report"]["ticket"]
        if only is not None and name != only:
            continue
        # On a new workspace, match the original device and credential locally
        # before contacting the server. Snapshot and finish both recheck the grant.
        entry = assigned.get(name) if name in assigned else device_entry(assigned)
        if entry is None:
            unmatched = True
            continue
        service = services[name][0] if name in services else Database(name, entry=entry)
        if service.device != data["device"] or sha(service.token.encode()) != data["credential"]:
            unmatched = True
            continue
        if name not in services:
            if attach:
                attach(service)
            services[name] = (service, service.snapshot())
        state = services[name][1]
        status = policy.replay(data, service, state)
        policy.retire(LOCAL, ticket["claim"], status)
        print(f"{name}/{ticket['batch']}  补交核对 {status}", flush=True)
    if unmatched and attach is None:
        raise ValueError("部分待提交记录不属于当前接入配置，已保留，未发送。")


class Scheduler:
    """One run budget and one device breaker across all workspaces and outages."""
    def __init__(self, service, args, exe):
        self.service = service
        self.args = args
        self.exe = exe
        self.stop = LOCAL / ("STOP-" + args.device)
        self.abort = Abort(args.owner_pid)
        self.halt = threading.Event()
        self.issued = self.completed = self.failed = self.requeued = 0
        self.reason = ""
        self.pending = {}
        self.active = {}
        self.unresolved = set()
        self.last_weekly = None
        self.processing_errors = False
        self.breaker = policy.Breaker()
        self.waiting = self.offline = self.deadline_hit = False
        self.last_beat = time.time()
        self.next_beat = time.monotonic() + HEARTBEAT
        self.last_ui = None
        self.idle_read = False
        self.attach(service)

    def attach(self, service):
        service.on_wait = self.network_state
        service.on_outage = self.outage
        # Finish or recover a reservation already sent even after Stop. When the
        # grace period expires, explicit Stop also ends unattended reconnects.
        service.cancel_wait = lambda: bool(self.abort()) or ((self.offline or self.idle_read) and self.stop.exists()) or (
            self.deadline_reached() and (self.offline or not self.active))

    def deadline_reached(self):
        # Absolute local wall-clock cutoff, including time asleep. Once closed,
        # this run cannot reopen if a clock correction moves the time back.
        if self.args.deadline is not None and time.time() >= self.args.deadline:
            self.deadline_hit = True
        return self.deadline_hit

    def blocked(self):
        return self.halt.is_set() or self.stop.exists() or bool(self.abort()) or self.deadline_reached()

    def limit(self):
        return self.args.blocks is not None and self.issued >= self.args.blocks

    def update(self, phase=None):
        until = self.breaker.until
        if phase is None:
            if self.offline:
                phase = "offline"
            elif self.waiting:
                phase = "waiting"
            elif self.blocked():
                phase = "draining"
            elif until is not None:
                phase = "cooldown"
            elif any(s.retry_kind for s in self.active.values()):
                phase = "model_wait"
            elif self.breaker.round:
                phase = "probe"
            else:
                phase = "running"
        payload = dict(pid=os.getpid(), workspace=self.service.name, phase=phase, issued=self.issued,
                       completed=self.completed, failed=self.failed, requeued=self.requeued,
                       reason=self.reason, probe=self.breaker.round, processingErrors=self.processing_errors)
        if until is not None:
            payload["retryAt"] = int(time.time() + max(0, until - time.monotonic()) + .99)
        if payload == self.last_ui:
            return
        try:
            save(LOCAL / "run-state.json", dump(payload))
            self.last_ui = payload
        except OSError:
            self.halt.set()
            self.reason = "storage"
            print("无法写入本机任务状态，停止领取。", flush=True)

    def network_state(self, waiting):
        self.waiting = waiting
        if waiting:
            print("连接中断，暂停领取，短时重试窗口为 5 分钟。", flush=True)
        else:
            self.offline = False
            self.next_beat = 0
            print("服务器已恢复，核对在途任务。", flush=True)
        self.update()

    def outage(self):
        if self.blocked():
            return False
        self.offline = True
        # Do not tie up work indefinitely while this device is unreachable.
        # A report already staged by a worker keeps its original success payload.
        for slot in self.active.values():
            slot.interrupted = "device_offline"
        print("长时间断网，停止在途计算，不再持续续期。联网后自动恢复。", flush=True)
        self.update()
        return True

    def renew(self, force=False):
        if not self.active or self.abort():
            return
        # macOS monotonic time can pause in sleep. Also check elapsed wall time
        # after wake; the authority for lease expiry remains the database clock.
        if not force and time.monotonic() < self.next_beat and abs(time.time()-self.last_beat) < HEARTBEAT:
            return
        slots = [s for s in self.active.values() if not s.interrupted]
        if slots:
            result = self.service.heartbeat(s.ticket for s in slots)
            for slot in slots:
                if not slot.interrupted and slot.ticket["batch"] not in result["renewed"]:
                    slot.interrupted = "stale"
        self.last_beat = time.time()
        self.next_beat = time.monotonic() + HEARTBEAT

    def permit_retries(self):
        retries = [s for s in self.active.values() if s.retry_kind and not s()]
        due = [s for s in retries if time.monotonic() >= s.retry_at]
        if due:
            self.renew(force=True)
            for slot in due:
                slot.retry_kind = ""
                slot.ready.set()
        return bool(retries)

    def execute(self, service, slot, raw):
        report = session(self.exe, slot.ticket, service, raw, slot)
        if "items" in report:
            try:
                policy.stage(LOCAL, service, report)
            except (OSError, ValueError):
                # Send the validated result from memory if still possible. Never
                # discard it or keep claiming when the local disk has failed.
                self.reason = "storage"
                self.halt.set()
        elif not report.get("batch_only"):
            self.halt.set()
        if (LOCAL / "inflight" / slot.ticket["claim"]).exists():
            if not cleanup_receipts(slot.ticket, service.name):
                print("本机临时回执清理未完成，请检查日志目录。", flush=True)
        return report

    def accept(self, tickets, probe):
        if probe:
            assert len(tickets) == 1 and not self.pending
            self.breaker.begin_probe()
        self.issued += len(tickets)
        occupied = {s.lane for s in self.active.values()}
        lanes = (i for i in range(self.args.workers) if i not in occupied)
        slots = [Slot(t, self.abort, next(lanes), probe) for t in tickets]
        for slot in slots:
            self.active[slot.ticket["claim"]] = slot
        self.update()
        for slot in slots:
            t = slot.ticket
            self.renew()
            raw = None if slot() else self.service.download(t)
            self.renew()
            if raw is None and not slot():
                slot.interrupted = "stale"
            print(f"{self.service.name}/{t['batch']}  已领取", flush=True)
            self.pending[self.pool.submit(self.execute, self.service, slot, raw)] = slot
            del raw

    def settle(self, future):
        slot = self.pending[future]
        report = future.result()
        t = slot.ticket
        self.renew()
        if slot.interrupted == "stale" and "items" not in report:
            status = "stale"
        else:
            # Never override a valid output with another slot's quota interruption.
            status = self.service.finish(report)
        del self.pending[future], self.active[t["claim"]]
        key = (self.service.name, t["batch"])
        self.unresolved.discard(key)
        reason = report.get("error", "")
        print(f"{key[0]}/{key[1]}  {status}  {reason}", flush=True)
        if status == "done":
            self.completed += 1
        elif status == "pending":
            self.requeued += 1
            self.unresolved.add(key)
        else:
            self.failed += 1
        if "items" in report:
            try:
                policy.retire(LOCAL, t["claim"], status)
            except (OSError, ValueError):
                self.reason = "storage"
                self.halt.set()
        if reason and not report.get("batch_only"):
            self.halt.set()
            if not self.reason:
                self.reason = reason if reason in ("configuration", "storage", "local_error") else "error"
        elif status != "stale" and reason != "device_offline":
            before = self.breaker.until
            self.breaker.observe(key, slot.lane, reason, slot.probe)
            if self.breaker.stopped:
                self.reason = "circuit_open"
                self.halt.set()
            elif self.breaker.until and not before:
                print("连续失败或模型服务异常，暂停领取 5 分钟，随后单 Agent 试领。", flush=True)
            elif slot.probe and status == "done":
                print("试领成功，恢复原并行数。", flush=True)
        elif slot.probe:
            # A lost lease says nothing about model health. Repeat the probe,
            # without consuming an additional failed recovery round.
            self.breaker.round -= 1
            self.breaker.until = time.monotonic()
        self.update()

    @staticmethod
    def error_claims(state):
        # Expiry can only restore an error if this was already a manual red-block retry.
        return {b: t["claim"] for b, t in state["tasks"].items()
                if t["status"] == "error" or (t["status"] == "running"
                    and t["until"] <= state["now"] and t.get("failures", 0) >= 2)}

    def available(self, state, error_claims=None):
        """Use a fresh authenticated snapshot for end-of-route decisions, never dashboard cache."""
        if error_claims is not None:
            return any(error_claims.get(b) == claim for b, claim in self.error_claims(state).items()), False
        running = normal_running = retries = fresh = False
        unsupported = set(state.get("unsupported", ()))
        for batch, t in state["tasks"].items():
            if batch in unsupported:
                continue
            if t["status"] == "running":
                if t["until"] > state["now"]:
                    running = True
                    normal_running |= not (t.get("failures") or t.get("requeued"))
                else:
                    retries |= t.get("failures", 0) < 2
            elif t["status"] == "pending":
                if not (t.get("failures") or t.get("requeued")):
                    fresh = True
                else:
                    retries = True
        return fresh or (retries and not normal_running), running

    def check_weekly(self):
        """Check once per new reservation, never on a timer or a heartbeat."""
        self.update("quota_check")
        try:
            sample = read_weekly(self.exe, self.blocked)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
            if not self.blocked():
                self.reason = "quota_unavailable"
                self.halt.set()
                print("无法读取周额度，已停领。请检查 ChatGPT 登录和周额度。", flush=True)
            return None
        if self.last_weekly and sample[0] == self.last_weekly[0] and sample[1] > self.last_weekly[1]:
            self.reason = "quota_refreshed"
            self.halt.set()
            print("周剩余额度增加，停止新领取，继续完成已领任务。", flush=True)
        return sample

    def pause(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.blocked():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(.25, left))

    def process(self, state, error_claims=None):
        # If the reply to the last claim is lost, a read-only snapshot can
        # identify newly assigned tickets without issuing another POST after Stop.
        known = {t["claim"] for t in state["tasks"].values() if t.get("claim")}
        replacement = None
        if self.args.replace_block:
            old = state["tasks"].get(self.args.replace_block)
            require(old and old["status"] == "done", "请指定一个已完成块的编号")
            replacement = (self.args.replace_block, old["claim"])
        exhausted = False
        next_refresh = time.monotonic() + policy.REVISIT
        while True:
            self.renew()
            # Process every available report before filling any new slots.
            ready = [f for f in self.pending if f.done()]
            if ready:
                for future in sorted(ready, key=lambda f: "items" not in f.result()):
                    self.settle(future)
                exhausted = False
                continue
            retrying = self.permit_retries()
            self.update()
            free = self.args.workers - len(self.pending)
            if self.args.blocks is not None:
                free = min(free, self.args.blocks - self.issued)
            probe = self.breaker.until is not None
            if probe or self.breaker.round:
                free = min(1, free) if not self.pending else 0
            # A long-running block must not keep the other slots idle after an
            # upload. Refresh the authenticated ceiling before requesting work.
            if (exhausted and self.pending and free > 0 and not retrying and not self.blocked()
                    and error_claims is None and not replacement and self.service.max_batch is not None
                    and time.monotonic() >= next_refresh):
                exhausted = not self.available(self.service.snapshot())[0]
                next_refresh = time.monotonic() + policy.REVISIT
            if free > 0 and not exhausted and not retrying and not self.blocked():
                if probe:
                    if not self.available(self.service.snapshot(), error_claims)[0]:
                        break
                    self.pause(max(0, self.breaker.until-time.monotonic()))
                    if self.blocked():
                        break
                try:
                    policy.check_storage(LOCAL)
                except OSError:
                    self.halt.set()
                    self.reason = "storage"
                    self.update()
                    continue
                if self.args.stop_on_refresh:
                    # Do not read quota just to check for work. In particular, no
                    # polling during a wait for another device to return a ticket.
                    if not replacement and not self.available(self.service.snapshot(), error_claims)[0]:
                        exhausted = True
                        continue
                    if self.blocked():
                        continue
                    sample = self.check_weekly()
                    self.update()
                    if self.blocked():
                        continue
                    self.renew()
                tickets = self.service.reserve(free, self.blocked, error_claims, replacement)
                if tickets is None:
                    check = self.service.snapshot(timeout=6)
                    if self.waiting:
                        self.network_state(False)
                    tickets = [dict(t, batch=b) for b, t in check["tasks"].items()
                               if t["status"] == "running" and t["device"] == self.service.device
                               and t["claim"] not in known and t["until"] > check["now"]]
                    require(len(tickets) <= min(64, free), "无法核对最后一批已领取任务，请检查是否重复使用设备。")
                if tickets:
                    if self.args.stop_on_refresh:
                        self.last_weekly = sample
                    known.update(t["claim"] for t in tickets)
                    self.accept(tickets, probe)
                    continue
                exhausted = True
            if not self.pending:
                break
            jobs.wait(self.pending, timeout=.4, return_when=jobs.FIRST_COMPLETED)

    def client(self, name):
        service = Database(name, entry=self.grants[name])
        self.attach(service)
        return service

    def select(self, name):
        if self.service.name != name:
            self.service = self.client(name)
            self.update()
        return self.service.snapshot()

    def read_while_idle(self, operation):
        # There is no uncertain claim or in-flight lease during discovery.
        # A manual stop can therefore cancel a network retry immediately.
        self.idle_read = True
        try:
            return operation()
        finally:
            self.idle_read = False

    def drain_workspace(self, state):
        """Finish the local queue and its returns before moving to another workspace."""
        while not self.blocked() and not self.limit():
            available, running = self.available(state)
            if available or self.args.replace_block:
                before = self.issued
                self.update()
                self.process(state)
                if self.blocked() or self.limit():
                    return
                if self.issued == before:
                    # A concurrent claim or maintenance transaction held the row lock.
                    self.pause(1)
            elif running:
                self.update("revisit")
                self.pause(policy.REVISIT)
            else:
                return
            if not self.blocked():
                state = self.service.snapshot()

    def work(self):
        self.update("running")
        if any((LOCAL / "outbox").glob("*.json")):
            self.update("delivering")
        first = self.service.name
        single = self.args.current_only or self.args.replace_block is not None
        flush_pending(self.attach, only=first if single else None)
        order = [first]
        original = entries()
        # Starting directly in a new workspace also works in current-only mode,
        # where we must never discover or schedule other workspaces.
        self.grants = {**original, first: self.service.entry}

        if not single and not self.blocked():
            # The progress cache can lag behind the authenticated grant list.
            added = additional(original, optional=True)
            self.grants.update(added)
            extra = [name for name in added if name not in order]
            if len(self.grants) > 1 and not self.blocked():
                spaces = self.service.recover(lambda timeout: listing(min(8, timeout)))
                names = [s["name"] for s in spaces if s["name"] in self.grants and not s.get("issue")]
                names.extend(name for name in extra if name not in names)
                if first in names:
                    i = names.index(first)
                    order = names[i:] + names[:i]
                else:
                    order.extend(names)
        errors = {}
        if self.args.errors_first:
            # Freeze the initial red tickets once. Never expand this list on
            # reconnect, during a revisit, or when a new workspace opens.
            self.processing_errors = True
            self.update()
            for name in order:
                if self.blocked():
                    return
                claims = self.error_claims(self.client(name).snapshot())
                if claims:
                    errors[name] = claims
        seen = {}
        while not self.blocked() and not self.limit():
            for name in order:
                if self.blocked() or self.limit():
                    return
                if name != self.service.name:
                    print(f"继续领取工作区 {name}", flush=True)
                self.processing_errors = name in errors
                state = self.read_while_idle(lambda: self.select(name)) if self.args.follow else self.select(name)
                if self.processing_errors:
                    print(f"优先处理工作区 {name} 的异常块", flush=True)
                    self.process(state, errors.pop(name))
                    self.processing_errors = False
                    self.update()
                    if self.blocked() or self.limit():
                        return
                    state = self.service.snapshot()
                self.drain_workspace(state)
                seen[name] = len(self.service.m["batches"])
            if self.blocked() or self.args.blocks is not None:
                return
            if single:
                if not self.args.follow:
                    return
                self.update("listening")
                self.pause(policy.REVISIT)
                continue  # Never discover another workspace in current-only mode.
            # Only revisit a completed workspace when its last published block
            # advanced. No cached dashboard reads, no idle claim or model calls.
            heads = {}
            if self.args.follow:
                extra = self.read_while_idle(lambda: self.service.recover(lambda timeout: additional(
                    original, timeout=min(6,timeout), heads=heads)))
            else:
                extra = additional(original, optional=True, heads=heads)
            self.grants.update(extra)
            order = [w for w in extra if w not in seen]
            order.extend(w for w in sorted(heads, reverse=True)
                         if w in self.grants and w not in order and heads[w] > seen.get(w, 0))
            if not order:
                if not self.args.follow:
                    return
                self.update("listening")
                self.pause(policy.REVISIT)

    def run(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: self.abort.set("interrupted"))
        with jobs.ThreadPoolExecutor(max_workers=self.args.workers) as pool:
            self.pool = pool
            try:
                self.work()
            except (NetworkTimeout, NetworkError) as exc:
                if not self.active and self.deadline_reached() and not self.abort():
                    self.reason = "deadline"
                else:
                    self.abort.set("stopped" if self.stop.exists() else "network_timeout")
                self.failed += len(self.active)
                print(str(exc), flush=True)
            except BaseException as exc:
                reason = "access" if isinstance(exc, AccessDenied) else (
                    "storage" if isinstance(exc, OSError) else "sync_error")
                self.abort.set(reason)
                self.reason = self.abort()
                self.failed += len(self.active)
                self.update("finished")
                raise
        if self.abort():
            self.reason = "quota" if self.abort() == "quota_exhausted" else self.abort()
        if not self.reason:
            if self.halt.is_set() or self.stop.exists():
                self.reason = "stopped"
            elif self.deadline_reached():
                self.reason = "deadline"
            else:
                self.reason = "limit" if self.limit() else "empty"
        self.update("finished")
        print(f"本机共领取 {self.issued} 块，完成 {self.completed} 块，回队 {self.requeued} 次，未完成 {self.failed} 块。")
        return int(self.failed > 0 or self.reason not in ("stopped", "limit", "empty", "deadline", "quota_refreshed")
                   or (self.reason == "limit" and bool(self.unresolved)))


def schedule(service, args, exe):
    return Scheduler(service, args, exe).run()


def main():
    p = argparse.ArgumentParser(description="默认只读查询服务器工作区")
    p.add_argument("--workspace", default=YEAR, help="选择工作区，默认允许跨区")
    p.add_argument("--workers", type=int, default=CONFIG["default_workers"])
    p.add_argument("--device", help="设备代号")
    p.add_argument("--owner-pid", type=int, help=argparse.SUPPRESS)
    stop = p.add_mutually_exclusive_group()
    stop.add_argument("--blocks", type=int, help="本机本次合计领取上限")
    stop.add_argument("--deadline", type=int, help="跨区领取截止时刻（Unix 秒），到点只收尾")
    stop.add_argument("--until-empty", action="store_true", help="持续跨区领取")
    stop.add_argument("--current-only", action="store_true", help="仅在所选工作区领取，不跨区")
    stop.add_argument("--replace-block", metavar="BLOCK", help="只重标指定的已完成块，校验通过后替换同名结果")
    p.add_argument("--errors-first", action="store_true", help="在每个工作区内先处理本轮开始时已有的异常块")
    p.add_argument("--follow", action="store_true", help="没有任务时等待新工作区和新块，遵守当前范围和截止时间")
    p.add_argument("--stop-on-refresh", action="store_true", help="每次新领取前比较周剩余额度，增加时停领并收尾")
    p.add_argument("--execute", action="store_true")
    a = p.parse_args()
    require(not a.follow or (a.blocks is None and a.replace_block is None),
            "等待新数据不能与指定块数或指定重标同时使用")
    if a.replace_block is not None:
        require(not a.errors_first, "处理异常块不能与指定重标同时使用")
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
    if "AI4S_SCHEDULER_FD" not in os.environ:
        require(a.deadline is None or a.deadline > time.time(), "截止时间已到，请设置未来的领取截止时间。")
    require(a.owner_pid is None or a.owner_pid > 1, "应用进程号无效")
    require(CONFIG["model"] == "gpt-6.3-astra" and CONFIG["effort"] == "low", "请核实模型配置")
    exe = codex_executable()
    LOCAL.mkdir(exist_ok=True, mode=0o700)
    foreground = "AI4S_SCHEDULER_FD" not in os.environ
    with scheduler_lock() as lock:
        require(acquire(lock), "本目录已有调度器，未重复领取")
        if foreground:
            ensure_tunnel()
        service = Database(a.workspace, a.device)
        a.device = service.device
        if foreground:
            check_login(exe)
            (LOCAL / ("STOP-" + a.device)).unlink(missing_ok=True)
            save(INFO, dump(dict(device=a.device, workers=a.workers, batches=a.blocks,
                                 pid=os.getpid(), workspace=a.workspace, currentOnly=a.current_only,
                                 deadline=a.deadline, errorsFirst=a.errors_first, stopOnRefresh=a.stop_on_refresh,
                                 follow=a.follow)))
        return schedule(service, a, exe)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("已停止。", exc, file=sys.stderr)
        sys.exit(2)
