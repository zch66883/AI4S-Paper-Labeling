"""Wall-clock cutoffs, including failures before and after an actual reservation."""
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from database import Replies, cluster, local_api, scalar
from continuity import exercise, finished, no_papers
from queue_rules import workspaces
from recovery import state, wait_until
import run


def boundary():
    obj = object.__new__(run.Scheduler)
    obj.args = SimpleNamespace(deadline=1800)
    obj.deadline_hit = False
    with patch.object(run.time, "time", side_effect=[1799.99, 1800, 1801, 1500]):
        assert not obj.deadline_reached()
        assert obj.deadline_reached() and obj.deadline_reached()
        assert obj.deadline_reached()  # never reopen after a backward clock correction
    print("PASS  仅早于截止时刻可新领，恰好到点即停，回拨时间不能重开本轮")


def modes(db, port):
    with workspaces(db, port, 2, 2) as (c, names):
        past, future = str(int(time.time())-1), str(int(time.time())+120)
        assert "截止时间" in c.run("--deadline", past, expected=2)
        assert "截止时间" in c.call("worker", "start", "--workspace", c.ws, "--deadline", past, expected=1)
        for option in (["--blocks","1"], ["--current-only"], ["--until-empty"], ["--replace-block","001"]):
            assert "not allowed" in c.run(*option, "--deadline", future, expected=2)
        assert "not allowed" in c.call("worker","start","--deadline",future,"--blocks","2",expected=2)
        assert scalar(db,"SELECT count(*) FROM requests")==0
        c.run("--workers","2","--deadline",future)
        assert state(c)["issued"]==state(c)["completed"]==4 and state(c)["reason"]=="empty"
        assert scalar(db,"SELECT count(distinct ws) FROM results")==2
        no_papers(c)
    print("PASS  过期及互斥参数零领取，截止前跨区接续，无活跃任务时提前结束")


def drain(db, port):
    with workspaces(db,port,2,4) as (c,names):
        c.mode("wait")
        cli=c.bin/"codex"
        cli.write_text(cli.read_text().replace("time.sleep(30)", "time.sleep(3.5)"))
        end=int(time.time())+3
        c.env["TZ"]="America/Los_Angeles"
        started=c.call("worker","start","--workspace",c.ws,"--workers","2","--deadline",str(end))
        beijing=time.strftime("%Y-%m-%d %H:%M:%S",time.gmtime(end+8*3600))
        assert "北京时间 "+beijing in started,started
        info=json.loads((c.local/"scheduler.json").read_bytes())
        assert info["deadline"]==end and info["batches"] is None and not info["currentOnly"]
        wait_until(lambda:state(c).get("phase")=="draining")
        assert time.time() >= end and state(c)["issued"]==2
        assert "收尾" in c.call("worker","status")
        wait_until(lambda:state(c).get("phase")=="finished")
        assert state(c)["reason"]=="deadline" and state(c)["completed"]==2
        assert state(c)["failed"]==state(c)["requeued"]==0
        assert scalar(db,"SELECT count(*) FROM requests")==1
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",names[0])==2
        assert scalar(db,"SELECT count(*) FROM tasks WHERE state='pending'")==6
        assert scalar(db,"SELECT min((t->>'ended')::bigint) FROM tasks WHERE state='done'")>=end
        no_papers(c)
    print("PASS  跨时区显示北京时间，后台双 Agent 到点同时收尾，完成两块不计失败，无补领或切区")


