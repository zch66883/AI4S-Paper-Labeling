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
        assert batches==["001","002","003","005","001","002","004"],out
        tasks=dict(db.execute("SELECT batch,t FROM tasks WHERE ws=%s",(name,)).fetchall())
        assert tasks["001"]["status"]=="done" and tasks["004"]["status"]=="done"
        assert tasks["002"]["status"]=="error" and tasks["002"]["failures"]==2
        assert scalar(db,"SELECT count(*) FROM attempts WHERE ws=%s AND entry->>'status'='pending'",name)==2
        assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",name)==4
        sys.modules["api"].cache.clear()
        ws=json.loads(c.call("portal","status",name))[0]
        assert ws["done"]==4 and ws["errors"]==1 and ws["running"]==0
        c.mode("normal")
        assert "完成 1 块" in c.run("--until-empty")
        assert scalar(db,"SELECT count(*) FROM tasks WHERE ws=%s AND state='done'",name)==5
        print("PASS  普通块优先，首次失败回队，第二次失败才标红，历史异常保留并默认重试，每轮有限")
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
        assert "完成 1 块" in c.run("--current-only","--workers","2")
        assert "完成 0 块" in c.run("--current-only")
        assert scalar(db,"SELECT count(*) FROM requests WHERE ws<>%s",c.ws)==0
        print("PASS  当前工作区在四区中独立领取，重试、领空后都不跨区，三个其他区无领取请求")


if __name__=="__main__":
    with cluster() as (socketdir,db), local_api(socketdir) as (port,proxy):
        queue(db,port)
        routing(db,port)
        current_only(db,port)
        assert scalar(db,"select count(*) from workspaces")==0
