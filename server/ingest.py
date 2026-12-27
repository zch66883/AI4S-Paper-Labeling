"""Append prepared JSONL blocks. Mac imports also check IDs before adding a block."""
import json
import re
from threading import BoundedSemaphore

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from common import SIZE, dump, identity, manifest, sha, upload_workspace
from monitor import initial, totals
from validate import plan, PaperTooLong

MAX_BYTES = 4 * 1024**2
SLOTS = BoundedSemaphore(2)
FIELDS = {"id", "title", "article_type", "abstract", "keywords"}


def reject(status, reason):
    raise HTTPException(status, reason)


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def text(value):
    return isinstance(value, str) and "\0" not in value and not re.search(r"[\ud800-\udfff]", value)


def decode_block(body):
    if not body or body.count(b"\n") > SIZE:
        reject(422, "expected 1 to 300 JSONL records")
    if b"\r" in body.replace(b"\r\n", b"\n"):
        reject(422, "unexpected carriage return in JSONL record")
    rows = []
    for position, raw in enumerate(body[:-1].split(b"\n"), 1):
        try:
            p = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            reject(422, f"invalid UTF-8 JSON at line {position}")
        if not isinstance(p, dict) or p.keys() != FIELDS:
            reject(422, f"expected exactly five paper fields at line {position}")
        key, words = p["id"], p["keywords"]
        valid_id = (text(key) and key.strip() and len(key) <= 1024) or (
            type(key) is int and len(str(key)) <= 1024)
        if not (valid_id
                and text(p["title"]) and text(p["abstract"]) and p["abstract"].strip()
                and (p["article_type"] is None or text(p["article_type"]))
                and (words is None or isinstance(words, list) and all(map(text, words)))):
            reject(422, f"invalid field type, id or empty abstract at line {position}")
        rows.append((key, p))
    if not 1 <= len(rows) <= SIZE:
        reject(422, "expected 1 to 300 JSONL records")
    try:
        # Reject impossible single papers before the queue can be poisoned. The
        # scheduler may still split a large valid block into multiple model calls.
        groups = plan(rows)
    except PaperTooLong:
        reject(422, "a single paper exceeds the model input limit")
    return [key for key, _ in rows], len(groups) > 1


def receipt(ws, upload_id, row):
    return dict(workspace=ws, upload_id=upload_id, batch=row["batch"],
                count=row["nrows"], sha256=row["dig"], created_workspace=row["created_workspace"])


def upload_sender(db, fingerprint, ws, *, creating):
    # Direct credentials remain per workspace. Automatic access is computed by
    # the same view as claims. Only devices that follow new shared workspaces
    # may create one. This never grants access to another existing workspace.
    device = db.execute("""SELECT device FROM ingest_device_access
                           WHERE fingerprint=%s AND (ws=%s OR (%s AND can_create))
                           LIMIT 1""", (fingerprint, ws, creating)).fetchone()
    if device:
        # Independent upload-only senders cannot contain a colon.
        return "device:" + device["device"]
    source = db.execute("""SELECT sender,workspaces,all_years FROM ingest_uploaders
                           WHERE fingerprint=%s""", (fingerprint,)).fetchone()
    if source and (ws in source["workspaces"] or
                   source["all_years"] and re.fullmatch("[0-9]{4}", ws)):
        return source["sender"]
    reject(403, "upload not authorized")


def matching(db, ws, ids):
    return [r["pos"] for r in db.execute("SELECT public.ingest_matches(%s,%s) AS pos", (ws, Jsonb(ids)))]


def known_ids(pool, fingerprint, ws, body):
    """A read-only tail lookup. No paper text, workspace creation or queued task."""
    try:
        upload_workspace(ws)
        keys = json.loads(body.decode("utf-8"))
        if not (isinstance(keys, list) and len(keys) < SIZE and all(
                (type(v) is int or text(v)) and str(v).strip() and len(str(v)) <= 1024 for v in keys)):
            raise ValueError()
    except (ValueError, RecursionError):
        reject(422, "invalid workspace or ID list")
    with pool.connection() as db:
        row = db.execute("SELECT enabled,synthetic FROM workspaces WHERE name=%s", (ws,)).fetchone()
        sender = upload_sender(db, fingerprint, ws, creating=row is None)
        if not sender.startswith("device:"):
            reject(403, "device required for ID lookup")
        if row and (not row["enabled"] or row["synthetic"]):
            reject(409, "workspace not open for upload")
        return dict(workspace=ws, sha256=sha(body), positions=matching(db, ws, keys) if row and keys else [])


