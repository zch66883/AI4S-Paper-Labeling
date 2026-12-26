"""Check 2.2 migration and live expansion on a private database, API and simulated Macs."""
from contextlib import ExitStack
from http.client import HTTPConnection
from io import BytesIO
import json
import secrets
import sys
import tempfile
import time
from unittest.mock import patch

from database import Client, Replies, ROOT, check, cluster, dump, local_api, scalar
from common import sha
from continuity import exercise, finished, no_papers
from recovery import state, wait_until
from workset import add, verify
import devices


def create(db, name, enabled=False):
    body = dump(dict(id=1, extra="sample_title"))
    raw = dump(dict(year=name, size=300, count=1, layout="sequential", source_sha256=sha(body),
                    batches={"001":dict(first=1, stride=1, count=1, bytes=len(body), sha256=sha(body))}))
    add(db, name, raw, BytesIO(body))
    verify(db, name, raw)
    if enabled:
        enable(db, name)
    db.commit()


def enable(db, name):
    db.execute("UPDATE workspaces SET enabled=true WHERE name=%s", (name,))
    db.commit()


def grant(db, name, device):
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO credentials(fingerprint,ws,device) VALUES(%s,%s,%s)",
               (sha(token.encode()), name, device))
    db.commit()
    return token


def get(port, token, path="access", expected=200):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Authorization":"Bearer " + token} if token else {}
        conn.request("GET", "/v1/" + path, headers=headers)
        response = conn.getresponse()
        assert response.status == expected, (path, response.status)
        return json.loads(response.read())
    finally:
        conn.close()


