"""Database-only acceptance tests. No external server, real credentials, or model account.

Run with Python 3.11+ and the server dependencies, plus pgserver or PostgreSQL 16
on PATH. The temporary cluster listens only on a private Unix socket. The local
API uses an ephemeral port, never the production SSH tunnel.
"""
import ast
from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess as sp
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch

import psycopg
import psycopg_pool
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "server")]
import check
from common import dump

def binaries():
    if shutil.which("initdb") and shutil.which("pg_ctl"):
        return Path(shutil.which("initdb")).parent
    import pgserver
    return Path(pgserver.__file__).parent / "pginstall" / "bin"


@contextmanager
def cluster(*, automatic_access=True, ingest=True):
    with TemporaryDirectory(prefix="ai4s-pg-", dir="/tmp") as td:
        base = Path(td)
        bin_dir = binaries()
        data = base / "data"
        sp.run([bin_dir / "initdb", "-D", data, "-U", "postgres", "--no-locale",
                "-A", "trust", "-E", "UTF8"], check=True, stdout=sp.DEVNULL)
        ctl = [bin_dir / "pg_ctl", "-D", data, "-w", "-t", "30"]
        sp.run([*ctl, "-l", base / "postgres.log", "-o",
                f"-k {td} -h '' -c shared_buffers=24MB -c max_connections=24", "start"],
               check=True, stdout=sp.DEVNULL)
        try:
            with psycopg.connect(host=td, user="postgres", dbname="postgres", autocommit=True) as db:
                db.execute("CREATE DATABASE ai4s")
                db.execute("CREATE ROLE ai4s_worker LOGIN")
                db.execute("CREATE ROLE ai4s_viewer LOGIN")
            with psycopg.connect(host=td, user="postgres", dbname="ai4s") as db:
                db.execute((ROOT / "server/schema.sql").read_text())
                if automatic_access:
                    db.execute((ROOT / "server/automatic_access.sql").read_text())
                    if ingest:
                        db.execute((ROOT / "server/ingest.sql").read_text())
                        db.execute("ALTER ROLE ai4s_ingest LOGIN")
                db.commit()
                yield td, db
        finally:
            sp.run([*ctl, "-m", "fast", "stop"], check=True, stdout=sp.DEVNULL)


class Replies:
    """Drop the first response only after the application has committed the request."""
    def __init__(self, app):
        self.app = app
        self.drop = set()
        self.fail = set()
        self.always_drop = set()
        self.log = []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        action = scope["path"].rsplit("/", 1)[-1]
        self.log.append(action)
        if action in self.fail:
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        if action not in self.drop and action not in self.always_drop:
            return await self.app(scope, receive, send)
        self.drop.discard(action)
        messages = []
        async def record(message):
            messages.append(message)
        await self.app(scope, receive, record)
        assert messages[0]["status"] == 200
        await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": b""})


@contextmanager
def local_api(socketdir, *, uploads=False):
    # Redirect only database connection setup. The endpoint code and SQL stay unchanged.
    read_text = Path.read_text
    is_file = Path.is_file
    def present(p):
        return uploads if p == Path("/run/secrets/ingest") else is_file(p)
    pool = psycopg_pool.ConnectionPool
    def read(p, *args, **kwargs):
        if p.parent == Path("/run/secrets"):
            return "local-fixture"
        return read_text(p, *args, **kwargs)
    class LocalPool(pool):
        def __init__(self, *args, **kwargs):
            assert kwargs["kwargs"]["host"] == "db"
            kwargs["kwargs"]["host"] = socketdir
            super().__init__(*args, **kwargs)
    with patch.object(Path, "read_text", read), patch.object(Path, "is_file", present), \
            patch.object(psycopg_pool, "ConnectionPool", LocalPool):
        api = importlib.import_module("api")
    proxy = Replies(api.app)
    with socket.socket(socket.AF_INET) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(proxy, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [s]}, daemon=True)
        thread.start()
        try:
            for _ in range(300):
                if server.started:
                    break
                assert thread.is_alive()
                time.sleep(.05)
            assert server.started
            yield port, proxy
        finally:
            server.should_exit = True
            thread.join(20)
            assert not thread.is_alive()


