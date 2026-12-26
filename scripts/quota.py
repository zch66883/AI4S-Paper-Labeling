"""Read only the weekly ChatGPT allowance before a reservation. No background polling."""
import json
import os
import select
import subprocess
import tempfile
import time

from common import dump, sha

WEEK = 7 * 24 * 60
READ_TIMEOUT = 12


def read_weekly(exe, cancelled):
    """Use the same logged-in Codex executable as the scheduler via private stdio."""
    with tempfile.TemporaryDirectory() as cwd, subprocess.Popen(
            [exe, "app-server", "--listen", "stdio://"], cwd=cwd, start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        deadline = time.monotonic() + READ_TIMEOUT
        buffer = bytearray()

        def rpc(number, method, params):
            message = dict(method=method, params=params)
            if number is not None:
                message["id"] = number
            proc.stdin.write(dump(message))
            proc.stdin.flush()
            if number is None:
                return
            while not cancelled() and time.monotonic() < deadline:
                if b"\n" not in buffer:
                    if not select.select([proc.stdout], [], [], .25)[0]:
                        continue
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data or len(buffer) + len(data) > 1024 * 1024:
                        raise ValueError("quota response unavailable")
                    buffer.extend(data)
                    continue
                end = buffer.index(10)
                reply = json.loads(buffer[:end])
                del buffer[:end+1]
                if reply.get("id") == number and "method" not in reply:
                    return reply["result"]
            raise TimeoutError()

        try:
            rpc(1, "initialize", {"clientInfo":{"name":"paper_labeler",
                "title":"AI4S Paper Labeling", "version":"1.0.0"}})
            rpc(None, "initialized", {})
            account = rpc(2, "account/read", {"refreshToken":False})["account"]
            if account.get("type") != "chatgpt":
                raise ValueError("ChatGPT quota unavailable")
            result = rpc(3, "account/rateLimits/read", {"excludeResetCreditDetails":True})
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    buckets = result.get("rateLimitsByLimitId")
    bucket = buckets.get("codex") if buckets else result.get("rateLimits")
    if not bucket or bucket.get("limitId") not in (None, "codex"):
        raise ValueError("Codex quota unavailable")
    # A weekly window can occupy either slot. Other windows are irrelevant.
    weekly = [w for w in (bucket.get("primary"), bucket.get("secondary"))
              if isinstance(w, dict) and w.get("windowDurationMins") == WEEK]
    if len(weekly) != 1:
        raise ValueError("No unique weekly allowance")
    used = weekly[0].get("usedPercent")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        raise ValueError("Invalid weekly percentage")
    identity = sha(dump([account.get(k) for k in ("email", "workspaceName", "planType")]))
    return identity, 100 - used
