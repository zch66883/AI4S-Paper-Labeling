"""Atomic workspace claims, lease renewal, expiration and settlement."""
import argparse
import re
import uuid
from common import CONFIG, YEAR, dump, marker, require, result_path, sha
from sync import Repo, blob
from validate import encode, validate

HEARTBEAT = CONFIG["heartbeat_seconds"]
LIFETIME = CONFIG["lease_seconds"]


def owned(ticket, current):
    return (current["status"] == "running" and
            current["claim"] == ticket["claim"] and current["device"] == ticket["device"])


def sweep(s, now, files):
    expired = []
    for b, t in s["tasks"].items():
        if t["status"] != "running" or t["until"] > now:
            continue
        item = dict(t, status="error", reason="device_offline", ended=now)
        s["tasks"][b] = item
        files[marker(s["year"], "locks", b)] = None
        files[marker(s["year"], "errors", b)] = dump(item, True)
        expired.append(b)
    return expired


def heartbeat(repo, tickets=()):
    """Renew all active claims for this scheduler in one push. Never renew stale claims."""
    def edit(s, now):
        files = {}
        expired = sweep(s, now, files)
        for t in tickets:
            b = t["batch"]
            cur = s["tasks"][b]
            if owned(t, cur):
                cur["until"] = now + LIFETIME
                files[marker(repo.name, "locks", b)] = dump(cur, True)
        return files, expired
    return repo.change("Check and renew active blocks", edit)


def reserve(repo, device, n, cancelled=None, eligible=None, replacement=None):
    require(re.fullmatch(r"[A-Za-z0-9_-]{1,32}", device), "请用简短的匿名设备代号")
    require(n > 0, "至少申请一块")

    def edit(s, now):
        if cancelled and cancelled():
            return {}, []
        tickets, files = [], {}
        sweep(s, now, files)
        # The retry allowlist is a snapshot of claim IDs, never just block numbers.
        if replacement is not None:
            # A concurrent replacement must never redirect this run to another block.
            b, claim = replacement
            old = s["tasks"].get(b)
            require(old and old["status"] == "done" and old["claim"] == claim,
                    "目标块已被领取或更新，本次不覆盖")
            candidates = [b]
        else:
            candidates = [b for b, t in s["tasks"].items() if t["status"] == "pending"]
            if eligible:
                candidates.extend(b for b, t in s["tasks"].items() if t["status"] == "error"
                                  and eligible.get(b) == t["claim"])
        for b in candidates[:n]:
            old = s["tasks"][b]
            if old["status"] == "error":
                files[marker(repo.name, "errors", b)] = None
            t = dict(count=old["count"], status="running", device=device,
                     started=now, until=now+LIFETIME, claim=uuid.uuid4().hex)
            s["tasks"][b] = t
            files[marker(repo.name, "locks", b)] = dump(t, True)
            tickets.append(dict(batch=b, **t))
        return files, tickets
    return repo.change("Reserve available blocks", edit, cancelled=cancelled)


def finish(repo, reports, abort=lambda: ""):
    """An interrupted run never publishes an uncommitted success."""
    interruption = ""

    def edit(s, now):
        nonlocal interruption
        interruption = abort()
        files, status = {}, {}
        for r in reports:
            t = r["ticket"]
            b = t["batch"]
            current = s["tasks"][b]
            if not owned(t, current):
                if current.get("claim") == t["claim"] and current["status"] in ("done", "error"):
                    status[b] = current["status"]
                else:
                    status[b] = "stale"
                continue
            error = interruption or r.get("error")
            if current["until"] <= now:
                error = "device_offline"
            if not error:
                content = encode(r["items"])
                require(len(r["ids"]) == current["count"], "结果与块大小不匹配")
                validate(content, r["ids"])
            usage = r.get("usage") or {}
            s["attempts"] += 1
            if not {"input_tokens", "output_tokens"} <= set(usage):
                s["missing_usage"] += 1
            for k in ("input_tokens", "output_tokens"):
                s[k] += usage.get(k, 0)
            entry = dict(count=current["count"], device=current["device"], claim=t["claim"],
                         started=current["started"], ended=now)
            if error:
                entry.update(status="error", reason=error)
                files[marker(repo.name, "errors", b)] = dump(entry, True)
            else:
                entry.update(status="done", sha256=sha(content), oid=blob(content, repo.algo))
                files[result_path(repo.name, b)] = content
            detail = dict(batch=b, model=CONFIG["model"], effort=CONFIG["effort"],
                          seconds=r.get("seconds"), calls=r.get("calls", 0), usage=usage, **entry)
            files[marker(repo.name, "usage", b+"-"+t["claim"])] = dump(detail, True)
            files[marker(repo.name, "locks", b)] = None
            s["tasks"][b] = entry
            status[b] = entry["status"]
        return files, status
    return repo.change("Record block outcomes", edit, cancelled=lambda: interruption != abort(),
                       urgent=abort)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="检查工作区中已失联的任务")
    p.add_argument("--workspace", default=YEAR)
    p.add_argument("--expire", action="store_true", required=True)
    p.add_argument("--apply", action="store_true", required=True)
    a = p.parse_args()
    with Repo(a.workspace) as repository:
        print(heartbeat(repository))
