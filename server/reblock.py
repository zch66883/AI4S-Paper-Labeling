"""Repack untouched runs and individual returned blocks without touching saved results.

Run as the project administrator inside the private database network. Preview is
read-only. Applying requires an explicit source manifest digest and a backup.
"""
import argparse
from collections import Counter, deque
import hashlib
import json
from pathlib import Path
import sys
import time

from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import SIZE, dump, identity, manifest, require, sha, workspace
from validate import inputs, plan


def history(db, ws):
    # No paper text or credentials in the report. Include both recorded and
    # recomputed result digests, plus historical attempts and their receipts.
    results = db.execute("""SELECT batch,claim,dig,encode(sha256(body),'hex')
        FROM results WHERE ws=%s ORDER BY batch,claim""", (ws,)).fetchall()
    require(all(x == y for _, _, x, y in results), "Stored result checksum mismatch")
    attempts = db.execute("""SELECT batch,claim,digest,encode(sha256(convert_to(entry::text,'utf8')),'hex'),
        encode(sha256(source),'hex') FROM attempts WHERE ws=%s ORDER BY batch,claim""", (ws,)).fetchall()
    return results, attempts


def read_block(db, ws, key, m):
    body, dig, ids = db.execute("SELECT body,dig,ids FROM batches WHERE ws=%s AND batch=%s",
                                (ws, key)).fetchone()
    info = m["batches"][key]
    require(dig == info["sha256"] and len(body) == info["bytes"], "Invalid size or digest")
    rows = inputs(key, m, body)
    require([x for x, _ in rows] == ids, "Stored IDs do not match source")
    return body, rows


def verify_source(db, ws, m, tasks):
    """Restore the original row order, including holes occupied by old completed blocks."""
    h = hashlib.sha256()
    first = 1
    multi = []
    counts = Counter()
    for k, entry in sorted(m["batches"].items(), key=lambda item: item[1]["first"]):
        require(entry["stride"] == 1 and entry["first"] == first and
                tasks[k]["count"] == entry["count"], "Overlapping or missing rows")
        body, rows = read_block(db, ws, k, m)
        if tasks[k]["status"] == "pending":
            groups = plan(rows)
            counts[len(groups)] += 1
            if len(groups) > 1:
                multi.append(k)
        first += len(rows)
        h.update(body)
    require(first == m["count"]+1 and h.hexdigest() == m["source_sha256"], "Source changed")
    return sorted(multi), dict(sorted(counts.items()))


def current(db, ws):
    return dict(db.execute("SELECT batch,t FROM tasks WHERE ws=%s ORDER BY batch::int", (ws,)))