def publish(pool, fingerprint, ws, upload_id, body, *, relay=False, manual=False):
    try:
        upload_workspace(ws)
    except ValueError:
        reject(422, "invalid workspace")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", upload_id):
        reject(422, "invalid Idempotency-Key")
    if not body.endswith(b"\n"):
        body += b"\n"
    if len(body) > MAX_BYTES:
        reject(413, "block exceeds 4 MiB")
    with pool.connection() as db:
        dig = sha(body)
        # Serialize only writers to this workspace, including its first creation.
        # Normal reservations take the same shared maintenance lock as this one.
        db.execute("SELECT pg_advisory_xact_lock_shared(300,hashtext(%s))", (ws,))
        db.execute("SELECT pg_advisory_xact_lock(301,hashtext(%s))", (ws,))
        row = db.execute("""SELECT enabled,synthetic,manifest,identity FROM workspaces
                            WHERE name=%s""", (ws,)).fetchone()
        sender = upload_sender(db, fingerprint, ws, creating=row is None)
        if relay and not sender.startswith("device:"):
            reject(403, "device required for Mac import")
        if row and (not row["enabled"] or row["synthetic"]):
            reject(409, "workspace not open for upload")
        old = db.execute("""SELECT batch,nrows,dig,created_workspace FROM ingest_blocks
                            WHERE ws=%s AND sender=%s AND upload_id=%s""",
                         (ws, sender, upload_id)).fetchone()
        if old:
            if old["dig"] != dig:
                reject(409, "upload id conflict")
            return receipt(ws, upload_id, old)
        ids, needs_split = decode_block(body)
        n = len(ids)
        if relay:
            if n != SIZE and not manual:
                reject(422, "a short block requires manual upload")
            if len(set(ids)) != n:
                reject(422, "duplicate paper ids in import")
            # Check AFTER replay lookup and UNDER the workspace append lock.
            # An overlap never publishes a partial block. The Mac can remove
            # the confirmed positions and fill up to 300 again in source order.
            if row:
                matches = matching(db, ws, ids)
                if matches:
                    reject(409, dict(code="known_ids", positions=matches, sha256=dig,
                                     workspace=ws, upload_id=upload_id))
        if db.execute("SELECT 1 FROM batches WHERE ws=%s AND dig=%s", (ws, dig)).fetchone():
            reject(409, "identical block already exists")
        if row is None:
            batch, first = "001", 1
            info = dict(first=first, stride=1, count=n, bytes=len(body), sha256=dig)
            base = dict(year=ws, count=n, size=SIZE, layout="sequential",
                        source_sha256=dig, batches={batch: info})
            if needs_split:
                base["needs_subbatches"] = [batch]
            raw = dump(base, True)
            m = manifest(ws, raw)
            ledger = initial(m)
            ledger["totals"] = totals(ledger)
            db.execute("""INSERT INTO workspaces
                (name,manifest,identity,revision,ledger,enabled,share_with_devices)
                VALUES (%s,%s,%s,%s,%s,true,true)""",
                       (ws, raw, identity(m), "sha256:" + dig, dump(ledger)))
        else:
            m = manifest(ws, row["manifest"])
            if identity(m) != row["identity"]:
                reject(409, "workspace version mismatch")
            last = db.execute("""SELECT batch,first_row,nrows FROM ingest_blocks
                                 WHERE ws=%s ORDER BY first_row DESC LIMIT 1""", (ws,)).fetchone()
            base = len(m["batches"])
            index = int(last["batch"]) if last else base
            first = last["first_row"] + last["nrows"] if last else m["count"] + 1
            if index < base or first <= m["count"] or index >= 2_147_483_647:
                reject(409, "workspace append position invalid")
            batch = f"{index+1:03d}"
        db.execute("""INSERT INTO batches(ws,batch,body,dig,ids)
                      VALUES(%s,%s,%s,%s,%s)""", (ws, batch, body, dig, Jsonb(ids)))
        db.execute("INSERT INTO tasks(ws,batch,t) VALUES(%s,%s,%s)",
                   (ws, batch, Jsonb(dict(status="pending", count=n))))
        saved = db.execute("""INSERT INTO ingest_blocks
            (ws,batch,sender,upload_id,dig,first_row,nrows,nbytes,created_workspace)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING batch,nrows,dig,created_workspace""",
                           (ws, batch, sender, upload_id, dig, first, n, len(body), row is None)).fetchone()
        return receipt(ws, upload_id, saved)
