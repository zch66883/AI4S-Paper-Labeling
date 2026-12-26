"""Load a new sequential workset, then read it back before opening the queue.

The source is a JSONL file or gzip stream with an independently prepared manifest.
This utility is for an administrator on the private database network.
"""
import argparse
import gzip
import hashlib
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import SIZE, dump, identity, manifest, require, sha, workspace
from monitor import initial, totals
from validate import inputs


def load_manifest(name, raw):
    m = manifest(workspace(name), raw)
    require(m["layout"] == "sequential", "Only new, sequential worksets can be initialized here")
    first = 1
    for i, info in enumerate(m["batches"].values(), 1):
        require(info["first"] == first and info["stride"] == 1, "Invalid row order")
        require(0 < info["bytes"] <= 32 * 1024**2 and (i == len(m["batches"]) or info["count"] == SIZE),
                "Invalid block size")
        first += info["count"]
    return m


def add(db, name, raw, source):
    from psycopg.types.json import Jsonb
    m = load_manifest(name, raw)
    require(not db.execute("SELECT 1 FROM workspaces WHERE name=%s", (name,)).fetchone(),
            "Workspace already exists")
    ledger = initial(m)
    ledger["totals"] = totals(ledger)
    revision = "sha256:" + m["source_sha256"]
    db.execute("""INSERT INTO workspaces(name,manifest,identity,revision,ledger)
                  VALUES(%s,%s,%s,%s,%s)""", (name, raw, identity(m), revision, dump(ledger)))
    digest = hashlib.sha256()
    for b, info in m["batches"].items():
        body = source.read(info["bytes"])
        require(len(body) == info["bytes"], f"Short block {b}")
        ids = [row[0] for row in inputs(b, m, body)]
        digest.update(body)
        db.execute("INSERT INTO batches(ws,batch,body,dig,ids) VALUES(%s,%s,%s,%s,%s)",
                   (name, b, body, info["sha256"], Jsonb(ids)))
        db.execute("INSERT INTO tasks(ws,batch,t) VALUES(%s,%s,%s)", (name, b, Jsonb(ledger["tasks"][b])))
        if int(b) % 100 == 0:
            print(name, int(b), "blocks processed", flush=True)
    require(source.read(1) == b"" and digest.hexdigest() == m["source_sha256"], "Source checksum mismatch")


def verify(db, name, raw):
    """Read back all original bytes, IDs and pending tasks. Never alter existing state."""
    m = load_manifest(name, raw)
    row = db.execute("""SELECT manifest,identity,revision,synthetic,
        (SELECT count(*) FROM batches WHERE ws=w.name),(SELECT count(*) FROM tasks WHERE ws=w.name),
        (SELECT count(*) FROM attempts WHERE ws=w.name),(SELECT count(*) FROM results WHERE ws=w.name)
        FROM workspaces w WHERE name=%s""", (name,)).fetchone()
    count = len(m["batches"])
    require(row == (raw, identity(m), "sha256:" + m["source_sha256"], False, count, count, 0, 0),
            "Workspace mismatch or no longer a fresh workspace")
    digest = hashlib.sha256()
    for b, info in m["batches"].items():
        body, stored, ids, task = db.execute("""SELECT body,dig,ids,t FROM batches JOIN tasks USING(ws,batch)
                                               WHERE ws=%s AND batch=%s""", (name,b)).fetchone()
        require(sha(body) == stored == info["sha256"] and len(body) == info["bytes"], f"Digest mismatch {b}")
        require(task == {"status": "pending", "count": info["count"]}, f"Unexpected task {b}")
        require([row[0] for row in inputs(b,m,body)] == ids, f"ID mismatch {b}")
        digest.update(body)
    require(digest.hexdigest() == m["source_sha256"], "Database checksum mismatch")
    print(name, "verified", count, "blocks,", m["count"], "rows,", digest.hexdigest(), flush=True)


def main():
    from import_snapshot import join_db
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["import", "verify"])
    p.add_argument("--workspace", required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--source", type=Path)
    a = p.parse_args()
    raw = a.manifest.read_bytes()
    with join_db() as db:
        if a.action == "import":
            require(a.source, "Missing source")
            reader = gzip.open if a.source.suffix == ".gz" else open
            with reader(a.source, "rb") as stream:
                add(db, a.workspace, raw, stream)
            print(a.workspace, "validated input; pending commit with distribution disabled")
        else:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            verify(db, a.workspace, raw)


if __name__ == "__main__":
    main()