def migrate(db, ws, expected=None, wait=0):
    """One transaction per workspace. Never split, expire or replace a live ticket."""
    apply = expected is not None
    if apply:
        # /claim uses the shared counterpart, existing workers can finish and renew.
        db.execute("SET LOCAL lock_timeout='8s'")
        db.execute("SELECT pg_advisory_xact_lock(300,hashtext(%s))", (ws,))
        until = time.monotonic() + wait
        while db.execute("SELECT 1 FROM tasks WHERE ws=%s AND state='running' LIMIT 1", (ws,)).fetchone():
            require(time.monotonic() < until, "Active tasks remain, no changes applied")
            time.sleep(2)
    row = db.execute("SELECT manifest,identity FROM workspaces WHERE name=%s" +
                     (" FOR UPDATE" if apply else ""), (ws,)).fetchone()
    require(row, "Missing workspace")
    raw, old_id = row
    m = manifest(ws, raw)
    require(identity(m) == old_id, "Input identity mismatch")
    require(m["layout"] == "sequential" and m["size"] > SIZE and not m.get("block_size"),
            "Only original sequential workspaces are eligible")
    require(not apply or expected == sha(raw), "Manifest changed since preview")
    old = current(db, ws)
    require(old.keys() == m["batches"].keys() and
            db.execute("SELECT count(*) FROM batches WHERE ws=%s", (ws,)).fetchone()[0] == len(old),
            "Queue and manifest differ")
    results, attempts = history(db, ws)
    protected = {b for b, *_ in results}
    past = {b for b, *_ in attempts}
    result_ids = {(b,c,dig) for b,c,dig,_ in results}
    require(all((b,t["claim"],t["sha256"]) in result_ids for b,t in old.items() if t["status"]=="done"),
            "Completed task has no matching result")
    require(not apply or all(t["status"] != "running" for t in old.values()), "Live task")
    fresh = {k for k,t in old.items() if t["status"] == "pending" and k not in protected
             and k not in past and not t.get("failures") and not t.get("requeued") and not t.get("claim")}
    returned = {k for k,t in old.items() if t["status"] == "pending" and k not in protected
                and (t.get("failures") == 1 or t.get("requeued"))}
    fixed = old.keys() - fresh - returned
    require(all(old[k]["status"] != "pending" or k in protected for k in fixed),
            "Unexpected pending history")
    updated = {k:old[k] for k in fixed}
    metas = {k:m["batches"][k] for k in fixed}
    next_id = len(old) + 1
    source = hashlib.sha256()
    rewritten = hashlib.sha256()
    calls = Counter()
    multi = []
    if apply:
        db.execute("""CREATE TEMP TABLE reblock_stage(
            batch text PRIMARY KEY, body bytea, dig text, ids jsonb, task jsonb) ON COMMIT DROP""")

    def write(key, lines, start, previous=None):
        nonlocal next_id
        if key is None:
            key = f"{next_id:03d}"
            next_id += 1
        require(key not in updated and key not in fixed and 0 < len(lines) <= SIZE, "Bad target")
        body = b"".join(lines)
        rewritten.update(body)
        meta = dict(count=len(lines), first=start, stride=1, bytes=len(body), sha256=sha(body))
        metas[key] = meta
        task = dict(status="pending",count=len(lines))
        if previous:
            # Do not attach a previous claim to a second job, or mix retries with fresh rows.
            prev = old[previous]
            task = dict(prev, count=len(lines)) if key == previous else dict(
                task, failures=prev["failures"], ended=prev.get("ended"), reason=prev.get("reason"))
            if prev.get("requeued"):
                task["requeued"] = True
            meta["previous_batch"] = previous
        updated[key] = task
        rows = inputs(key, {"batches":metas}, body)
        groups = plan(rows)
        calls[len(groups)] += 1
        if len(groups) > 1:
            multi.append(key)
        if apply:
            db.execute("INSERT INTO reblock_stage VALUES(%s,%s,%s,%s,%s)",
                       (key,body,meta["sha256"],Jsonb([i for i,_ in rows]),Jsonb(task)))

    ordered = sorted(old, key=lambda k:m["batches"][k]["first"])
    first = 1
    pos = 0
    while pos < len(ordered):
        k = ordered[pos]
        end = pos+1
        if k in fresh:
            while end < len(ordered) and ordered[end] in fresh:
                end += 1
        keys = ordered[pos:end]
        free = deque(keys)
        start = first
        buffer = deque()
        for key in keys:
            info = m["batches"][key]
            require(info["stride"]==1 and info["first"]==first and old[key]["count"]==info["count"],
                    "Unexpected row order or count")
            body, rows = read_block(db,ws,key,m)
            first += len(rows)
            source.update(body)
            if key in fixed:
                rewritten.update(body)
                if old[key]["status"]=="pending":
                    n = len(plan(rows))
                    calls[n] += 1
                    if n > 1:
                        multi.append(key)
                continue
            buffer.extend(body.splitlines(keepends=True))
            while len(buffer) >= SIZE:
                write(free.popleft() if free else None, [buffer.popleft() for _ in range(SIZE)],
                      start, k if k in returned else None)
                start += SIZE
        if buffer:
            write(free.popleft() if free else None, list(buffer), start, k if k in returned else None)
        require(k in fixed or not free, "Migration would delete a historical key")
        pos = end
    require(first == m["count"] + 1 and source.hexdigest() == rewritten.hexdigest() == m["source_sha256"],
            "Full source reconstruction failed")
    require(fresh or returned, "No pending data")
    # Keep the existing wire-format capacity so deployed 2.1 clients can read
    # mixed manifests. block_size is the size of newly assigned work.
    data = json.loads(raw)
    data.update(block_size=SIZE, needs_subbatches=sorted(multi), previous_identity=old_id,
                batches={k:metas[k] for k in sorted(metas,key=int)})
    if fixed or returned:
        data["layout"]="preserved-v1"
    new = dump(data, True)
    new_m = manifest(ws,new)
    new_id = identity(new_m)
    def status(rows):
        return {s:sum(t["count"] for t in rows.values() if t["status"] == s)
                for s in ("pending","running","error","done")}
    require(status(old) == status(updated), "Paper counts changed")
    if apply:
        db.execute("""INSERT INTO batches(ws,batch,body,dig,ids)
            SELECT %s,batch,body,dig,ids FROM reblock_stage
            ON CONFLICT(ws,batch) DO UPDATE SET body=excluded.body,dig=excluded.dig,ids=excluded.ids""", (ws,))
        changed = db.execute("""INSERT INTO tasks(ws,batch,t)
            SELECT %s,batch,task FROM reblock_stage
            ON CONFLICT(ws,batch) DO UPDATE SET t=excluded.t WHERE tasks.state='pending'""", (ws,))
        db.execute('DROP TABLE pg_temp.reblock_stage')
        require(changed.rowcount == len(updated)-len(fixed), "Task status changed")
        require(db.execute("""UPDATE workspaces SET manifest=%s,identity=%s
            WHERE name=%s AND identity=%s""",(new,new_id,ws,old_id)).rowcount==1, "Concurrent migration")
        require(current(db,ws) == updated and history(db,ws) == (results,attempts),
                "Historical tasks, attempts or results changed")
        require(verify_source(db,ws,new_m,updated) == (sorted(multi),dict(calls)),
                "Unexpected input after migration")
    return dict(workspace=ws, original=sha(raw), proposed=sha(new), old_blocks=len(old),
                new_blocks=len(updated), protected_results=len(results), attempts=len(attempts),
                results_digest=sha(dump(results)), papers=status(old), returned=len(returned),
                pending_by_prompt_count=dict(calls), max_new_rows=SIZE)


if __name__=="__main__":
    from import_snapshot import join_db
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--apply",metavar="ORIGINAL_MANIFEST_SHA256")
    parser.add_argument("--wait",type=int,default=0)
    args=parser.parse_args()
    with join_db() as db:
        if not args.apply:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result=migrate(db,workspace(args.workspace),args.apply,args.wait)
    print("committed" if args.apply else "preview",json.dumps(result,sort_keys=True))
