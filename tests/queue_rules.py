"""Exercise first and second failure status, preserved historical errors, and routing."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

from psycopg.types.json import Jsonb
from database import Client, check, cluster, dump, local_api, scalar


@contextmanager
def workspaces(db,port,n,blocks):
    with ExitStack() as stack:
        all_ws = [stack.enter_context(check.fixture(db,blocks,width=15)) for _ in range(n)]
        keys = {w:tokens[0] for w,_,tokens in all_ws}
        names = sorted(keys,reverse=True)
        td = stack.enter_context(tempfile.TemporaryDirectory())
        c=Client(td,port,names[0])
        config=c.local/"database.json"
        config.touch(mode=0o600)
        config.write_bytes(dump({"workspaces":{w:dict(device="test-0",token=keys[w]) for w in names}}))
        db.execute("UPDATE workspaces SET synthetic=false WHERE revision='test'")
        db.commit()
        sys.modules["api"].cache.clear()
        try:
            yield c,names
            c.clean()
        finally:
            db.execute("UPDATE workspaces SET synthetic=true WHERE revision='test'")
            db.commit()
            sys.modules["api"].cache.clear()


def queue(db,port):
    with workspaces(db,port,1,5) as (c,names):
        name=names[0]
        prior=dict(device="historical",claim=uuid.uuid4().hex,count=15,status="error",
                   started=100,ended=120,reason="prior_error")
        db.execute("UPDATE tasks SET t=%s WHERE ws=%s AND batch='004'",(Jsonb(prior),name))
        db.commit()
        assert json.loads(c.call("portal","status",name))[0]["errors"]==1
        assert scalar(db,"SELECT t FROM tasks WHERE ws=%s AND batch='004'",name)==prior
        c.mode("flaky")
        out=c.run("--workers","1","--until-empty",expected=1)
        batches=re.findall(name+r"/([0-9]+)  已领取",out)
        assert batches==["001","002","003","005","001","002"],out
        tasks=dict(db.execute("SELECT batch,t FROM tasks WHERE ws=%s",(name,)).fetchall())
        assert tasks["001"]["status"]=="done" and tasks["004"]==prior
        assert tasks["002"]["status"]=="error" and tasks["002"]["failures"]==2
        assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s AND entry->>'status'='pending'",name)==2
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",name)==3
        sys.modules["api"].cache.clear()
        ws=json.loads(c.call("portal","status",name))[0]
        assert ws["done"]==3 and ws["errors"]==2 and ws["running"]==0
        c.mode("normal")
        assert "完成 0 块" in c.run("--until-empty")
        assert "完成 2 块" in c.run("--until-empty","--errors-first")
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='done' AND NOT t ? 'failures'",name)==5
        print("PASS  普通块优先，首次回队，第二次才标红，默认跳过新旧异常，手动成功后清除失败计数")
    with workspaces(db,port,1,2) as (c,names):
        c.mode("flaky")
        c.run("--workers","1","--blocks","1",expected=1)
        sys.modules["api"].cache.clear()
        ws=json.loads(c.call("portal","status",names[0]))[0]
        assert ws["done"]==0 and ws["errors"]==0 and ws["running"]==0
        assert scalar(db,"SELECT t->>'failures' FROM tasks WHERE ws=%s AND batch='001'",names[0])=="1"
        c.mode("normal")
        out=c.run("--workers","2","--blocks","2")
        assert re.findall(names[0]+r"/([0-9]+)  已领取",out)==["002","001"]
        print("PASS  首次错误计入待领取，指定 1 块后停领，下一轮先正常再重试")


def errors_first(db,port):
    def seed(name,batch,expired=False):
        t=dict(device="test-1",claim=uuid.uuid4().hex,count=15,started=1)
        if expired:
            t.update(until=10,status="running",failures=1)
        else:
            t.update(ended=10,status="error",failures=2)
        db.execute("UPDATE tasks SET t=%s WHERE ws=%s AND batch=%s",(Jsonb(t),name,batch))
        db.commit()

    with workspaces(db,port,3,3) as (c,names):
        c.ws=names[1]
        seed(names[2],"003")
        seed(names[0],"002",expired=True)
        seed(names[0],"003")
        assert "不能" in c.run("--replace-block","001","--errors-first",expected=2)
        assert scalar(db,"SELECT count(*) FROM requests")==0
        out=c.run("--workers","4","--blocks","1","--errors-first")
        assert re.findall(r"(qa-[a-f0-9]+)/(\d+)  已领取",out)==[(names[1],"001")],out
        out=c.run("--workers","4","--blocks","3","--errors-first")
        assert re.findall(r"(qa-[a-f0-9]+)/(\d+)  已领取",out)==[
            (names[1],"002"),(names[1],"003"),(names[2],"003")],out
        assert scalar(db,"SELECT count(*) FROM results")==4
        assert scalar(db,"SELECT count(*) FROM tasks WHERE state='pending'")==3
        seed(names[2],"002")
        out=c.run("--workers","1","--blocks","3")
        assert re.findall(r"(qa-[a-f0-9]+)/(\d+)  已领取",out)==[
            (names[2],"001"),(names[0],"001"),(names[0],"002")],out
        assert not json.loads((c.local/"scheduler.json").read_bytes())["errorsFirst"]
        print("PASS  本区优先于下一区红块，合计上限跨区生效，默认跳过红块但处理已有一次失败的过期块")

    with workspaces(db,port,2,3) as (c,names):
        seed(c.ws,"002")
        seed(names[1],"001")
        c.mode("flaky")
        out=c.run("--workers","1","--current-only","--errors-first",expected=1)
        assert re.findall(c.ws+r"/(\d+)  已领取",out)==["002","001","003","001"],out
        assert scalar(db,"SELECT t->>'failures' FROM tasks WHERE ws=%s AND batch='002'",c.ws)=="3"
        assert scalar(db,"SELECT count(*) FROM requests WHERE ws<>%s",c.ws)==0
        c.mode("normal")
        assert "完成 0 块" in c.run("--current-only")
        assert "完成 4 块" in c.run("--deadline",str(int(time.time())+60),"--errors-first")
        assert scalar(db,"SELECT count(*) FROM results")==6
        print("PASS  单区手动失败只尝试一次，继续普通块且不跨区，定时模式可在下一轮重新处理")

    with workspaces(db,port,1,1) as (c,names):
        assert "完成 1 块" in c.run("--errors-first","--until-empty")
        print("PASS  没有异常块时直接处理普通块")


def routing(db,port):
    with workspaces(db,port,4,2) as (c,names):
        c.ws=names[1]
        order=names[1:]+names[:1]
        out=c.run("--workers","4","--blocks","5")
        taken=re.findall(r"(qa-[a-f0-9]+)/[0-9]+  已领取",out)
        assert taken==[order[0],order[0],order[1],order[1],order[2]],out
        assert scalar(db,"select count(*) from results")==5
        out=c.run("--workers","4","--until-empty")
        taken=re.findall(r"(qa-[a-f0-9]+)/[0-9]+  已领取",out)
        assert taken==[order[2],order[3],order[3]],out
        assert scalar(db,"select count(*) from results")==8
        assert out.count("继续领取工作区")==3
        assert "完成 0 块" in c.run("--workers","2","--blocks","100")
        prior=scalar(db,"SELECT count(*) FROM requests")
        c.run("--replace-block","001")
        assert scalar(db,"SELECT count(*) FROM requests")==prior+1
        assert scalar(db,"SELECT count(*) FROM results")==9
        print("PASS  四区接续，合计上限 5 跨区按 2+2+1 分配，持续领取绕回一次，重标不跨区")


def current_only(db, port):
    with workspaces(db,port,4,3) as (c,names):
        c.ws = names[2]
        assert "not allowed" in c.run("--blocks","1","--current-only",expected=2)
        assert "not allowed" in c.call("worker","start","--blocks","1","--current-only",expected=2)
        assert scalar(db,"SELECT count(*) FROM requests")==0
        c.mode("flaky")
        c.call("worker","start","--workspace",c.ws,"--workers","2","--current-only")
        end=time.monotonic()+15
        while time.monotonic()<end:
            path=c.local/"run-state.json"
            if path.exists() and json.loads(path.read_bytes())["phase"]=="finished":
                break
            time.sleep(.05)
        info=json.loads((c.local/"scheduler.json").read_bytes())
        assert info["currentOnly"] and not info["batches"] and info["workspace"]==c.ws
        state=json.loads(path.read_bytes())
        assert state["phase"]=="finished" and state["issued"]==5 and state["completed"]==2,state
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='error'",c.ws)==1
        assert scalar(db,"SELECT count(*) FROM requests WHERE ws<>%s",c.ws)==0
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws<>%s AND state='pending'",c.ws)==9
        c.mode("normal")
        assert "完成 0 块" in c.run("--current-only")
        assert "完成 1 块" in c.run("--current-only","--workers","2","--errors-first")
        assert "完成 0 块" in c.run("--current-only")
        assert scalar(db,"SELECT count(*) FROM requests WHERE ws<>%s",c.ws)==0
        print("PASS  当前工作区在四区中独立领取，重试、领空后都不跨区，三个其他区无领取请求")


if __name__=="__main__":
    with cluster() as (socketdir,db), local_api(socketdir) as (port,proxy):
        queue(db,port)
        errors_first(db,port)
        routing(db,port)
        current_only(db,port)
        assert scalar(db,"select count(*) from workspaces")==0