class Client:
    def __init__(self, folder, port, space):
        self.root = Path(folder)
        self.ws = space
        self.local = self.root / ".local"
        self.local.mkdir(mode=0o700)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        os.symlink(sys.executable, self.bin / "python3")
        (self.root / "scripts").mkdir()
        for script in ["common", "tunnel", "portal", "dbclient", "monitor", "validate", "run", "worker", "claim", "resilience", "quota"]:
            src = (ROOT / "scripts" / (script + ".py")).read_text()
            if script == "tunnel":
                assert "PORT = 18080" in src
                src = src.replace("PORT = 18080", f"PORT = {port}")
            (self.root / "scripts" / (script + ".py")).write_text(src)
        shutil.copytree(ROOT / "rules", self.root / "rules")
        shutil.copyfile(ROOT/"scripts/import_papers.py", self.root/"scripts/import_papers.py")
        shutil.copyfile(ROOT/"tests/demo_import.py", self.root/"scripts/demo_import.py")
        (self.root/"uploader").mkdir()
        for name in ("push.py", "relay.py", "inbox.py"):
            shutil.copyfile(ROOT/"uploader"/name, self.root/"uploader"/name)
        shutil.copyfile(ROOT / "config.json", self.root / "config.json")
        original = ast.parse((ROOT / "tests/offline.py").read_text())
        mock = next(ast.literal_eval(x.value) for x in original.body if
                    isinstance(x, ast.Assign) and getattr(x.targets[0], "id", None) == "FAKE")
        (self.bin / "codex").write_text(mock)
        (self.bin / "codex").chmod(0o700)
        (self.bin / "git").write_text('#!/bin/sh\necho invoked > "$HOME/git-called"\nexit 97\n')
        (self.bin / "git").chmod(0o700)
        self.env = dict(PATH=str(self.bin), HOME=str(self.root), LANG="en_US.UTF-8",
                        PYTHONDONTWRITEBYTECODE="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")

    def authorize(self, key, device="test-0"):
        path = self.local / "database.json"
        path.touch(mode=0o600)
        path.write_bytes(dump({"workspaces": {self.ws: {"device": device, "token": key}}}))

    def mode(self, name):
        (self.local / "mode").write_text(name)

    def call(self, command, *args, expected=0):
        p = sp.run([sys.executable, "-B", "scripts/"+command+".py", *args], cwd=self.root,
                   env=self.env, capture_output=True, timeout=60)
        text = (p.stdout+p.stderr).decode()
        assert p.returncode == expected, (p.returncode, text)
        assert not (self.root / "git-called").exists()
        return text

    def run(self, *args, expected=0):
        return self.call("run", "--workspace", self.ws, "--execute", *args, expected=expected)

    def clean(self):
        for d in (".git", "data", "monitor", "results", "git-called", ".local/metadata-v1.git",
                  ".local/catalog.git", ".local/sync.jsonl"):
            assert not (self.root / d).exists(), d


def scalar(db, sql, *args):
    return db.execute(sql, args).fetchone()[0]


def lifecycle(db, port, proxy):
    with check.fixture(db, 4, width=500) as (w, _, tokens), TemporaryDirectory() as td:
        c = Client(td, port, w)
        assert "缺少设备配置" in c.run("--blocks", "1", expected=2)
        assert "缺少设备配置" in c.call("worker", "start", "--workspace", w, expected=1)
        assert "缺少设备配置" in c.call("claim", "--workspace", w, "--expire", "--apply", expected=1)
        assert not list(c.local.glob("started-*"))
        assert scalar(db, "SELECT count(*) FROM requests WHERE ws=%s", w) == 0
        db.execute("UPDATE workspaces SET synthetic=false WHERE name=%s AND revision='test'", (w,))
        db.commit()
        try:
            rows = json.loads(c.call("monitor", "--workspaces"))
            assert len(rows) == 1 and rows[0]["count"] == 2000
            assert "0 / 4" in c.call("run", "--workspace", w)
            print("PASS no config or Git checkout: read-only queries; no implicit claims")
            c.authorize(tokens[0])
            proxy.log.clear()
            proxy.drop = {"claim", "finish"}
            summary = c.run("--blocks", "4", "--workers", "4")
            assert "完成 4 块" in summary and "连接中断" in summary and not proxy.drop
            assert len(list(c.local.glob("started-*"))) == 8
            assert not list(c.local.glob("inflight/*/ticket.json"))
            assert scalar(db, "SELECT count(*) FROM attempts WHERE ws=%s", w) == 4
            assert scalar(db, "SELECT count(*) FROM results WHERE ws=%s", w) == 4
            assert scalar(db, "SELECT count(*) FROM requests WHERE ws=%s", w) == 1
            assert proxy.log.count("batch") == 4 and proxy.log.count("finish") == 5
            print("PASS 4 x 500 papers, dropped claim + finish responses; one reservation and four results")
            first = scalar(db, "SELECT dig FROM results WHERE ws=%s AND batch='001'", w)
            proxy.log.clear()
            c.mode("revised")
            assert "完成 1 块" in c.run("--replace-block", "001")
            assert proxy.log == ["snapshot", "claim", "batch", "finish"], proxy.log
            results = db.execute("SELECT dig FROM results WHERE ws=%s AND batch='001'", (w,)).fetchall()
            assert len(results) == 2 and (first,) in results and len(set(results)) == 2
            assert not list(c.local.glob("inflight/*/ticket.json"))
            c.clean()
            print("PASS re-label with no old object store, previous result downloads or Git commands")
            c.mode("bad11")
            c.run("--replace-block", "001", expected=1)
            assert scalar(db, "SELECT count(*) FROM results WHERE ws=%s AND batch='001'", w) == 2
            assert scalar(db, "SELECT state FROM tasks WHERE ws=%s AND batch='001'", w) == "pending"
            assert not list(c.local.glob("inflight/*/ticket.json"))
            c.mode("bad10")
            c.run("--blocks", "1")
            assert scalar(db, "SELECT count(*) FROM tasks WHERE ws=%s AND state='done'", w) == 4
            assert scalar(db, "SELECT max((entry->>'calls')::int) FROM attempts WHERE ws=%s", w) == 3
            c.clean()
            print("PASS failed re-label retains history, targeted retry and 10-position repair")
        finally:
            db.execute("UPDATE workspaces SET synthetic=true WHERE name=%s AND revision='test'", (w,))
            db.commit()


if __name__ == "__main__":
    with cluster() as (socketdir, db), local_api(socketdir) as (port, proxy):
        lifecycle(db, port, proxy)
        with check.fixture(db, 100) as args:
            check.test(db, *args, base=f"http://127.0.0.1:{port}/")
        assert scalar(db, "SELECT count(*) FROM workspaces") == 0
    print("PASS temporary server and database removed")
