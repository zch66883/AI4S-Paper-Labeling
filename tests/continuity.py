"""Black-box recovery checks against isolated Postgres and a loopback API, without real CLI usage."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch

from database import Client, check, cluster, local_api, scalar
from recovery import state, wait_until
from queue_rules import workspaces
import resilience


@contextmanager
def exercise(c, *args, extra=""):
    # Only test copies have shortened timers. No production environment overrides.
    code = """import sys
sys.path.insert(0,"scripts")
import dbclient, run, resilience
dbclient.RECOVERY_SECONDS=.55
dbclient.RETRY_SECONDS=.04
dbclient.RETRY_MAX=.14
run.HEARTBEAT=.18
resilience.COOLDOWN=.45
resilience.RETRY_DELAY=.12
resilience.REVISIT=.15
""" + extra + "\nsys.exit(run.main())\n"
    cmd = [sys.executable,"-B","-u","-c",code,"--execute","--workspace",c.ws,*args]
    with sp.Popen(cmd,cwd=c.root,env=c.env,stdout=sp.PIPE,stderr=sp.STDOUT) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def finished(proc, code=0):
    output=proc.communicate(timeout=20)[0].decode()
    assert proc.returncode==code,(proc.returncode,output)
    return output


def no_papers(c):
    c.clean()
    for folder in ("inflight","outbox"):
        assert not list((c.local/folder).glob("**/*")),folder
    assert not list(c.local.rglob("answer-*.jsonl"))
    assert not list(c.local.rglob("events-*.jsonl"))
    assert not list(c.local.rglob("ticket.json"))


def policy():
    assert resilience.COOLDOWN==resilience.WINDOW==300 and resilience.MAX_PROBES==3
    assert resilience.kind_of_cli_error("request id 18b429c8")=="agent_exit"
    assert resilience.kind_of_cli_error("http status 429")=="rate_limit"
    assert resilience.kind_of_cli_error("http status 500")=="model_unavailable"
    assert resilience.kind_of_cli_error("disk quota exceeded")=="storage"
    b=resilience.Breaker()
    with patch.object(resilience.time,"monotonic",return_value=1000) as clock:
        for _ in range(5):
            b.observe(("a",1),1,"invalid_labels")
        b.observe(("a",2),2,"invalid_labels")
        assert b.until is None
        b.observe(("a",3),1,"")
        b.observe(("a",4),1,"timeout")
        clock.return_value+=301
        b.observe(("a",5),2,"timeout")
        assert b.until is None
        b.observe(("b",4),1,"invalid_labels")
        assert b.until==1601
        b.observe(("a",1),1,"")
        assert b.until==1601
        clock.return_value=1601
        b.begin_probe()
        b.observe(("a",6),1,"",True)
        assert not b.round and not b.stopped and not b.recent
        b.observe(("a",7),1,"missing_output")
        b.observe(("a",8),2,"missing_output")
        assert b.until==1901
    print("PASS  3 个不同块、5 分钟内跨 Agent 同类故障、并发收尾、单次成功恢复")


def durable(db,port,proxy):
    for case in ("before","after","taken","expired"):
        with check.fixture(db,2,width=15) as (name,_,keys), tempfile.TemporaryDirectory() as td:
            initial=Path(td)/"one"
            initial.mkdir()
            c=Client(initial,port,name)
            c.authorize(keys[0])
            if case=="after":
                proxy.always_drop={"finish"}
            else:
                proxy.fail={"finish"}
            try:
                with exercise(c,"--workers","1","--blocks","1") as proc:
                    wait_until(lambda:state(c).get("phase")=="offline")
                    paths=list((c.local/"outbox").glob("*.json"))
                    assert len(paths)==1 and not (paths[0].stat().st_mode & 0o077)
                    raw=paths[0].read_bytes()
                    assert b"sample_title" not in raw and b"abstract" not in raw and keys[0].encode() not in raw
                    assert not list((c.local/"inflight").rglob("answer-*"))
                    # A second process cannot submit while the original scheduler holds the lock.
                    c.call("worker","recover")
                    assert paths[0].read_bytes()==raw
                    proc.kill()
                    proc.wait(timeout=5)
            finally:
                proxy.always_drop.clear()
                proxy.fail.clear()
            if case in ("taken","expired"):
                db.execute("UPDATE tasks SET t=jsonb_set(t,'{until}','1') WHERE ws=%s AND batch='001'",(name,))
                db.commit()
            if case=="taken":
                other=Path(td)/"two"
                other.mkdir()
                b=Client(other,port,name)
                b.authorize(keys[1],"test-1")
                b.mode("revised")
                b.run("--workers","1","--blocks","2")
                no_papers(b)
                saved=scalar(db,"SELECT dig FROM results WHERE ws=%s AND batch='001'",name)
            if case=="before":
                c.authorize(keys[1],"test-1")
                assert "未发送" in c.call("worker","recover",expected=1)
                assert paths[0].read_bytes()==raw
                c.authorize(keys[0])
                bad=json.loads(raw)
                bad["data"]["report"]["items"][0]["id"]=999999
                paths[0].write_bytes(check.dump(bad))
                assert "校验失败" in c.call("worker","recover",expected=1)
                assert not scalar(db,"SELECT count(*) FROM results WHERE ws=%s",name)
                paths[0].write_bytes(raw)
            # Recovery is independent of model login and must not claim another block.
            (c.bin/"codex").unlink()
            proxy.log.clear()
            c.call("worker","recover")
            c.call("worker","recover")
            assert "claim" not in proxy.log and "batch" not in proxy.log
            assert proxy.log.count("finish")==int(case=="before"),proxy.log
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",name)==(
                2 if case=="taken" else 0 if case=="expired" else 1)
            archived = list((c.local/"unsubmitted").glob("*.json"))
            if case in ("taken", "expired"):
                assert len(archived) == 1 and archived[0].read_bytes() == raw
                assert not archived[0].stat().st_mode & 0o077
            else:
                assert not archived
            if case=="taken":
                assert scalar(db,"SELECT dig FROM results WHERE ws=%s AND batch='001'",name)==saved
            no_papers(c)
    print("PASS  提交前崩溃、已入库回执丢失、他机接手、过期不补交、文件损坏拒交、只恢复不领取")


def archive_six(db,port,proxy):
    with check.fixture(db,6,width=300) as (name,_,keys), tempfile.TemporaryDirectory() as td:
        c=Client(td,port,name)
        c.authorize(keys[0])
        outbox=c.local/"outbox"
        archive=c.local/"unsubmitted"
        proxy.fail.add("finish")
        try:
            with exercise(c,"--workers","6","--blocks","6",extra="dbclient.RECOVERY_SECONDS=10") as proc:
                wait_until(lambda:len(list(outbox.glob("*.json")))==6)
                proc.kill()
                proc.wait(timeout=5)
        finally:
            proxy.fail.clear()
        staged={p.name:p.read_bytes() for p in outbox.glob("*.json")}
        db.execute("UPDATE tasks SET t=jsonb_set(t,'{until}','1') WHERE ws=%s",(name,))
        db.commit()
        (c.bin/"codex").unlink()
        proxy.log.clear()
        # A foreign path may not cause data loss. Then model a crash after link().
        archive.symlink_to(c.bin)
        assert "未提交结果目录异常" in c.call("worker","recover",expected=1)
        archive.unlink()
        assert len(list(outbox.glob("*.json"))) == 6
        archive.mkdir(mode=0o700)
        first=sorted(staged)[0]
        (archive/first).write_text("do not overwrite")
        assert "已存在" in c.call("worker","recover",expected=1)
        assert (outbox/first).read_bytes()==staged[first]
        assert (archive/first).read_text()=="do not overwrite"
        (archive/first).unlink()
        os.link(outbox/first,archive/first)
        c.call("worker","recover")
        c.call("worker","recover")
        assert not list(outbox.glob("*.json"))
        assert {p.name:p.read_bytes() for p in archive.glob("*.json")}==staged
        assert set(proxy.log)=={"snapshot"} and not scalar(db,"SELECT count(*) FROM results WHERE ws=%s",name)
        proxy.log.clear()
        rows=c.call("worker","archived").splitlines()
        assert len(rows)==6 and sum(int(row.split()[2]) for row in rows)==1800
        dest=c.root/"review.jsonl"
        args=["archived","--claim",Path(first).stem,"--output",str(dest)]
        c.call("worker",*args)
        assert not dest.stat().st_mode & 0o077
        assert [json.loads(x) for x in dest.read_bytes().splitlines()]==json.loads(staged[first])["data"]["report"]["items"]
        c.call("worker",*args,expected=1)
        assert not proxy.log and (archive/first).read_bytes()==staged[first]
        print("PASS  6 个过期块 1800 篇逐字节归档，冲突、崩溃不丢失，离线导出不重领、不上传、不覆盖")


def stop_rules(db,port):
    with workspaces(db,port,1,9) as (c,names):
        c.mode("bad11")
        with exercise(c,"--workers","1","--blocks","9") as proc:
            out=finished(proc,1)
        assert state(c)["reason"]=="circuit_open" and state(c)["issued"]==6,out
        assert state(c)["probe"]==3 and state(c)["requeued"]==6
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='error'",c.ws)==0
        assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s",c.ws)==6
        no_papers(c)
    with workspaces(db,port,1,12) as (c,names):
        c.mode("missing")
        with exercise(c,"--workers","2","--blocks","10",extra="resilience.COOLDOWN=1") as proc:
            wait_until(lambda:state(c).get("phase")=="cooldown")
            initial=state(c)["issued"]
            assert 2<=initial<=3,initial
            # The second failure starts cooldown while a third CLI may still be
            # starting. Keep its input unchanged until every initial ticket settles.
            wait_until(lambda:state(c)["requeued"]==initial)
            assert state(c)["issued"]==initial
            c.mode("slow")
            wait_until(lambda:state(c).get("phase")=="probe")
            assert state(c)["issued"]==initial+1 and state(c)["probe"]==1
            wait_until(lambda:len(list(c.local.glob("started-*")))==initial+1)
            assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='running'",c.ws)==1
            c.mode("normal")
            out=finished(proc,1)  # Fixed budget, initial failures remain queued.
        assert "恢复原并行数" in out and state(c)["issued"]==10,out
        assert state(c)["completed"]==10-initial and not state(c)["probe"],(initial,state(c),out)
        no_papers(c)
    with workspaces(db,port,1,6) as (c,names):
        c.mode("rate")
        with exercise(c,"--workers","1","--blocks","6",extra="resilience.COOLDOWN=60") as proc:
            wait_until(lambda:state(c).get("phase")=="cooldown")
            c.call("worker","stop")
            finished(proc)
        assert state(c)["issued"]==1 and state(c)["reason"]=="stopped"
        assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s",c.ws)==1
        no_papers(c)
    print("PASS  3 次试领失败停止、双 Agent 故障暂停、试领成功恢复并行、限流冷却期间停止")


def retries(db,port):
    for mode in ("retry_stale","retry_repair"):
        with workspaces(db,port,1,2) as (c,names):
            c.mode(mode)
            with exercise(c,"--workers","1","--blocks","1") as proc:
                out=finished(proc,1 if mode=="retry_stale" else 0)
            assert state(c)["issued"]==1,out
            assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s",c.ws)==1
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",c.ws)==int(mode=="retry_repair")
            if mode=="retry_stale":
                assert scalar(db,"SELECT t->>'reason' FROM tasks WHERE ws=%s AND batch='001'",c.ws)=="missing_output"
                assert state(c)["requeued"]==1 and state(c)["completed"]==0
            else:
                assert state(c)["completed"]==1 and not state(c)["requeued"]
                assert scalar(db,"SELECT entry->>'calls' FROM attempts WHERE ws=%s",c.ws)=="4"
                assert len(list(c.local.glob("started-*")))==4
            no_papers(c)
    print("PASS  断线重试不接纳上次残留答案，首标与补标各重试一次仍只结算一块，无论文残留")


def isolated_errors(db,port):
    for mode,reason in (("transient","limit"),("config","configuration"),("busy","limit"),("normal","storage")):
        with workspaces(db,port,1,3) as (c,names):
            c.mode(mode)
            extra="resilience.MIN_FREE=10**30" if mode=="normal" else ""
            n="1" if mode in ("transient","busy") else "3"
            with exercise(c,"--workers","1","--blocks",n,extra=extra) as proc:
                out=finished(proc,0 if mode=="transient" else 1)
            assert state(c)["reason"]==reason,out
            assert state(c)["issued"]==int(mode!="normal")
            if mode=="transient":
                assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='done'",c.ws)==1
                assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s",c.ws)==1
                assert state(c)["requeued"]==0
            no_papers(c)
    with workspaces(db,port,1,8) as (c,names):
        c.mode("quota_mix")
        # Let a finished report and the quota signal reach the same settlement turn.
        extra="""original=run.Scheduler.settle
