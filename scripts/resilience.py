"""Local failure policy and crash-safe, claim-specific delivery of validated results."""
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from common import dump, require, sha, workspace
from validate import encode, validate


MIN_FREE = 32 * 1024 * 1024
COOLDOWN = 300
WINDOW = 300
MAX_PROBES = 3
RETRY_DELAY = 8
REVISIT = 20
TEMPORARY = {"rate_limit", "model_unavailable", "model_network"}
SYSTEM_FAILURES = TEMPORARY | {"agent_exit", "timeout", "missing_output"}


def check_storage(local):
    # Probe a write before claiming. A failed preflight must never consume a block.
    if shutil.disk_usage(local).free < MIN_FREE:
        raise OSError("本机磁盘可用空间低于 32 MB")
    with tempfile.TemporaryFile(dir=local) as stream:
        stream.write(b"ok")
        stream.flush()


class Breaker:
    """Only the scheduler thread changes these fields. A probe owns one real slot."""
    def __init__(self):
        self.consecutive = set()
        self.recent = {}
        self.until = None
        self.round = 0
        self.stopped = False

    def observe(self, block, lane, kind, probe=False):
        now = time.monotonic()
        if self.stopped:
            return
        if probe:
            if not kind:
                self.__init__()
                return
            if self.round >= MAX_PROBES:
                self.stopped = True
                return
            self.until = now + COOLDOWN
            return
        # Other tickets from the same wave must not count as failed probes.
        if self.until is not None:
            return
        if not kind:
            self.consecutive.clear()
            return
        self.consecutive.add(block)
        if kind in SYSTEM_FAILURES:
            seen = self.recent.setdefault(kind, {})
            seen[lane] = now
            repeated = sum(now - t <= WINDOW for t in seen.values()) >= 2
        else:
            repeated = False
        if len(self.consecutive) >= 3 or repeated or kind in TEMPORARY:
            self.until = now + COOLDOWN

    def begin_probe(self):
        assert self.until is not None and time.monotonic() >= self.until
        self.round += 1
        self.until = None


def kind_of_cli_error(message):
    """Only classify CLI error events/diagnostics, never model answers or paper text."""
    if any(k in message for k in ("input_too_large", "input exceeds the maximum length",
                                  "context_length_exceeded", "context window exceeded")):
        return "input_too_large"
    status = re.search(r"\b(?:http(?:/\d(?:\.\d)?)?(?: status)?|status(?: code)?)\W{1,6}([45]\d\d)\b", message)
    code = int(status[1]) if status else 0
    if code == 401 or any(k in message for k in (
        "not logged in", "unauthorized", "authentication failed", "invalid_api_key",
        "invalid api key", "please run codex login", "token_expired", "refresh_token_reused",
        "unauthenticated", "invalid_grant", "未登录", "登录已过期")):
        return "login"
    if code == 403 or any(k in message for k in (
        "model_not_found", "unsupported model", "unknown option", "unexpected argument",
        "model not found", "does not have access", "not supported", "permission denied",
        "forbidden", "access denied", "insufficient permissions", "无权使用", "模型不可用")):
        return "configuration"
    if any(k in message for k in (
        "no space left on device", "disk quota exceeded", "read-only file system", "磁盘空间不足")):
        return "storage"
    if code == 429 or any(k in message for k in (
        "rate_limit", "rate limit", "too many requests", "请求过于频繁", "限流")):
        return "rate_limit"
    if code >= 500 or any(k in message for k in (
        "server_error", "server error", "bad gateway", "service unavailable", "overloaded",
        "temporarily unavailable", "服务暂不可用")):
        return "model_unavailable"
    if any(k in message for k in (
        "stream disconnected", "network error", "network is unreachable", "connection reset",
        "connection closed", "connection refused", "timed out", "failed to connect",
        "error sending request", "dns error", "断开连接", "网络异常")):
        return "model_network"
    return "agent_exit"


def _outbox(local):
    folder = local / "outbox"
    require(not folder.is_symlink(), "待提交目录异常，请核对本机目录。")
    return folder


def _filename(claim):
    require(re.fullmatch("[a-f0-9]{32}", claim), "无效领取号")
    return claim + ".json"


def _path(local, claim):
    return _outbox(local) / _filename(claim)