def main():
    with ExitStack() as stack:
        sock, db = stack.enter_context(cluster(automatic_access=False))
        for name in ("old", "private"):
            create(db, name, True)
        a = grant(db, "old", "alpha")
        b = grant(db, "old", "beta")
        other = grant(db, "private", "beta")
        migration = (ROOT / "server/automatic_access.sql").read_text()
        before = db.execute("SELECT fingerprint,ws,device FROM credentials ORDER BY 1").fetchall()
        db.execute(migration)
        db.commit()
        assert not scalar(db, "SELECT bool_or(share_with_devices) FROM workspaces")
        assert before == db.execute("SELECT fingerprint,ws,device FROM credentials ORDER BY 1").fetchall()
        assert not scalar(db, "SELECT count(*) FROM automatic_access")
        port, proxy = stack.enter_context(local_api(sock))

        def sql(statement):
            result = scalar(db, statement)
            db.commit()
            return result

        def mac(token, device):
            c = Client(stack.enter_context(tempfile.TemporaryDirectory()), port, "old")
            c.authorize(token, device)
            return c

        one, two = mac(a, "alpha"), mac(b, "beta")
        config = one.local / "database.json"
        original = config.read_bytes()
        get(port, None, expected=401)
        get(port, "x"*44, expected=403)
        get(port, a, "private/snapshot", 403)
        get(port, b, "private/snapshot", 403)
        assert get(port, other, "private/snapshot")["device"] == "beta"
        assert get(port, a) == dict(device="alpha", workspaces=[])
        assert len(json.loads(one.call("portal", "status"))) == 1
        assert not scalar(db, "SELECT count(*) FROM requests")
        print("PASS  2.2 原凭证保留，未授权旧区和同设备原有分区凭证仍隔离")

        # Hold an actual simulated session until the new workspace is visible, while
        # forcing the dashboard cache to keep serving the old list to the scheduler.
        one.mode("wait")
        cli = one.bin / "codex"
        cli.write_text(cli.read_text().replace("time.sleep(30)",
                       "while not (local/'release').exists(): time.sleep(.05)"))
        with exercise(one, "--workers", "1", "--until-empty") as proc:
            wait_until(lambda: any(one.local.glob("started-*")))
            original_claim = scalar(db, "SELECT t->>'claim' FROM tasks WHERE ws='old'")
            create(db, "new")
            assert get(port, a)["workspaces"] == []
            get(port, a, "new/snapshot", 403)
            enable(db, "new")
            assert get(port, a) == dict(device="alpha", workspaces=["new"])
            assert get(port, b) == dict(device="beta", workspaces=["new"])
            assert devices.inventory(sql) == {"alpha":["new","old"], "beta":["new","old","private"]}
            assert not scalar(db, "SELECT count(*) FROM credentials WHERE ws='new'")
            proxy.log.clear()
            wait_until(lambda: "heartbeat" in proxy.log)
            assert proc.poll() is None and state(one)["pid"] == proc.pid
            assert scalar(db, "SELECT t->>'claim' FROM tasks WHERE ws='old'") == original_claim
            assert not scalar(db, "SELECT count(*) FROM requests WHERE ws='new'")
            (one.local/"release").touch()
            output = finished(proc)
        assert "完成 2 块" in output and state(one)["pid"] == proc.pid
        assert scalar(db, "SELECT claim FROM results WHERE ws='old'") == original_claim
        assert scalar(db, "SELECT count(*) FROM results WHERE ws='new'") == 1
        assert config.read_bytes() == original
        sys.modules["api"].cache.clear()
        rows = json.loads(two.call("portal", "status", "new"))
        assert {w["name"] for w in rows} == {"old", "new"}
        assert next(w for w in rows if w["name"]=="new")["device"] == "beta"
        assert all("token" not in w for w in rows)
        no_papers(one)
        print("PASS  在途开放新区，原进程续期并结算原领取号，自动跨区，第二台 Mac 无需导入")

        fixed = grant(db, "old", "limited")
        db.execute("UPDATE credentials SET follow_new=false WHERE device='limited'")
        db.commit()
        with check.fixture(db, 1) as (synthetic, _, keys):
            assert not get(port, keys[0])["workspaces"]
            get(port, keys[0], "new/snapshot", 403)
            get(port, a, synthetic+"/snapshot", 403)
        assert not get(port, fixed)["workspaces"]
        get(port, fixed, "new/snapshot", 403)
        create(db, "restricted", True)
        db.execute("UPDATE workspaces SET share_with_devices=false WHERE name='restricted'")
        db.execute(migration)
        db.commit()
        assert get(port, a)["workspaces"] == ["new"]
        get(port, a, "restricted/snapshot", 403)
        print("PASS  限定授权、合成区、未共享区均隔离，重复应用迁移不改变授权")

        create(db, "future", True)
        one.mode("normal")
        assert "完成 0 块" in one.run("--current-only")
        assert not scalar(db, "SELECT count(*) FROM requests WHERE ws='future'")
        assert "完成 1 块" in one.run("--blocks", "1")
        assert scalar(db, "SELECT count(*) FROM results WHERE ws='future'") == 1
        assert config.read_bytes() == original
        print("PASS  当前工作区不跨区，原文件仅含一个工作区也可跨区使用总块数限额")

        create(db, "resume", True)
        two.ws = "resume"
        proxy.fail.add("finish")
        try:
            with exercise(two, "--workers", "1", "--current-only") as proc:
                wait_until(lambda: state(two).get("phase")=="offline")
                assert len(list((two.local/"outbox").glob("*.json"))) == 1
                proc.kill()
                proc.wait(timeout=5)
        finally:
            proxy.fail.clear()
        proxy.log.clear()
        two.call("worker", "recover")
        assert "claim" not in proxy.log and proxy.log.count("finish") == 1
        assert scalar(db, "SELECT count(*) FROM results WHERE ws='resume'") == 1
        assert "完成 0 块" in two.run("--current-only")
        no_papers(two)
        print("PASS  新区直接启动、断线暂存、重启补交，不重领、不重复结算")

        create(db, "timed", True)
        one.ws = "timed"
        assert "完成 1 块" in one.run("--deadline", str(int(time.time())+60), "--errors-first")
        assert scalar(db, "SELECT count(*) FROM results WHERE ws='timed'") == 1
        assert config.read_bytes() == original
        one.ws = "old"
        print("PASS  新区作为定时领取起点，异常优先、正常完成与跨区回看")

        old = Replies.__call__
        async def legacy(self, scope, receive, send):
            if scope.get("path") == "/v1/access":
                await send({"type":"http.response.start", "status":404, "headers":[]})
                await send({"type":"http.response.body", "body":b"Not Found"})
                return
            return await old(self, scope, receive, send)
        with patch.object(Replies, "__call__", legacy):
            assert [w["name"] for w in json.loads(one.call("portal", "status"))] == ["old"]
            assert "完成 0 块" in one.run("--until-empty")
        proxy.fail.add("access")
        try:
            assert "完成 0 块" in one.run("--until-empty")
            assert [w["name"] for w in json.loads(one.call("portal", "status"))] == ["old"]
        finally:
            proxy.fail.clear()
        assert devices.remove(sql, "alpha") == 1
        get(port, a, expected=403)
        for w in ("old","new","resume"):
            get(port, a, w+"/snapshot", 403)
        assert get(port, b, "new/snapshot")["device"] == "beta"
        assert config.read_bytes() == original and scalar(db, "SELECT count(*) FROM results") == 5
        print("PASS  旧 API 只用原授权，撤销覆盖原区和所有新增区，其他设备及历史结果保留")


if __name__ == "__main__":
    main()
