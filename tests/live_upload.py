"""End-to-end append, queue, reconnect and SSH tests. Private cluster and fake papers only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch
import uuid
from psycopg.types.json import Jsonb

from database import ROOT, Client, cluster, local_api, scalar
from automatic_access import create, grant, get
from common import dump, identity, manifest, sha
from monitor import initial
from continuity import exercise, finished, no_papers
from enrollment import sshd, free_port
from recovery import state, wait_until
import devices
import dbclient
from dbclient import Database

sys.path.insert(0, str(ROOT / "uploader"))
import push


def block(label, count=1):
    return b"".join(dump(dict(id=f"{label}-{i}", title="Synthetic title", article_type="unknown",
                              abstract="A simulated abstract.", keywords=["example"])) for i in range(count))


def request(port, ws, key, uid, body, expected=200, content_type="application/x-ndjson"):
    for _ in range(50):
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            headers = {"Content-Type":content_type, "Idempotency-Key":uid}
            if key:
                headers["Authorization"] = "Bearer " + key
            conn.request("POST", f"/v1/ingest/{ws}/blocks", body, headers)
            response = conn.getresponse()
            raw = response.read()
            if response.status != 429:
                assert response.status == expected, (response.status, raw[:200], expected)
                if expected != 200:
                    assert b"Synthetic title" not in raw
                    return
                record = json.loads(raw)
                assert record["sha256"] == sha(body if body.endswith(b"\n") else body+b"\n")
                assert record["upload_id"] == uid and record["workspace"] == ws
                return record
        finally:
            conn.close()
        time.sleep(.04)
    raise AssertionError("No upload slot became available")


def source(db, sender, names, years=False):
    key = secrets.token_urlsafe(32)
    db.execute("INSERT INTO ingest_uploaders VALUES(%s,%s,%s,%s)",
               (sender, sha(key.encode()), names, years))
    db.commit()
    return key


def uploader_contract():
    kit = ROOT/"uploader"
    example = kit/"example.jsonl"
    description = json.loads((kit/"openapi.json").read_bytes())
    method = description["paths"]["/v1/ingest/{workspace}/blocks"]["post"]
    raw = method["requestBody"]["content"]["application/x-ndjson"]["example"]
    assert example.read_bytes() == raw.encode("utf-8")
    offline = sp.run([sys.executable, "-B", kit/"push.py", "2017", example, "--check"],
                     capture_output=True, check=True)
    assert json.loads(offline.stdout) == dict(checked_locally=True, workspace="2017",
                          count=2, sha256=sha(raw.encode()), upload_id=sha(raw.encode()))
    assert sha(raw.encode()) in (kit/"README.md").read_text()
    with tempfile.TemporaryDirectory() as td:
        path = Path(td)/"block.jsonl"
        path.write_bytes(block(1).rstrip(b"\n"))
        assert push.prepare("2026", path)[0] == block(1)
        for bad in (block(1).replace(b'"title"', b'"id":3,"title"'),
                    block(1).replace(b"Synthetic title", b"\\u0000"),
                    block(1).replace(b"unknown", b"\\ud800"),
                    block(1).replace(b'"title"', b'\r"title"'),
                    block(1,301), b"", block(1)+b"\n", b"\xff", b"{}"):
            path.write_bytes(bad)
            try:
                push.prepare("2026", path)
            except push.UploadError:
                continue
            raise AssertionError("invalid input accepted offline")
    print("PASS  offline format check, same sample and digest in Python, OpenAPI and README")


def boundary(db, port, sender, original):
    assert not scalar(db,"SELECT has_table_privilege('ai4s_ingest','results','SELECT')")
    assert not scalar(db,"SELECT has_column_privilege('ai4s_ingest','batches','body','SELECT')")
    assert not scalar(db,"SELECT has_table_privilege('ai4s_ingest','credentials','SELECT')")
    assert not scalar(db,"SELECT has_table_privilege('ai4s_ingest','tasks','UPDATE')")
    assert not scalar(db,"SELECT has_table_privilege('ai4s_worker','ingest_uploaders','SELECT')")
    get(port, sender, expected=403)
    get(port, sender, "2026/snapshot", expected=403)
    request(port,"2026",None,"one",block(1),401)
    request(port,"2026",secrets.token_urlsafe(32),"one",block(1),403)
    request(port,"private",original,"one",block(1),403)
    request(port,"any",sender,"one",block(1),403)
    for name in ("paused", "qa"):
        request(port,name,sender,"one",block(1),409)
    request(port,"2017",sender,"one",block(1),415,"application/json")
    request(port,"2017",sender,"bad key",block(1),422)
    for bad in (b"", block(1,301), b"not JSON", block(1)+b"\n", block(1)+b"\xff", b"{}",
                block(1).replace(b'"unknown"',b'{}'), block(1).replace(b"A simulated abstract.",b"  "),
                block(1).replace(b'"title"', b'"id":1,"title"'), block(1).replace(b'"id"',b'"other"'),
                block(1).replace(b"Synthetic title", b"x"*910_000)):
        request(port,"2017",sender,"bad",bad,422)
    assert not scalar(db,"SELECT count(*) FROM workspaces WHERE name='2017'")
    assert not scalar(db,"SELECT count(*) FROM ingest_blocks")
    assert not scalar(db,"SELECT count(*) FROM requests")
    print("PASS  independent grants, invalid records, disabled and synthetic workspaces, no partial publication")


def mac(stack, port, name, token, device):
    c = Client(stack.enter_context(tempfile.TemporaryDirectory()), port, name)
    c.authorize(token, device)
    cli = c.bin/"codex"
    cli.write_text(cli.read_text().replace("time.sleep(30)",
                   "while not (local/'release').exists(): time.sleep(.05)"))
    return c


def live(db, port, proxy, sender, c):
    config = c.local/"database.json"
    before = config.read_bytes()
    anchor = db.execute("SELECT manifest,identity,ledger FROM workspaces WHERE name='2026'").fetchone()
    c.mode("wait")
    with exercise(c, "--workers","2","--follow") as proc:
        wait_until(lambda: len(list(c.local.glob("started-*")))==1)
        claim = scalar(db, "SELECT t->>'claim' FROM tasks WHERE ws='2026' AND batch='001'")
        proxy.drop.add("blocks")
        first = block("first",300)
        request(port,"2026",sender,"new-file",first,503)
        receipt = request(port,"2026",sender,"new-file",first)
        assert receipt["batch"]=="002" and not receipt["created_workspace"] and receipt["count"]==300
        request(port,"2026",sender,"new-file",block("changed"),409)
        request(port,"2026",sender,"same-content",first,409)
        other = request(port,"2017",sender,"first",block("new",2))
        assert other["created_workspace"] and other["batch"]=="001"
        wait_until(lambda: len(list(c.local.glob("started-*")))==2)
        wait_until(lambda: "heartbeat" in proxy.log)
        assert scalar(db,"SELECT t->>'claim' FROM tasks WHERE ws='2026' AND batch='001'")==claim
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws='2026' AND state='running'")==2
        assert not scalar(db,"SELECT count(*) FROM requests WHERE ws='2017'")
        assert {item["name"] for item in json.loads(c.call("portal","status"))}=={"2017","2026"}
        (c.local/"release").touch()
        c.mode("normal")
        wait_until(lambda: state(c).get("phase")=="listening" and state(c)["completed"]==3)
        # The dashboard was cached while both blocks were still running.
        selected = next(w for w in json.loads(c.call("portal","status","2026")) if w["name"]=="2026")
        assert selected["blocks"]==selected["done"]==2 and selected["running"]==0
        assert selected["count"]==selected["completed"]==301
        assert scalar(db,"SELECT claim FROM results WHERE ws='2026' AND batch='001'")==claim
        assert scalar(db,"SELECT count(*) FROM results WHERE ws='2017'")==1
        count = scalar(db,"SELECT count(*) FROM requests")
        time.sleep(.45)
        assert count==scalar(db,"SELECT count(*) FROM requests")
        # The earlier workspace has already been visited. Nothing must be restarted.
        next_block = request(port,"2026",sender,"third",block("next",2))
        assert next_block["batch"]=="003"
        wait_until(lambda: state(c).get("phase")=="listening" and state(c)["completed"]==4)
        request(port,"2016",sender,"first",block("other"))
        wait_until(lambda: state(c).get("phase")=="listening" and state(c)["completed"]==5)
        assert state(c)["pid"]==proc.pid and config.read_bytes()==before
        (c.local/"STOP-mac").touch()
        assert "完成 5 块" in finished(proc)
    assert state(c)["reason"]=="stopped"
    assert anchor==db.execute("SELECT manifest,identity,ledger FROM workspaces WHERE name='2026'").fetchone()
    assert not scalar(db, "SELECT count(*) FROM credentials WHERE ws IN ('2016','2017')")
    assert scalar(db, "SELECT count(*) FROM results")==5
    no_papers(c)
    print("PASS  in-flight append, second slot, same lease, 300 rows, lost receipt, live cross-workspace discovery, idle, stop")


def watch_modes(db, port, proxy, sender, c):
    assert "指定块数" in c.call("worker", "start", "--blocks", "1", "--follow", expected=1)
    proxy.log.clear()
    with exercise(c,"--current-only","--follow","--workers","1") as proc:
        wait_until(lambda: state(c).get("pid")==proc.pid and state(c)["phase"]=="listening")
        request(port,"2015",sender,"one",block("for another workspace"))
        request(port,"2026",sender,"fourth",block("here"))
        wait_until(lambda: state(c).get("completed")==1 and state(c)["phase"]=="listening")
        assert "access" not in proxy.log and not scalar(db,"SELECT count(*) FROM requests WHERE ws='2015'")
        (c.local/"STOP-mac").touch()
        finished(proc)
    assert scalar(db,"SELECT count(*) FROM results WHERE ws='2015'")==0
    assert "完成 1 块" in c.run("--blocks","1")
    end = int(time.time())+5
    with exercise(c,"--deadline",str(end),"--follow") as proc:
        wait_until(lambda: state(c).get("pid")==proc.pid and state(c)["phase"]=="listening")
        request(port,"2015",sender,"two",block("older-year"))
        request(port,"2010",sender,"one",block("another-new-year"))
        wait_until(lambda: state(c)["completed"]==2 and state(c)["phase"]=="listening")
        assert scalar(db,"SELECT count(*) FROM results WHERE ws='2015'")==2
        assert scalar(db,"SELECT count(*) FROM results WHERE ws='2010'")==1
        before = scalar(db,"SELECT count(*) FROM requests")
        finished(proc)
        assert state(c)["reason"]=="deadline" and time.time()>=end
        assert before==scalar(db,"SELECT count(*) FROM requests")
    print("PASS  current-only, fixed budget, timed follow of old and new workspaces until the deadline")


def stop_idle(db, proxy, c):
    for args, action in (((), "access"), (("--current-only",), "snapshot")):
        with exercise(c,"--follow",*args,extra="dbclient.RECOVERY_SECONDS=60") as proc:
            wait_until(lambda: state(c).get("pid")==proc.pid and state(c)["phase"]=="listening")
            before = scalar(db,"SELECT count(*) FROM requests")
            try:
                proxy.fail.add(action)
                wait_until(lambda: state(c).get("phase")=="waiting")
                (c.local/"STOP-mac").touch()
                proc.wait(timeout=4)
                finished(proc)
            finally:
                proxy.fail.clear()
            assert state(c)["reason"]=="stopped" and before==scalar(db,"SELECT count(*) FROM requests")
    print("PASS  manual stop cancels offline idle discovery without waiting for the network grace period")


def pending(db, port, proxy, sender, c):
    rec = request(port,"2026",sender,"offline",block("outbox"))
    proxy.fail.add("finish")
    try:
        with exercise(c,"--current-only","--workers","1") as proc:
            wait_until(lambda: state(c).get("pid")==proc.pid and state(c)["phase"]=="offline")
            stored = list((c.local/"outbox").glob("*.json"))
            assert len(stored)==1
            assert json.loads(stored[0].read_bytes())["data"]["input_sha256"] == rec["sha256"]
            proc.kill()
            proc.wait(timeout=5)
    finally:
        proxy.fail.clear()
    request(port,"2026",sender,"later",block("appended-while-offline"))
    proxy.log.clear()
    c.call("worker","recover")
    assert proxy.log.count("finish")==1 and "claim" not in proxy.log
    assert scalar(db,"SELECT state FROM tasks WHERE ws='2026' AND batch=%s",rec["batch"])=="done"
    assert "完成 1 块" in c.run("--current-only")
    no_papers(c)
    print("PASS  a later upload preserves the original staged input digest, receipt and outbox recovery")


def old_and_new(db, port, sender, token):
    request(port,"2014",sender,"first",block("initial"))
    old = get(port,token,"2014/snapshot")
    assert list(old["tasks"])==["001"] and "additions" not in old
    import base64
    version = identity(manifest("2014",base64.b64decode(old["manifest"])))
    entry = {"token":token, "device":"mac"}
    with patch.object(dbclient,"PORT",port), patch.object(dbclient,"profile",return_value=None):
        fresh = Database("2014",entry=entry)
        fresh.snapshot()
        def legacy_claim():
            return dbclient.query("/v1/2014/claim", dict(identity=version,request_id=uuid.uuid4().hex,
                                  count=3,replacement=None), token)
        first, = legacy_claim()
        request(port,"2014",sender,"second",block("concurrent"))
        assert not legacy_claim()
        assert get(port,token,"2014/snapshot")["manifest"]==old["manifest"]
        assert list(get(port,token,"2014/snapshot")["tasks"])==["001"]
        assert not fresh.reserve(1,lambda:False,None,None)  # ceiling tied to old snapshot
        assert "001" in fresh.heartbeat([first])["renewed"]
        assert fresh.finish({"ticket":first,"items":[dict(id="initial-0",fixed=[],dynamic=[])]})=="done"
        fresh.snapshot()
        assert fresh.version==version
        new, = fresh.reserve(1,lambda:False,None,None)
        assert new["batch"]=="002" and fresh.download(new)==block("concurrent")
        assert fresh.finish({"ticket":new,"items":[dict(id="concurrent-0",fixed=[],dynamic=[])]})=="done"
        # A changed extension on a later snapshot is never treated as an append.
        forged = fresh.snapshot()
        forged["additions"][0]["sha256"]="0"*64
        with patch.object(dbclient,"query",return_value=forged):
            try:
                fresh.snapshot()
            except ValueError as exc:
                assert "已有输入" in str(exc)
            else:
                raise AssertionError("mutable extension accepted")
    print("PASS  legacy manifest, pre-upload claim ceiling, heartbeat and finish, changed prefix rejected")


def legacy_layouts(db, port, sender, token):
    """Check the append offset against original row order, including strided imports."""
    entry = {"token":token, "device":"mac"}
    for ws, layout, order in (("2012","stripe-v1",((1,3),(2,4))),
                              ("2011","preserved-v1",((3,4),(1,2)))):
        data = [b"".join(dump(dict(id=i)) for i in ids) for ids in order]
        blocks = {f"{n:03d}":dict(first=ids[0],stride=ids[1]-ids[0],count=2,
                    bytes=len(raw),sha256=sha(raw)) for n,(ids,raw) in enumerate(zip(order,data),1)}
        raw = dump(dict(year=ws, layout=layout, size=500, count=4, batches=blocks))
        base = manifest(ws, raw)
        ledger = initial(base)
        db.execute("""INSERT INTO workspaces(name,manifest,identity,revision,ledger,enabled)
                      VALUES (%s,%s,%s,'legacy',%s,true)""", (ws,raw,identity(base),dump(ledger)))
        for b, body, ids in zip(blocks,data,order):
            db.execute("INSERT INTO batches VALUES(%s,%s,%s,%s,%s)", (ws,b,body,sha(body),Jsonb(ids)))
            db.execute("INSERT INTO tasks(ws,batch,t) VALUES(%s,%s,%s)",(ws,b,Jsonb(ledger["tasks"][b])))
        db.commit()
        with patch.object(dbclient,"PORT",port), patch.object(dbclient,"profile",return_value=None):
            client = Database(ws,entry=entry)
            before = client.snapshot()
            assert request(port,ws,sender,"part",block("part",2))["batch"]=="003"
            after = client.snapshot()
            assert after["manifest"] == before["manifest"] and client.m["count"]==6
            assert client.m["batches"]["003"]["first"]==5 and client.version==identity(base)
            assert all(client.m["batches"][b]==blocks[b] for b in blocks)
            assert [b[0] for b in db.execute("""SELECT body FROM batches WHERE ws=%s AND batch IN ('001','002')
                                               ORDER BY batch""",(ws,))] == data
    print("PASS  old strided and preserved imports keep their byte order and append after the final paper")


def concurrent(db, port, sender):
    other = source(db,"other",["2013"])
    with ThreadPoolExecutor(max_workers=8) as pool:
        first = list(pool.map(lambda _: request(port,"2013",sender,"same",block("1")),range(12)))
        assert len({json.dumps(r,sort_keys=True) for r in first})==1
        def send(n):
            return request(port,"2013",sender if n%2 else other,"part-"+str(n),block(str(n),2))
        receipts = list(pool.map(send,range(2,18)))
    assert sorted(int(r["batch"]) for r in receipts)==list(range(2,18))
    positions = db.execute("""SELECT first_row,nrows FROM ingest_blocks WHERE ws='2013'
                              ORDER BY batch::int""").fetchall()
    assert positions==[(1,1)]+[(2*i,2) for i in range(1,17)]
    assert scalar(db,"SELECT count(*) FROM tasks WHERE ws='2013' AND state='pending'")==17
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws='2013'")==17
    print("PASS  twelve identical concurrent uploads and two sources appending distinct blocks with no gaps")


def existing_devices(db, port, original, limited, synthetic):
    def sql(query):
        result = scalar(db,query)
        db.commit()
        return result

    def grants():
        return db.execute("SELECT fingerprint,ws,device,follow_new FROM credentials ORDER BY 1").fetchall()

    before = grants()
    assert devices.upload_policy(sql)=={"mac":True,"restricted":True}
    assert not scalar(db,"SELECT count(*) FROM ingest_uploaders WHERE sender IN ('mac','restricted')")
    a = request(port,"2026",original,"existing",block("existing"))
    b = request(port,"2029",original,"create",block("create"))
    assert not a["created_workspace"] and b["created_workspace"]
    assert request(port,"2029",original,"create",block("create")) == b
    assert request(port,"2029",original,"append",block("append"))["batch"]=="002"
    assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE sender='device:mac'")==3
    assert "2029" in get(port,original)["workspaces"]
    request(port,"private",original,"no",block("private"),403)
    request(port,"qa",original,"no",block("qa"),403)
    request(port,"2030",synthetic,"no",block("test"),403)
    request(port,"qa",synthetic,"no",block("test"),403)
    assert request(port,"private",limited,"ok",block("limited"))["batch"]=="002"
    for ws in ("2026","2029","2030"):
        request(port,ws,limited,"no",block("not allowed"),403)
    assert not scalar(db,"SELECT count(*) FROM workspaces WHERE name='2030'")
    assert not scalar(db,"SELECT share_with_devices FROM workspaces WHERE name='private'")
    assert grants()==before

    # Pausing does not change labeling rights. Even a retry of a previous upload
    # is checked against current access, and the pause survives re-running SQL.
    devices.set_upload(sql,"mac",False)
    devices.set_upload(sql,"mac",False)
    db.execute((ROOT/"server/ingest.sql").read_text())
    db.commit()
    assert devices.upload_policy(sql)=={"mac":False,"restricted":True}
    assert get(port,original,"2026/snapshot")["device"]=="mac"
    assert get(port,original,"2029/snapshot")["device"]=="mac"
    for ws in ("2026","2029","2030"):
        request(port,ws,original,"no",block("paused"),403)
    request(port,"2029",original,"create",block("create"),403)
    assert request(port,"private",limited,"ok",block("limited"))["batch"]=="002"
    devices.set_upload(sql,"mac",True)
    assert request(port,"2029",original,"create",block("create"))==b
    assert grants()==before
    devices.set_upload(sql,"restricted",False)
    assert devices.remove(sql,"restricted")==1
    assert not scalar(db,"SELECT count(*) FROM ingest_paused")
    request(port,"private",limited,"ok",block("limited"),403)
    assert devices.remove(sql,"mac")==1
    request(port,"2026",original,"existing",block("existing"),403)
    request(port,"2029",original,"create",block("create"),403)
    request(port,"2030",original,"after",block("after"),403)
    assert not scalar(db,"SELECT count(*) FROM workspaces WHERE name='2030'")
    assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE sender='device:mac'")==3
    print("PASS  previously issued direct and automatic access, restricted and synthetic isolation, pause and revoke")


def through_ssh(db, port, proxy):
    def sql(query):
        result = scalar(db,query)
        db.commit()
        return result
    with tempfile.TemporaryDirectory(prefix=".ai4s-upload-test-", dir=Path.home()) as td:
        root=Path(td)
        private=root/"upload_ed25519"
        sp.run(["/usr/bin/ssh-keygen","-q","-t","ed25519","-N","","-f",private],check=True)
        pub=devices.pubfile(private.with_suffix(".pub"))
        access=root/"collector.upload.json"
        folder=root/"access"
        folder.mkdir(mode=0o700)
        with patch.object(devices,"PREFIX",devices.PREFIX.replace(":18080",":"+str(port))), \
             patch.object(push,"PORT",port), sshd(root,free_port(),port,folder/"authorized_keys") as config:
            with devices.registry(folder) as (keys,write):
                devices.issue_upload(sql,config,keys,write,"collector",pub,["sample"],access)
            assert not access.stat().st_mode & 0o077
            assert "collector" not in devices.inventory(sql)
            assert devices.uploaders(sql)["collector"]==dict(workspaces=["sample"],all_years=False)
            token=json.loads(access.read_bytes())["upload_token"]
            get(port,token,expected=403)
            data=ROOT/"uploader/example.jsonl"
            opts=dict(access=access,key=private)
            proxy.drop.add("blocks")
            receipt=push.push("sample",data,**opts)
            assert receipt["batch"]=="001" and receipt["count"]==2 and receipt["created_workspace"]
            assert push.push("sample",data,**opts)==receipt
            assert scalar(db,"SELECT count(*) FROM tasks WHERE ws='sample'")==1
            for ws in ("2013","sample"):
                if ws=="sample":
                    assert devices.remove_upload(sql,"collector")==1
                try:
                    push.push(ws,data,**opts)
                except push.UploadError as exc:
                    assert "403" in str(exc)
                else:
                    raise AssertionError("scope/revocation not enforced")
            assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE sender='collector'")==1
            # A previously distributed device file works without a new upload
            # token. Neither a different SSH key nor a list of mixed devices works.
            device_key=root/"device_ed25519"
            profile=root/"owned.device.json"
            sp.run(["/usr/bin/ssh-keygen","-q","-t","ed25519","-N","","-f",device_key],check=True)
            with devices.registry(folder) as (keys,write):
                devices.issue(sql,config,keys,write,"owned",devices.pubfile(device_key.with_suffix(".pub")),
                              ["sample"],profile,follow_new=False)
            backup = profile.read_bytes(),device_key.read_bytes()
            fragment=root/"new.jsonl"
            fragment.write_bytes(block("new-file",300))
            confirmation=push.push("sample",fragment,access=profile,key=device_key)
            assert confirmation["batch"]=="002" and confirmation["count"]==300
            assert (profile.read_bytes(),device_key.read_bytes())==backup
            invalid = json.loads(profile.read_bytes())
            invalid["workspaces"]["other"]={"device":"unrelated","token":secrets.token_urlsafe(32)}
            mixed=root/"mixed.device.json"
            mixed.touch(mode=0o600)
            mixed.write_bytes(dump(invalid))
            for ws,opts,reason in [
                ("limited-new",dict(access=profile,key=device_key),"403"),
                ("sample",dict(access=profile,key=private),"不匹配"),
                ("sample",dict(access=mixed,key=device_key),"请核对"),
                ("sample",dict(access=profile,key=device_key,mac=True),"不能和"),
            ]:
                try:
                    push.push(ws,fragment,**opts)
                except push.UploadError as exc:
                    assert reason in str(exc) and token not in str(exc)
                else:
                    raise AssertionError("bad profile or workspace unexpectedly accepted")
            assert not scalar(db,"SELECT count(*) FROM workspaces WHERE name='limited-new'")
            assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE sender='device:owned'")==1
    print("PASS  existing .device.json and original key, 300 rows, incorrect keys and mixed devices rejected")
    print("PASS  actual local SSH tunnel with pinned host, write-only profile, lost reply, scope and revocation")


def main():
    uploader_contract()
    with ExitStack() as stack:
        sock, db = stack.enter_context(cluster(ingest=False))
        create(db,"2026",True)
        create(db,"private",True)
        create(db,"paused")
        create(db,"qa",True)
        db.execute("UPDATE workspaces SET synthetic=true WHERE name='qa'")
        db.execute("UPDATE workspaces SET share_with_devices=false")
        db.commit()
        original = grant(db,"2026","mac")
        limited = grant(db,"private","restricted")
        synthetic = grant(db,"qa","test-fixture")
        db.execute("UPDATE credentials SET follow_new=false WHERE device='restricted'")
        db.commit()
        before = db.execute("SELECT * FROM credentials ORDER BY fingerprint").fetchall()
        migration = (ROOT/"server/ingest.sql").read_text()
        db.execute(migration)
        db.execute(migration)
        db.execute("ALTER ROLE ai4s_ingest LOGIN")
        db.commit()
        assert before==db.execute("SELECT * FROM credentials ORDER BY fingerprint").fetchall()
        port, proxy = stack.enter_context(local_api(sock,uploads=True))
        sender = source(db,"lab",["qa","paused"],True)
        boundary(db, port, sender, original)
        c = mac(stack,port,"2026",original,"mac")
        live(db,port,proxy,sender,c)
        watch_modes(db,port,proxy,sender,c)
        stop_idle(db,proxy,c)
        pending(db,port,proxy,sender,c)
        old_and_new(db,port,sender,original)
        legacy_layouts(db,port,sender,original)
        concurrent(db,port,sender)
        existing_devices(db,port,original,limited,synthetic)
        through_ssh(db,port,proxy)


if __name__ == "__main__":
    main()
