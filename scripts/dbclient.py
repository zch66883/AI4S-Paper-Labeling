"""Client for the paper service. All traffic goes through the local SSH tunnel."""
import base64
import http.client
import json
import re
import subprocess
import time
from urllib.parse import quote
import uuid

from common import CONFIG, SIZE, dump, identity, manifest, require, sha, workspace

from tunnel import PORT, SETTINGS, PrivateAPI, TunnelRejected, open_tunnel, profile, sockets
RECOVERY_SECONDS = 300
RETRY_SECONDS = 3
RETRY_MAX = 30


class NetworkError(RuntimeError):
    """Retry only failed reads or requests with a stable idempotency key."""


class AccessDenied(ValueError):
    """Permanent device or workspace failure. Never retry as a network error."""


class NetworkTimeout(RuntimeError):
    pass


def parse_entry(entry):
    require(isinstance(entry, dict) and set(entry) == {"device", "token"}, "设备配置格式无效。")
    device, token = entry["device"], entry["token"]
    require(isinstance(token, str) and re.fullmatch("[A-Za-z0-9_-]{32,128}", token)
            and isinstance(device, str) and re.fullmatch("[A-Za-z0-9_-]{1,32}", device),
            "设备配置格式无效。")
    return entry


def entries():
    require(SETTINGS.is_file(), "缺少设备配置，请导入本机凭证。")
    require(not SETTINGS.is_symlink() and not SETTINGS.stat().st_mode & 0o077,
            "设备凭证权限过宽，请将 database.json 权限设为 600。")
    try:
        values = json.loads(SETTINGS.read_bytes())["workspaces"]
    except (KeyError, TypeError, ValueError):
        raise ValueError("无法读取设备配置，请检查 database.json。") from None
    require(isinstance(values, dict), "设备配置格式无效。")
    return values


def device_entry(assigned):
    """Choose the same original credential after a restart, including for outbox replay."""
    if not assigned:
        return None
    entry = parse_entry(assigned[min(assigned)])
    if any(parse_entry(item)["device"] != entry["device"] for item in assigned.values()):
        return None  # A legacy CLI file can combine unrelated devices.
    return entry


def additional(assigned, timeout=6, *, optional=False, heads=None):
    """Return only server-confirmed additions. Never update the on-disk device file."""
    entry = device_entry(assigned)
    if entry is None:
        return {}
    try:
        path = "/v1/access" if heads is None else "/v1/access?updates=1"
        data = query(path, token=entry["token"], timeout=timeout)
    except NetworkError:
        # A discovery outage must not block a still-working original queue.
        # Every read or write to that queue still requires its own authorization.
        if optional:
            return {}
        raise
    if data is None:  # Older servers support only the original grants.
        return {}
    require(isinstance(data, dict) and data.get("device") == entry["device"]
            and isinstance(data.get("workspaces"), list), "服务端设备授权信息不一致。")
    names = [workspace(w) for w in data["workspaces"]]
    if heads is not None:
        updates = data.get("heads", {})
        require(isinstance(updates, dict) and all(type(n) is int and n > 0 for n in updates.values()),
                "工作区新增块信息无效")
        heads.update((workspace(w), n) for w,n in updates.items())
    return {name: entry for name in names if name not in assigned}


def settings(name):
    assigned = entries()
    details = assigned.get(workspace(name))
    if details is None:
        details = additional(assigned).get(name)
    require(details is not None, "此工作区未开放或设备未获授权。")
    return parse_entry(details)


def query(path, data=None, token=None, binary=False, timeout=15, connection=None):
    info = connection or profile()
    conn = (PrivateAPI(sockets(info)[1], timeout) if info else
            http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout))
    headers = {"Content-Type": "application/json"}
    if path.endswith(("/claim", "/snapshot")):
        headers["X-AI4S-Subbatches"] = "1"
    if path.endswith("/snapshot"):
        headers["X-AI4S-Append"] = "1"
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        conn.request("POST" if data is not None else "GET", path,
                     dump(data) if data is not None else None, headers)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status >= 500 or resp.status in (408, 429):
            raise NetworkError("标注服务暂不可用")
        if resp.status == 404 and path.split("?")[0] == "/v1/access":
            return None
        if resp.status == 409:
            # Losing one claim must not abort other devices or other active slots.
            reason = json.loads(raw).get("detail")
            if reason == "workspace version mismatch":
                raise AccessDenied("工作区规则版本不同，请检查应用更新。")
            if reason == "workspace is read-only":
                raise AccessDenied("此工作区暂未开放领取。")
            if reason == "stale" and binary:
                return None
            if reason in ("stale", "stale or conflicting submission") and path.endswith("/finish"):
                return {"status": "stale"}
        if resp.status in (401, 403):
            raise AccessDenied("设备凭证未获授权，请联系管理员核对。")
        require(resp.status == 200, "标注服务拒绝请求，请检查设备授权和工作区版本（HTTP %s）" % resp.status)
        if binary:
            require(sha(raw) == resp.getheader("X-Content-SHA256"), "论文块摘要校验失败")
            return raw
        return json.loads(raw)
    except (OSError, http.client.HTTPException) as exc:
        raise NetworkError("无法连接标注服务，请检查 SSH 隧道") from exc
    finally:
        conn.close()