def delayed(self,future):
    if future.result().get('items'):
        import time
        deadline=time.monotonic()+3
        while not self.abort() and time.monotonic()<deadline:
            time.sleep(.02)
    original(self,future)
run.Scheduler.settle=delayed"""
        with exercise(c,"--workers","4","--blocks","8",extra=extra) as proc:
            out=finished(proc,1)
        s=state(c)
        assert s["reason"]=="quota" and s["completed"]==1 and s["requeued"]==3 and s["issued"]==4,out
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='running'",c.ws)==0
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",c.ws)==1
        assert scalar(db,"""SELECT count(*) FROM tasks WHERE ws=%s AND state='pending'
                      AND t->>'reason'='quota_exhausted' AND (t->>'failures')::int=0""",c.ws)==3
        no_papers(c)
    print("PASS  短暂模型断网同号重试、模型无权限、服务故障、磁盘不足、额度耗尽先交 1 块再退 3 块")


def outage(db,port,proxy):
    with workspaces(db,port,1,4) as (c,names):
        c.mode("wait")
        # Every heartbeat reaches Postgres but the device receives no acknowledgement.
        proxy.log.clear()
        proxy.always_drop={"heartbeat"}
        try:
            with exercise(c,"--workers","1","--blocks","2") as proc:
                wait_until(lambda: "heartbeat" in proxy.log)
                proxy.fail={"snapshot"}
                wait_until(lambda:state(c).get("phase")=="offline")
                count=proxy.log.count("heartbeat")
                assert count>=1
                wait_until(lambda: not list((c.local/"inflight").glob("*/ticket.json")))
                time.sleep(.3)
                assert proxy.log.count("heartbeat")==count
                c.mode("normal")
                proxy.always_drop.clear()
                proxy.fail.clear()
                out=finished(proc,1)
                assert "长时间断网" in out
                assert state(c)["issued"]==2 and state(c)["completed"]==1,out
                assert state(c)["requeued"]==1 and state(c)["reason"]=="limit"
                assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s",c.ws)==2
                assert scalar(db,"SELECT t->>'reason' FROM tasks WHERE ws=%s AND batch='001'",c.ws)=="device_offline"
                no_papers(c)
        finally:
            proxy.always_drop.clear()
            proxy.fail.clear()
    with workspaces(db,port,2,2) as (c,names):
        proxy.always_drop={"claim"}
        try:
            with exercise(c,"--workers","2","--blocks","3") as proc:
                wait_until(lambda:state(c).get("phase")=="offline")
                assert scalar(db,"SELECT count(*) FROM requests")==1
                assert scalar(db,"SELECT count(*) FROM tasks WHERE state='running'")==2
                proxy.always_drop.clear()
                out=finished(proc)
                assert state(c)["issued"]==3 and state(c)["completed"]==3,out
                assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",names[0])==2
                assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",names[1])==1
                no_papers(c)
        finally:
            proxy.always_drop.clear()
    print("PASS  续期回执全丢不会无限续租，恢复后失联块只计一次，跨区总上限和原请求号有效")


def revisit(db,port):
    with workspaces(db,port,2,2) as (c,names):
        target=names[0]
        # Another device was still busy on the last block when the first pass finished.
        db.execute("""UPDATE tasks SET t=t||jsonb_build_object('status','running','device','test-1',
            'claim',repeat('a',32),'started',floor(extract(epoch FROM now()))::bigint,
            'until',floor(extract(epoch FROM now()))::bigint+600)
            WHERE ws=%s AND batch='002'""",(target,))
        db.commit()
        with exercise(c,"--workers","2","--until-empty") as proc:
            wait_until(lambda:state(c).get("phase")=="revisit")
            assert state(c)["issued"]==1 and state(c)["workspace"]==target
            assert not scalar(db,"SELECT count(*) FROM requests WHERE ws<>%s",target)
            count=scalar(db,"SELECT count(*) FROM requests")
            time.sleep(.35)
            assert scalar(db,"SELECT count(*) FROM requests")==count
            db.execute("UPDATE tasks SET t=jsonb_set(t,'{until}','1') WHERE ws=%s AND batch='002'",(target,))
            db.commit()
            out=finished(proc)
            assert state(c)["issued"]==state(c)["completed"]==4,out
            assert scalar(db,"SELECT count(*) FROM results")==4
            assert scalar(db,"SELECT count(*) FROM tasks WHERE state='running'")==0
            no_papers(c)
    print("PASS  先等待本区并接手失联设备的块，再跨区，等待期间不发空领取请求")


if __name__=="__main__":
    policy()
    with cluster() as (sock,db), local_api(sock) as (port,proxy):
        durable(db,port,proxy)
        archive_six(db,port,proxy)
        stop_rules(db,port)
        isolated_errors(db,port)
        retries(db,port)
        outage(db,port,proxy)
        revisit(db,port)
        assert scalar(db,"SELECT count(*) FROM workspaces")==0
    print("PASS  临时集群和工作区已清理")