def stage(local, service, report):
    """Persist the exact POST inputs before sending. No paper text, credentials or prompts."""
    path = _path(local, report["ticket"]["claim"])
    path.parent.mkdir(mode=0o700, exist_ok=True)
    require(not path.exists() and not path.is_symlink(), "待提交记录已存在")
    data = dict(workspace=service.name, identity=service.version, device=service.device,
                credential=sha(service.token.encode()), report=report)
    # Appended blocks have a stable base identity plus their own immutable digest.
    m = getattr(service, "m", None) or {}
    batch = report["ticket"]["batch"]
    if "_base_blocks" in m and int(batch) > m["_base_blocks"]:
        data["input_sha256"] = m["batches"][batch]["sha256"]
    raw = dump(dict(data=data, digest=sha(dump(data))))
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="wb", prefix=".staging-", delete=False) as file:
        try:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
            os.replace(file.name, path)
        finally:
            Path(file.name).unlink(missing_ok=True)
    _sync_directory(path.parent)


def _sync_directory(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _archive(local):
    folder = local / "unsubmitted"
    require(not folder.is_symlink(), "未提交结果目录异常，已保留原文件。")
    if folder.exists():
        require(folder.is_dir() and folder.stat().st_uid == os.getuid()
                and not folder.stat().st_mode & 0o077, "未提交结果目录权限异常，已保留原文件。")
    return folder


def deliveries(local, *, archived=False):
    folder = _archive(local) if archived else _outbox(local)
    for path in sorted(folder.glob("*.json")):
        try:
            require(not path.is_symlink() and path.is_file() and path.stat().st_size <= 8*1024*1024
                    and not path.stat().st_mode & 0o077, "待提交文件权限或大小异常")
            entry = json.loads(path.read_bytes())
            data = entry["data"]
            report = data["report"]
            ticket = report["ticket"]
            require(sha(dump(data)) == entry["digest"] and path.name == _filename(ticket["claim"])
                    and ticket["device"] == data["device"] and isinstance(report["items"], list)
                    and re.fullmatch("[0-9]{3,10}", ticket["batch"]) and "error" not in report,
                    "待提交文件不完整")
            workspace(data["workspace"])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError("待提交记录校验失败，已保留原文件。") from exc
        yield data


def retire(local, claim, status):
    path = _path(local, claim)
    if path.is_symlink() or not path.is_file():
        return
    if status == "stale":
        # Keep the original envelope, including its digest and workspace identity.
        # link() never replaces a different result. A crash between link and
        # unlink leaves two names for the same file, safe to finish on restart.
        folder = _archive(local)
        folder.mkdir(mode=0o700, exist_ok=True)
        _sync_directory(local)
        target = folder / path.name
        try:
            os.link(path, target, follow_symlinks=False)
        except FileExistsError:
            require(not target.is_symlink() and target.samefile(path),
                    "未提交结果已存在，原文件保留在待提交目录。")
        _sync_directory(folder)
    if status in ("done", "stale"):
        path.unlink()
        _sync_directory(path.parent)


def archived_results(local, claim=None, output=None):
    """Offline review only. Never send an expired ticket back to the server."""
    require((claim is None) == (output is None), "导出须同时提供 --claim 和 --output。")
    if claim is not None:
        _filename(claim)
    for data in deliveries(local, archived=True):
        report = data["report"]
        ticket = report["ticket"]
        if claim and ticket["claim"] != claim:
            continue
        items = report["items"]
        require(items and all(isinstance(item, dict) and "id" in item for item in items),
                "归档记录不完整，未导出。")
        body = encode(items)
        validate(body, [item["id"] for item in items])
        if output:
            fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            print(f"已导出 {len(items)} 条标注，仅供人工核对。原文件保留，未提交。")
            return
        print(data["workspace"], ticket["batch"], len(items), ticket["claim"])
    require(not claim, "未找到该领取号的归档。")


def replay(data, service, snapshot):
    """No model, no reservation. Check the same workspace, device, lease and input version."""
    require(data["workspace"] == service.name and data["device"] == service.device
            and data["credential"] == sha(service.token.encode()),
            "待提交记录与当前设备或规则不匹配。")
    # A reblock runs only after all leases drain. A late receipt from the
    # previous manifest can be acknowledged locally but must never be posted.
    previous = (getattr(service, "m", None) or {}).get("previous_identity")
    prior = bool(previous) and previous == data["identity"]
    require(data["identity"] == service.version or prior, "待提交记录与当前设备或规则不匹配。")
    report = data["report"]
    ticket = report["ticket"]
    if "input_sha256" in data:
        meta = service.m["batches"].get(ticket["batch"])
        require(meta and meta["sha256"] == data["input_sha256"], "待提交记录对应的新增块已变化。")
    current = snapshot["tasks"].get(ticket["batch"], {})
    if current.get("device") != service.device or current.get("claim") != ticket["claim"]:
        return "stale"
    if current["status"] == "done":
        return "done" if current["sha256"] == sha(encode(report["items"])) else "stale"
    if prior or current["status"] != "running" or current["until"] <= snapshot["now"]:
        return "stale"
    # The transaction repeats all ownership checks even if another device moved first.
    return service.finish(report)