def progress_counts(blocks, at, state_key="state"):
    """Project the selected snapshot and dashboard rows with the same expiry rule."""
    counts = dict(blocks=len(blocks), count=0, completed=0, done=0, errors=0, running=0,
                  size=0 if blocks else CONFIG["batch_size"])
    for block in blocks:
        state, n = block[state_key], block["count"]
        if state == "running" and (block.get("until") or 0) <= at:
            state = "error" if (block.get("failures") or 0) >= 2 else "pending"
        counts["size"] = max(counts["size"], n)
        counts["count"] += n
        if state == "done":
            counts["done"] += 1
            counts["completed"] += n
        elif state == "error":
            counts["errors"] += 1
        elif state == "running":
            counts["running"] += 1
    return counts


def listing(timeout=6):
    result = []
    data = query("/api/progress", timeout=timeout)
    for w in data["workspaces"]:
        item = dict(name=w["name"], **progress_counts(w["blocks"] or [], data["at"]))
        if not w["enabled"]:
            item["issue"] = "工作区未开放领取"
        result.append(item)
    return result


def ticket(t):
    return dict(batch=t["batch"], claim=t["claim"])


def extend_manifest(m, additions, tasks):
    """Keep the original manifest as the version anchor. Only accept a contiguous suffix."""
    require(isinstance(additions, list), "新增块清单无效")
    blocks = m["batches"]
    m["_base_blocks"] = len(blocks)
    for item in additions:
        number = f"{len(blocks)+1:03d}"
        require(isinstance(item, dict) and set(item)=={"batch","count","bytes","first","sha256"}
                and item["batch"] == number and type(item["first"]) is int and item["first"] == m["count"]+1
                and type(item["count"]) is int and 1 <= item["count"] <= SIZE
                and type(item["bytes"]) is int and 1 <= item["bytes"] <= 4*1024**2
                and isinstance(item["sha256"], str) and re.fullmatch("[a-f0-9]{64}", item["sha256"]),
                "新增块顺序或元数据无效")
        blocks[number] = dict(first=item["first"], stride=1, count=item["count"],
                              bytes=item["bytes"], sha256=item["sha256"])
        m["count"] += item["count"]
    require(tasks.keys() == blocks.keys() and all(tasks[b]["count"] == meta["count"]
            for b,meta in blocks.items()), "任务和工作区清单不一致")