def lost_reply(db, port, proxy):
    initial=Replies.__call__
    for delivered, errors_first in ((False,False), (True,False), (False,True), (True,True)):
        with workspaces(db,port,1,4) as (c,names):
            if errors_first:
                db.execute("""UPDATE tasks SET t=t||jsonb_build_object('status','error','device','test-1',
                          'claim',repeat('e',32),'started',1,'ended',2,'failures',2)
                          WHERE ws=%s AND batch='004'""",(c.ws,))
            # A ticket from an earlier crashed job belongs to this device but not this run.
            db.execute("""UPDATE tasks SET t=t||jsonb_build_object('status','running','device','test-0',
                      'claim',repeat('d',32),'started',floor(extract(epoch FROM now()))::bigint-10,
                      'until',floor(extract(epoch FROM now()))::bigint+500)
                      WHERE ws=%s AND batch='001'""",(c.ws,))
            db.commit()
            seen=[]
            async def observe(self,scope,receive,send):
                if scope["type"]=="http" and scope["path"].endswith("/claim"):
                    seen.append(time.time())
                return await initial(self,scope,receive,send)
            failed = proxy.always_drop if delivered else proxy.fail
            failed.add("claim")
            try:
                end=int(time.time())+2
                # Retry delay is 3 s. The deadline is earlier than the first resend.
                with patch.object(Replies,"__call__",observe):
                    flags = ["--errors-first"] if errors_first else []
                    c.run("--workers","1","--deadline",str(end),*flags)
            finally:
                failed.clear()
            assert len(seen)==1 and seen[0]<end<=time.time(),seen
            assert state(c)["reason"]=="deadline"
            assert state(c)["issued"]==state(c)["completed"]==int(delivered)
            assert scalar(db,"SELECT count(*) FROM requests")==int(delivered)
            expected_batch = "004" if errors_first else "002"
            assert scalar(db,"SELECT count(*) FROM results WHERE batch=%s",expected_batch)==int(delivered)
            if errors_first:
                assert scalar(db,"SELECT state FROM tasks WHERE batch='002'")=="pending"
                assert scalar(db,"SELECT state FROM tasks WHERE batch='004'")==("done" if delivered else "error")
            assert scalar(db,"SELECT t->>'claim' FROM tasks WHERE batch='001'")=="d"*32
            no_papers(c)
    print("PASS  普通与异常领取的请求或回执丢失，到点只读核对，不重发、不接管旧任务、不切换阶段")


def finish_after_end(db, port, proxy):
    with workspaces(db,port,2,3) as (c,names):
        end=int(time.time())+2
        proxy.fail.add("finish")
        proxy.log.clear()
        try:
            with exercise(c,"--workers","1","--deadline",str(end),
                          extra="dbclient.RECOVERY_SECONDS=15") as proc:
                wait_until(lambda:state(c).get("phase")=="waiting")
                wait_until(lambda:time.time()>=end)
                assert proc.poll() is None
                assert len(list((c.local/"outbox").glob("*.json")))==1
                proxy.fail.clear()
                finished(proc)
        finally:
            proxy.fail.clear()
        assert state(c)["reason"]=="deadline" and state(c)["completed"]==1
        assert proxy.log.count("claim")==1 and proxy.log.count("finish")>=2
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",c.ws)==1
        assert scalar(db,"SELECT count(*) FROM tasks WHERE state='pending'")==5
        no_papers(c)
    print("PASS  在途结果提交时断网，截止后恢复只交原结果，不领新块")


def paused(db, port, proxy):
    for phase in ("offline", "cooldown", "revisit"):
        with workspaces(db,port,1,4) as (c,names):
            if phase=="offline":
                proxy.fail.add("snapshot")
            elif phase=="cooldown":
                c.mode("rate")
            else:
                db.execute("""UPDATE tasks SET t=t||jsonb_build_object('status','running','device','test-1',
                      'claim',md5(batch),'started',floor(extract(epoch FROM now()))::bigint,
                      'until',floor(extract(epoch FROM now()))::bigint+500) WHERE ws=%s""",(c.ws,))
                db.commit()
            end=int(time.time())+2
            try:
                with exercise(c,"--workers","1","--deadline",str(end),
                              extra="resilience.COOLDOWN=60\nresilience.REVISIT=60") as proc:
                    wait_until(lambda:state(c).get("phase")==phase)
                    finished(proc)
            finally:
                proxy.fail.clear()
            assert end<=time.time()<end+3 and state(c)["reason"]=="deadline",state(c)
            assert state(c)["issued"]==int(phase=="cooldown") and not state(c)["probe"]
            assert scalar(db,"SELECT count(*) FROM attempts")==int(phase=="cooldown")
            no_papers(c)
    print("PASS  离线、冷却或等待他机交回时到点退出，不再试领")


if __name__=="__main__":
    boundary()
    with cluster() as (sock,db), local_api(sock) as (port,proxy):
        modes(db,port)
        drain(db,port)
        lost_reply(db,port,proxy)
        finish_after_end(db,port,proxy)
        paused(db,port,proxy)
        assert scalar(db,"SELECT count(*) FROM workspaces")==0
