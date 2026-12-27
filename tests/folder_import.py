"""Mac folder monitoring and manual tails. Private data, local servers and no real models."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import plistlib
import subprocess as sp
import sys
import tempfile
import uuid
from unittest.mock import patch

from database import ROOT, cluster, local_api, scalar
from automatic_access import create, grant
from common import dump, sha
from enrollment import sshd, free_port
from live_upload import mac, block, source, push, request
import devices
import relay
from inbox import VisibleInbox


def paper(index, **change):
    row = dict(id=index, title="模拟题目", abstract="模拟摘要", article_type="unknown",
               keywords=["科学"], ignored="not in a block")
    row.update(change)
    return row


def write(path, rows):
    path.write_bytes(dump(rows))


def tags(path):
    assert path.is_file() and not path.is_symlink()
    out=sp.run(["/usr/bin/xattr","-px","com.apple.metadata:_kMDItemUserTags",path],capture_output=True)
    if out.returncode:
        assert b"No such xattr" in out.stderr or b"No such attribute" in out.stderr,out.stderr
        return set()
    return {name.split("\n",1)[0] for name in plistlib.loads(bytes.fromhex(out.stdout.decode()))}


def action(c, ws, watch=None, *, manual=None, scope="demo", command=None):
    kind = command or ("flush" if manual else ("scan" if watch else "resume"))
    args = [kind, "--workspace", ws, "--scope", scope, "--session", uuid.uuid4().hex]
    if watch:
        args.extend(["--folder",str(watch)])
    if manual:
        args.extend(["--ticket", manual])
    item = json.loads(c.call("demo_import", *args))
    return item


def state(c, ws):
    return json.loads(c.call("demo_import","status"))["queues"].get(ws)


def offline():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        path = folder/"papers.json"
        rows = [paper(i, article_type=k) for i,k in enumerate(
            ["unknown", None, "News & Views", "NEWS", " Ａｄｖｅｒｔｉｓｅｍｅｎｔ  ", "news  focus",
             "Meeting report", "Nature Podcast", "Other", "Editorial", "会议通知"])]
        rows += [paper(12, abstract=" \r\t"), paper(13, abstract=None), paper("0"), paper(0)]
        rows += [paper(100+i, abstract="中"*30000) for i in range(10)]
        write(path, rows)
        out = sp.run(["/usr/bin/python3","-B",ROOT/"uploader/push.py","新领域",path,"--check"],
                     capture_output=True,check=True,env={"HOME":tmp,"PATH":"/usr/bin:/bin"})
        info=json.loads(out.stdout)
        assert (info["total"], info["excluded"], info["no_abstract"], info["added"],
                info["duplicate"]) == (25,5,2,17,1),info
        assert list(folder.iterdir())==[path]
        assert relay.scan([ROOT/"uploader/example.json"])["added"]==2
        for bad in (b"[] xxx", b"[null]", b"[{},]", b"[{},", b'[{"id":1,"id":2}]',
                    b'[{"id":Infinity}]', b"\xff", b"{}", b'[{"id":1}{"id":2}]',
                    dump([paper(True)]), dump([paper(1,keywords="a")]), dump([paper(" ")])):
            path.write_bytes(bad)
            try:
                relay.scan([path])
            except push.UploadError:
                continue
            raise AssertionError("invalid array accepted")
        root = folder/"state"/"isolated"
        def never(*args):
            raise AssertionError("unexpected upload")
        write(path,[paper(1)])
        old=relay.preview([path])["source"]
        write(path,[paper(2)])
        try:
            relay.process(root,"2019",[path],never,expected=old)
        except push.UploadError:
            assert not relay.list_pending(root)
        else:
            raise AssertionError("changed preview used")
        with relay.exclusive(relay.database(root,"2019")):
            try:
                relay.process(root,"2019",[path],never)
            except push.UploadError as exc:
                assert "正在导入" in str(exc)
            else:
                raise AssertionError("overlapping import")
        write(path,[paper(i,abstract="a"*15000) for i in range(300)])
        stats=relay.process(root,"size",[path],never)
        assert stats["pending"]==300 and 0 < stats["manual"] < 300
        def corrupt(path,uid,body):
            return 409,dump(dict(detail=dict(code="known_ids",positions=[1,2000],
                     sha256=sha(body),workspace="size",upload_id=uid)))
        try:
            relay.process(root,"size",[],corrupt,flush=True,ticket=stats["ticket"])
        except push.UploadError:
            assert relay.list_pending(root)["size"]["pending"]==300
        else:
            raise AssertionError("invalid duplicate response accepted")
        for host,remote in [("-F","/a.json"), ("name","/1\nput x.json"), ("ok",'/a" x.json'),
                            ("ok","/a*.json"), ("ok:4","/x.json")]:
            try:
                with relay.download(host,remote):
                    raise AssertionError("invalid path accepted")
            except push.UploadError as exc:
                assert "绝对路径" in str(exc)
    print("PASS  Python 3.9 offline check, streamed UTF-8, conservative filter, ID types, lock and size limits")


def folder_flow(stack, db, port, proxy, token):
    c=mac(stack,port,"2026",token,"relay-a")
    folder=c.root/"inbox"
    folder.mkdir()
    path=folder/"papers.json"
    old=(c.local/"database.json").read_bytes()
    ws="2028"
    assert not state(c,ws)
    write(path,[paper(i) for i in range(299)]+[paper(300,abstract=None),
          paper("no",article_type="Advertisement"),paper(0)])
    (folder/"part.tmp").write_text("incomplete")
    (folder/"linked.json").symlink_to(path)
    write(folder/".hidden.json",[paper(500)])
    before=len(proxy.log)
    first=action(c,ws,folder)["stats"]
    assert first["manual"]==first["pending"]==299 and first["duplicate"]==1
    assert first["no_abstract"]==first["excluded"]==1 and first["files"]==1
    again=action(c,ws,folder)
    assert again["stats"]["files"]==0 and all(op=="known" for op in proxy.log[before:]), (first,again,proxy.log[before:])
    tail,=folder.glob("待上传-*.json")
    assert not tags(path) and len(json.loads(tail.read_bytes()))==299
    before=len(proxy.log)
    assert not scalar(db,"SELECT count(*) FROM workspaces WHERE name=%s",ws)
    # A truncated file never enters the queue, even if 300 valid objects precede the bad one.
    path.write_bytes(dump([paper(i) for i in range(305)])[:-2]+b",")
    bad=action(c,ws,folder)["stats"]
    assert bad["invalid"]==1 and bad["pending"]==299 and "append" not in proxy.log[before:]
    write(path,[paper(i) for i in range(500)])
    second=action(c,ws,folder)["stats"]
    assert tags(path)=={"部分待传"} and not tail.exists()
    tail,=folder.glob("待上传-*.json")
    assert [row["id"] for row in json.loads(tail.read_bytes())]==list(range(300,500))
    assert second["sent"]==300 and second["pending"]==200 and second["created"]
    assert second["added"]==201 and second["duplicate"]==299 and second["last"]=="001"
    rows=[json.loads(row) for row in scalar(db,"SELECT body FROM batches WHERE ws=%s",ws).splitlines()]
    assert [row["id"] for row in rows]==list(range(300))
    assert all(list(row)==list(relay.FIELDS) and row["article_type"]=="unknown" for row in rows)
    write(path,[paper(i) for i in range(800)])
    third=action(c,ws,folder)["stats"]
    assert third["blocks"]==1 and third["pending"]==200 and third["last"]=="002"
    assert "error" in action(c,ws,manual=second["ticket"])
    assert state(c,ws)["pending"]==200
    # A different JSONL file contributes to the same queue. No age-based tail flush.
    (folder/"more.jsonl").write_bytes(b"".join(dump(paper(i)) for i in range(800,1500)))
    fourth=action(c,ws,folder)["stats"]
    assert not list(folder.glob("待上传-*.json")) and tags(folder/"more.jsonl")==tags(path)=={"已上传"}
    assert fourth["blocks"]==3 and fourth["sent"]==900 and fourth["pending"]==0
    assert not state(c,ws)
    write(path,[paper(i) for i in range(1517)])
    r=action(c,ws,folder)["stats"]
    assert r["duplicate"]==1500 and r["pending"]==17 and r["manual"]==17
    assert tags(path)=={"部分待传"}
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws=%s",ws)==5
    assert action(c,ws,manual=r["ticket"])["stats"]["sent"]==17
    assert tags(path)=={"已上传"} and len(json.loads(path.read_bytes()))==1517
    assert not list(folder.glob("待上传-*.json"))
    assert not state(c,ws) and action(c,ws,folder)["stats"]["sent"]==0
    assert db.execute("SELECT nrows FROM ingest_blocks WHERE ws=%s ORDER BY first_row",(ws,)).fetchall()==[(300,)]*5+[(17,)]
    assert scalar(db,"SELECT jsonb_agg(elem ORDER BY i.first_row,a.ord) FROM batches b JOIN ingest_blocks i USING(ws,batch) CROSS JOIN LATERAL jsonb_array_elements(b.ids) WITH ORDINALITY a(elem,ord) WHERE b.ws=%s",ws)==list(range(1517))
    assert old==(c.local/"database.json").read_bytes()
    file=relay.database(c.local/"imports/demo",ws)
    assert not file.stat().st_mode&0o077 and token.encode() not in file.read_bytes()
    assert not list(c.local.glob("import-*"))
    print("PASS  299 local only, broken array rollback, 500 → 800 → 1,500, identical rescans and manual 17")
    return c


def nested_folder(c, db, proxy):
    ws = "2034"
    watch = c.root/"论文收件箱"
    a, b = watch/"A", watch/"B"/"Issue 1"
    for folder in (a, b, watch/".hidden", watch/".ai4s-processed-old",
                   watch/"unfinished.download", watch/"transfer.part", watch/"Demo.app"):
        folder.mkdir(parents=True)
    outside = c.root/"outside"
    outside.mkdir()
    (b/"cycle").symlink_to(watch, target_is_directory=True)
    (a/"external").symlink_to(outside, target_is_directory=True)
    (a/"link.json").symlink_to(outside/"papers.json")
    ignored = [folder/"papers.json" for folder in (outside,watch/".hidden",
               watch/".ai4s-processed-old",watch/"unfinished.download",watch/"transfer.part",watch/"Demo.app")]
    ignored += [b/name for name in (".private.json","database.json","test.upload.json",
                                    "test.device.json","unfinished.json.part")]
    for path in ignored:
        write(path,[paper("skip")])
    bad = b/"partial.json"
    bad.write_text('[{"id":1000,')
    files = {watch/"papers.json": [paper(0,title="root")],
             a/"papers.json": [paper(i) for i in range(200)],
             b/"papers.json": [paper(i) for i in range(199,327)]}
    for path,rows in files.items():
        write(path,rows)
    def snapshot(p):
        return p.read_bytes(),p.stat().st_ino,p.stat().st_mtime_ns
    original = {p:snapshot(p) for p in files}
    item = action(c,ws,watch)
    info = item["stats"]
    assert (info["files"],info["invalid"],info["duplicate"],info["sent"],info["pending"])==(4,1,2,300,27),item
    assert "B/Issue 1/partial.json" in info["issue"]
    assert item["visible"]["warning"]==""
    assert "archive" not in item["visible"]
    assert all(snapshot(p)==original[p] for p in files)
    assert tags(watch/"papers.json")==tags(a/"papers.json")=={"已上传"}
    assert tags(b/"papers.json")=={"部分待传"} and not tags(bad)
    assert all(p.exists() for p in ignored) and bad.is_file() and a.is_dir() and b.is_dir()
    assert scalar(db,"SELECT ids FROM batches WHERE ws=%s AND batch='001'",ws)==list(range(300))
    assert json.loads(scalar(db,"SELECT body FROM batches WHERE ws=%s AND batch='001'",ws).splitlines()[0])["title"]=="root"
    tail,=watch.rglob("待上传-*.json")
    assert tail.parent==watch and [row["id"] for row in json.loads(tail.read_bytes())]==list(range(300,327))
    bad.unlink()
    again=action(c,ws,watch)
    assert again["stats"]["files"]==0 and again["stats"]["pending"]==27
    later=watch/"C"/"vol. 2"/"新建目录"
    later.mkdir(parents=True)
    more=later/"papers.JSONL"
    more.write_bytes(b"".join(dump(paper(i)) for i in range(327,600)))
    assert action(c,ws,watch)["stats"]["sent"]==300
    assert tags(more)==tags(b/"papers.json")=={"已上传"} and not tail.exists() and later.is_dir()
    assert all(snapshot(p)==original[p] for p in files)
    assert not list(watch.glob(".ai4s-processed-????????????????????????????????"))
    assert scalar(db,"SELECT ids FROM batches WHERE ws=%s AND batch='002'",ws)==list(range(300,600))
    assert not state(c,ws)
    # A tree containing only a deep source must still pass authorization
    # before processing it. Foreign managed files also protect the entire tree.
    write(more.with_suffix(".json"),[paper(600)])
    proxy.fail.add("known")
    try:
        assert "503" in action(c,ws,watch)["error"]
        assert more.with_suffix(".json").is_file()
    finally:
        proxy.fail.discard("known")
    foreign=a/"待上传-2035-1篇-abcdef012345.json"
    write(foreign,[paper("foreign")])
    assert "其他工作区" in action(c,ws,watch)["error"] and foreign.is_file() and more.with_suffix(".json").is_file()
    assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE ws=%s",ws)==2
    print("PASS  recursive inbox, root-first deduplication, same names, one workspace and top-level tail, new nested JSONL, exclusions and authorization")


def changing_tree():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        watch, queue = root/"tree",root/"local"/"test"
        blocked, moving = watch/"blocked", watch/"scheduled"
        blocked.mkdir(parents=True)
        moving.mkdir()
        write(blocked/"papers.json",[paper(1)])
        write(moving/"papers.json",[paper(2)])
        write(watch/"papers.json",[paper(3)])
        def never(*args):
            raise AssertionError("short block sent")
        mirror = VisibleInbox()
        blocked.chmod(0)
        try:
            files = mirror.discover(watch)
            assert files == [watch/"papers.json",moving/"papers.json"] and "blocked" in mirror.warning
        finally:
            blocked.chmod(0o700)
        moved = root/"outside"
        moving.rename(moved)
        moving.symlink_to(moved, target_is_directory=True)
        write(watch/"late.json",[paper(4)])
        # A replacement symlink still resolves to the very same inode. Only
        # the stable source from the original snapshot belongs to this pass.
        r = relay.process(queue,"test",[],never,watch=watch,mirror=mirror)
        assert r["added"]==r["pending"]==1 and (moved/"papers.json").exists()
        assert (watch/"late.json").exists() and (blocked/"papers.json").exists()
        r = relay.process(queue,"test",[],never,watch=watch,mirror=VisibleInbox())
        assert r["pending"]==3 and (moved/"papers.json").exists()
        tail, = watch.glob("待上传-*.json")
        assert [p["id"] for p in json.loads(tail.read_bytes())]==[3,4,1]
        assert relay.source_files(watch, stop=lambda:True)==[]
    print("PASS  unreadable subtree skipped, folder swapped for a symlink preserved, later arrivals processed next pass")


def finder_receipts(c, db, proxy):
    ws="2036"
    queue=c.local/"imports/demo"
    watch=c.root/"finder"
    watch.mkdir()
    a,b=watch/"a.json",watch/"b.json"
    write(a,[paper(i) for i in range(250)])
    write(b,[paper(i) for i in range(200,300)])
    originals={p:p.read_bytes() for p in (a,b)}
    token=json.loads((c.local/"database.json").read_bytes())["workspaces"]["2026"]["token"]
    def send(url,uid,body):
        return push.exchange(HTTPConnection("127.0.0.1",c.port,timeout=10),token,url,uid,body)
    proxy.drop.add("append")
    try:
        relay.process(queue,ws,[],send,watch=watch,mirror=VisibleInbox(),attempts=1)
    except push.UploadError:
        pass
    else:
        raise AssertionError("receipt should be missing")
    saved=state(c,ws)
    assert saved["pending"]==300 and saved["unconfirmed"] and Path(saved["folder"])==watch.resolve()
    assert not tags(a) and not tags(b) and set(watch.iterdir())=={a,b}
    # Losing the receipt leaves both originals unmarked, despite a server commit.
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws=%s",ws)==1
    with patch("inbox.finder_status",side_effect=OSError("metadata unavailable")):
        mirror=VisibleInbox()
        stats=relay.process(queue,ws,[],send,watch=watch,mirror=mirror)
        assert "Finder" in mirror.warning and stats["sent"]==300 and not stats["pending"]
    assert all(p.read_bytes()==v for p,v in originals.items()) and not tags(a)
    before=proxy.log.count("append")
    assert action(c,ws,watch)["stats"]["files"]==0
    assert tags(a)==tags(b)=={"已上传"} and proxy.log.count("append")==before
    # In-place writes can retain Finder metadata. Clear stale green on an
    # incomplete rewrite, then propagate the same pending ID to both sources.
    b.write_text('[{"id":999,')
    assert action(c,ws,watch)["stats"]["invalid"]==1 and not tags(b)
    write(b,[paper(299),paper(300)])
    d=watch/"duplicate.json"
    write(d,[paper(300),paper(300)])
    pending=action(c,ws,watch)["stats"]
    assert tags(a)=={"已上传"} and tags(b)=={"部分待传"} and not tags(d)
    assert pending["manual"]==1 and len(list(watch.glob("待上传-*.json")))==1
    proxy.drop.add("append")
    try:
        relay.process(queue,ws,[],send,flush=True,ticket=pending["ticket"],mirror=VisibleInbox(),attempts=1)
    except push.UploadError:
        pass
    else:
        raise AssertionError("manual receipt should be missing")
    assert not tags(d) and tags(b)=={"部分待传"} and len(list(watch.glob("待确认-*.json")))==1
    assert action(c,ws,watch)["stats"]["unconfirmed"]
    assert action(c,ws,manual=pending["ticket"])["stats"]["sent"]==1
    assert tags(a)==tags(b)==tags(d)=={"已上传"} and set(watch.iterdir())=={a,b,d}
    assert db.execute("SELECT nrows FROM ingest_blocks WHERE ws=%s ORDER BY first_row",(ws,)).fetchall()==[(300,),(1,)]
    print("PASS  Finder tags follow receipts across duplicate files, failed metadata writes, restart, truncated replacements and a lost manual reply")


def post(port, token, ws, body, uid, manual=False):
    http=HTTPConnection("127.0.0.1",port,timeout=15)
    try:
        http.request("POST",f"/v1/ingest/{ws}/append"+("?manual=1" if manual else ""),body,
                     {"Authorization":"Bearer "+token,"Idempotency-Key":uid,"Content-Type":"application/x-ndjson"})
        res=http.getresponse()
        return res.status,json.loads(res.read())
    finally:
        http.close()


def overlap(stack, db, port, proxy, c):
    token=grant(db,"2026","relay-b")
    other=mac(stack,port,"2026",token,"relay-b")
    watch=other.root/"incoming"; watch.mkdir()
    path=watch/"papers.json"
    write(path,[paper(i) for i in range(300)])
    r=action(other,"2026",watch)["stats"]
    assert r["known"]==1 and r["sent"]==0 and r["pending"]==299,r
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws='2026'")==1
    write(path,[paper(i) for i in range(301)])
    r=action(other,"2026",watch)["stats"]
    assert r["sent"]==300 and not r["pending"]
    assert scalar(db,"SELECT ids FROM batches WHERE ws='2026' AND batch='002'")==[0]+list(range(2,301))
    write(path,[paper(i,title="changed") for i in range(1450,1820)])
    r=action(other,"2028",watch)["stats"]
    assert r["known"]==67 and r["sent"]==300 and r["pending"]==3,r
    assert scalar(db,"SELECT ids FROM batches WHERE ws='2028' AND batch='007'")==list(range(1517,1817))
    assert post(port,token,"2028",block("short"),"manual-required")[0]==422
    assert post(port,token,"2028",block("same")*300,"same")[0]==422
    assert post(port,source(db,"standalone",["2028"]),"2028",block("x",300),"limited")[0]==403
    assert not scalar(db,"SELECT has_column_privilege('ai4s_ingest','batches','ids','SELECT')")
    # New endpoint never sends an incomplete block in a concurrent two-Mac race.
    left=c.root/"parallel"; left.mkdir()
    write(left/"papers.json",[paper(i) for i in range(300)])
    assert "其他工作区" in action(other,"2030",watch)["error"]
    watch=other.root/"parallel"; watch.mkdir()
    path=watch/"papers.json"
    write(path,[paper(i) for i in range(100,400)])
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda pair:action(pair[0],"2030",pair[1])["stats"],[(c,left),(other,watch)]))
    assert sorted(r["sent"] for r in results)==[0,300] and sum(r["pending"] for r in results)==100
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws='2030'")==1
    print("PASS  historical IDs, changed records, two Macs, no automatic short blocks, concurrent writers, permissions")


def lost_ack(c, db, proxy):
    ws="2031"
    path=c.root/"recover.json"
    folder=c.local/"imports/demo"
    def send(url,uid,body):
        token=json.loads((c.local/"database.json").read_bytes())["workspaces"]["2026"]["token"]
        conn=HTTPConnection("127.0.0.1",c.port,timeout=10)
        return push.exchange(conn,token,url,uid,body)
    write(path,[paper(i) for i in range(313)])
    proxy.drop.add("append")
    try:
        relay.process(folder,ws,[path],send,attempts=1)
    except push.UploadError:
        assert state(c,ws)["unconfirmed"] and state(c,ws)["pending"]==313
    else:
        raise AssertionError("lost ACK should retain the block")
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws=%s",ws)==1
    write(path,[paper(i) for i in range(324)])
    info=relay.process(folder,ws,[path],send)
    assert info["pending"]==24 and info["sent"]==300 and info["known"]==0
    proxy.drop.add("append")
    try:
        relay.process(folder,ws,[],send,flush=True,ticket=info["ticket"],attempts=1)
    except push.UploadError:
        assert state(c,ws)["unconfirmed"]
    else:
        raise AssertionError("lost manual ACK")
    write(path,[paper(i) for i in range(650)])
    before=len(proxy.log)
    info=relay.process(folder,ws,[path],send)
    assert len(proxy.log)==before and info["unconfirmed"] and info["manual"]==24
    info=action(c,ws,manual=info["ticket"])["stats"]
    assert info["sent"]==24 and info["pending"]==326
    info=action(c,ws)["stats"]
    assert info["sent"]==300 and info["pending"]==26
    assert db.execute("SELECT nrows FROM ingest_blocks WHERE ws=%s ORDER BY first_row",(ws,)).fetchall()==[(300,),(24,),(300,)]
    print("PASS  lost receipt recovery, new arrivals preserve the frozen bytes, manual tails require manual retry")


def interrupted_folder(c,db,proxy):
    """Abort after the first receipt, then lose the next one and reconnect."""
    ws="2033"
    folder=c.local/"imports/demo"
    watch=c.root/"stop-and-resume"
    watch.mkdir()
    (watch/"part-1").mkdir()
    source_file=watch/"part-1"/"papers.json"
    write(source_file,[paper(i) for i in range(935)])
    token=json.loads((c.local/"database.json").read_bytes())["workspaces"]["2026"]["token"]
    replies=[]
    def send(url,uid,body):
        response=push.exchange(HTTPConnection("127.0.0.1",c.port,timeout=10),token,url,uid,body)
        replies.append(response[0])
        return response
    result=relay.process(folder,ws,[],send,watch=watch,mirror=VisibleInbox(),stop=lambda:bool(replies))
    assert replies==[200] and result["stopped"] and result["pending"]==635
    parts={len(data):data for data in (json.loads(f.read_bytes()) for f in watch.glob("待上传-*.json"))}
    assert sorted(parts)==[35] and [p["id"] for p in parts[35]]==list(range(900,935))
    assert state(c,ws)["pending"]==635
    assert tags(source_file)=={"部分待传"} and len(json.loads(source_file.read_bytes()))==935
    proxy.drop.add("append")
    try:
        relay.process(folder,ws,[],send,watch=watch,mirror=VisibleInbox(),attempts=1)
    except push.UploadError:
        pass
    else:
        raise AssertionError("missing receipt")
    assert replies==[200,503]
    assert tags(source_file)=={"部分待传"}
    assert not list(watch.glob("待确认-*.json")) and state(c,ws)["unconfirmed"]
    assert sum(len(json.loads(f.read_bytes())) for f in watch.glob("待上传-*.json"))==35
    assert action(c,ws,watch)["stats"]["pending"]==35
    tail,=watch.glob("待上传-*.json")
    assert len(json.loads(tail.read_bytes()))==35
    assert scalar(db,"SELECT count(*) FROM batches WHERE ws=%s",ws)==3
    tail.rename(c.root/"moved.json")
    count=proxy.log.count("append")
    restored=action(c,ws,watch)
    assert "已暂停" in restored["error"] and proxy.log.count("append")==count
    tail,=watch.glob("待上传-*.json")
    assert json.loads(tail.read_bytes())==json.loads((c.root/"moved.json").read_bytes())
    # A file that grows during an upload must not be marked complete.
    write(source_file,[paper(i) for i in range(935,1200)])
    def changing(url,uid,body):
        write(source_file,[paper(i) for i in range(935,1201)])
        return send(url,uid,body)
    tracked=VisibleInbox()
    relay.process(folder,ws,[],changing,watch=watch,mirror=tracked)
    assert source_file.exists() and "保留" in tracked.warning
    assert action(c,ws,watch)["stats"]["pending"]==1
    assert tags(source_file)=={"部分待传"} and len(json.loads(source_file.read_bytes()))==266
    proxy.fail.add("known")
    write(source_file,[paper("not sent")])
    before=source_file.read_bytes()
    try:
        assert "503" in action(c,ws,watch)["error"] and source_file.read_bytes()==before
    finally:
        proxy.fail.discard("known")
    print("PASS  stopped with 600 privately queued and only a 35-paper tail, uncertain delivery, restart, moved tail and source replacement")


def sftp():
    with tempfile.TemporaryDirectory(prefix=".ai4s-get-", dir=Path.home()) as tmp:
        root=Path(tmp)
        key=root/"read_ed25519"
        sp.run(["/usr/bin/ssh-keygen","-q","-t","ed25519","-N","","-f",key],check=True)
        orig=root/"data set.json"
        write(orig,[paper(1)])
        with sshd(root,free_port(),free_port(),key.with_suffix(".pub"),read_files=True) as server:
            hosts=root/"hosts"
            hosts.write_text(f"source-test {server['host_key']}\n")
            config=root/"config"
            config.write_text(f"""Host sample-source
    HostName 127.0.0.1
    User {server['user']}
    Port {server['port']}
    HostKeyAlias source-test
    UserKnownHostsFile {hosts}
    IdentityAgent none
    IdentitiesOnly yes
    IdentityFile {key}
""")
            with relay.download("sample-source",orig,config=config) as path:
                assert path.read_bytes()==orig.read_bytes() and path!=orig
            assert orig.exists() and not path.exists()
    print("PASS  read-only SFTP with independent credentials, spaces in paths, private temporary download")


def main():
    offline()
    changing_tree()
    with ExitStack() as stack:
        sock, db=stack.enter_context(cluster())
        create(db,"2026",True)
        port,proxy=stack.enter_context(local_api(sock,uploads=True))
        token=grant(db,"2026","relay-a")
        c=folder_flow(stack,db,port,proxy,token)
        c.port=port
        nested_folder(c,db,proxy)
        overlap(stack,db,port,proxy,c)
        lost_ack(c,db,proxy)
        interrupted_folder(c,db,proxy)
        finder_receipts(c,db,proxy)
    sftp()


if __name__=="__main__":
    main()