class Database:
    def __init__(self, name, device=None, *, entry=None, connection=None):
        self.connection = connection
        self.name = workspace(name)
        entry = settings(name) if entry is None else parse_entry(entry)
        require(device is None or device == entry["device"], "本机代号与数据库授权不一致")
        self.entry = entry
        self.device = entry["device"]
        self.token = entry["token"]
        self.path = "/v1/" + quote(name, safe="") + "/"
        self.m = None
        self.max_batch = None
        self.on_wait = None
        self.cancel_wait = None
        self.on_outage = None
        self.next_tunnel_check = 0

    def reconnect(self):
        # Also works with the standalone CLI. The GUI need not be visible for recovery.
        if time.monotonic() < self.next_tunnel_check:
            return
        self.next_tunnel_check = time.monotonic() + 15
        info = self.connection or profile()
        if info:
            try:
                open_tunnel(info)
            except TunnelRejected as exc:
                raise AccessDenied(str(exc)) from None
            except (ValueError, OSError, subprocess.TimeoutExpired):
                pass  # Still offline. Keep the original request and the same deadline.

    def recover(self, operation, *, action=None):
        """Retry the exact request. After the grace period only a live scheduler may wait."""
        deadline = time.monotonic() + RECOVERY_SECONDS
        delay = RETRY_SECONDS
        waiting = offline = False
        while True:
            remaining = deadline - time.monotonic()
            if not offline and remaining <= 0:
                if not self.on_outage or not self.on_outage():
                    raise NetworkTimeout("等待标注服务超时，已停止领取。")
                offline = True
            if waiting and self.cancel_wait and self.cancel_wait():
                raise NetworkTimeout("已停止等待服务器重连。")
            try:
                if offline:
                    # An asymmetric outage can deliver a heartbeat while losing every
                    # reply. Never keep extending interrupted work in that situation.
                    query(self.path+"snapshot", token=self.token, timeout=8, connection=self.connection)
                    if self.cancel_wait and self.cancel_wait():
                        raise NetworkTimeout("已停止等待服务器重连。")
                if offline and action == "heartbeat":
                    result = dict(renewed={}, expired=[])
                else:
                    result = operation(20 if offline else min(20, remaining))
            except NetworkError:
                if not self.on_wait or (self.cancel_wait and self.cancel_wait()):
                    raise
                if not waiting:
                    waiting = True
                    self.on_wait(True)
                self.reconnect()
                wake = time.monotonic() + delay
                if not offline:
                    wake = min(wake, deadline)
                while time.monotonic() < wake:
                    if self.cancel_wait and self.cancel_wait():
                        raise NetworkTimeout("已停止等待服务器重连。")
                    time.sleep(max(0, min(.2, wake - time.monotonic())))
                delay = min(RETRY_MAX, 2*delay)
            else:
                if waiting:
                    self.on_wait(False)
                return result

    def snapshot(self, timeout=20):
        data = self.recover(lambda remaining: query(self.path + "snapshot", token=self.token,
                                                     timeout=min(timeout, remaining), connection=self.connection))
        require(self.device == data["device"], "服务端设备代号不一致")
        m = manifest(self.name, base64.b64decode(data["manifest"], validate=True))
        if "additions" in data:
            extend_manifest(m, data["additions"], data["tasks"])
        if self.m is not None:
            require(m["_digest"] == self.m["_digest"] and all(
                m["batches"].get(b) == info for b,info in self.m["batches"].items()),
                "工作区已有输入有变化")
        self.m = m
        self.max_batch = len(m["batches"]) if "additions" in data else None
        self.version = identity(m)
        return data

    def post(self, action, body):
        payload = dict(identity=self.version, **body)
        return self.recover(lambda timeout: query(self.path + action, payload, self.token,
                                                  action == "batch", timeout, self.connection), action=action)

    def reserve(self, n, cancelled, error_claims, replacement):
        if cancelled():
            return []
        payload = dict(identity=self.version, count=min(n, 64), request_id=uuid.uuid4().hex,
                       replacement=replacement)
        if self.max_batch is not None:
            payload["max_batch"] = self.max_batch
        if error_claims is not None:
            payload.update(errors_only=True, eligible=error_claims)
        sent = False
        def issue(timeout):
            nonlocal sent
            # The first POST may never have arrived. Replaying it after the
            # cutoff could create a new assignment, even with the original ID.
            if cancelled():
                return None if sent else []
            sent = True
            return query(self.path+"claim", payload, self.token, timeout=timeout, connection=self.connection)
        try:
            return self.recover(issue, action="claim")
        except (NetworkError, NetworkTimeout):
            if sent and cancelled():
                return None  # Only a read-only lookup is permitted now.
            raise

    def download(self, t):
        raw = self.post("batch", dict(ticket=ticket(t)))
        if raw is not None:
            require(sha(raw) == self.m["batches"][t["batch"]]["sha256"], "下载的分块与清单不一致")
        return raw

    def heartbeat(self, tickets=()):
        renewed = {}
        expired = []
        tickets = list(tickets)
        for offset in range(0, max(len(tickets), 1), 128):
            answer = self.post("heartbeat", dict(tickets=[ticket(t) for t in tickets[offset:offset+128]]))
            renewed.update(answer["renewed"])
            expired.extend(answer["expired"])
        return {"renewed": renewed, "expired": expired}

    def finish(self, report, interruption=""):
        t = report["ticket"]
        error = report.get("error") or (interruption if "items" not in report else "")
        data = dict(ticket=ticket(t), seconds=report.get("seconds"), usage=report.get("usage", {}),
                    calls=report.get("calls", 0))
        if error:
            data["error"] = error
        else:
            data["items"] = report["items"]
        result = self.post("finish", data)["status"]
        require(result in ("done", "pending", "error", "stale"), "未能确认标注结算状态")
        return result
