"""Network, stop, auth, lost-lease and quota exercises on ephemeral loopback services."""
from contextlib import contextmanager
import json
import subprocess as sp
import sys
import tempfile
import time
from database import Client, check, cluster, local_api, scalar


def wait_until(condition, seconds=15):
    deadline=time.monotonic()+seconds
    while not condition():
        if time.monotonic()>deadline:
            raise TimeoutError("fixture timed out")
        time.sleep(.03)


def state(c):
    path=c.local/"run-state.json"
    return json.loads(path.read_bytes()) if path.exists() else {}


@contextmanager
def setup(db, port, n=2):
    with check.fixture(db, n, width=4) as (name, _, keys), tempfile.TemporaryDirectory() as td:
        c=Client(td,port,name)
        c.authorize(keys[0])
        yield c, name
        c.clean()


@contextmanager
def fast_run(c, timeout=.35):
    code = f"""import sys
sys.path.insert(0, 'scripts')
import dbclient, run
dbclient.RECOVERY_SECONDS={timeout}
run.HEARTBEAT=.15
dbclient.RETRY_SECONDS=.06
dbclient.RETRY_MAX=.16
sys.exit(run.main())
"""
    with sp.Popen([sys.executable, "-B", "-c", code, "--workspace", c.ws, "--execute", "--workers", "2",
                   "--blocks", "2"], cwd=c.root, env=c.env, stdout=sp.PIPE,stderr=sp.STDOUT) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=8)


def test_expiry(db, port):
    with setup(db, port) as (c, name):
        c.mode("slow")
        with fast_run(c, timeout=6) as proc:
            wait_until(lambda: len(list(c.local.glob("started-*")))==2)
            db.execute("update tasks set t=jsonb_set(t,'{until}','1') where ws=%s and batch='001'", (name,))
            db.commit()
            output=proc.communicate(timeout=15)[0].decode()
            assert proc.returncode==1 and "stale" in output,output
        assert state(c)["failed"]==1 and state(c)["completed"]==1
        assert db.execute("select batch,state from tasks where ws=%s order by batch",(name,)).fetchall()==[
            ("001","pending"),("002","done")]
        assert scalar(db,"select batch from results where ws=%s",name)=="002"
    print("PASS  一个领取号过期，只停止对应会话，另一块正常提交")


def test_stop(db,port,proxy):
    for drop in (False,True):
        with setup(db,port) as (c,name):
            c.mode("slow")
            if drop:
                proxy.drop={"claim"}
            c.call("worker","start","--workspace",name,"--workers","1","--blocks","2")
            if drop:
                wait_until(lambda:state(c).get("phase")=="waiting")
            else:
                wait_until(lambda:len(list(c.local.glob("started-*")))==1)
            assert "已有调度器" in c.call("worker","start","--workspace",name,expected=1)
            assert "不再补领" in c.call("worker","stop")
            wait_until(lambda:state(c).get("phase")=="finished")
            details=state(c)
            assert details["reason"]=="stopped" and details["issued"]==details["completed"]==1,details
            assert scalar(db,"select count(*) from requests where ws=%s",name)==1
            assert scalar(db,"select count(*) from tasks where ws=%s and state='pending'",name)==1
            assert not list(c.local.glob("inflight/*/ticket.json"))
            assert not proxy.drop
    print("PASS  本机互斥、停止领取、领取回执遗失后仍能找回任务并完成收尾")


def test_timeout(db,port,proxy):
    for action in ("snapshot","finish"):
        with setup(db,port) as (c,name):
            proxy.fail={action}
            try:
                with fast_run(c, timeout=.7) as proc:
                    wait_until(lambda:state(c).get("phase")=="offline")
                    assert proc.poll() is None
                    assert not scalar(db,"select count(*) from results where ws=%s",name)
                    assert scalar(db,"select count(*) from requests where ws=%s",name)==int(action=="finish")
                    assert len(list((c.local/"outbox").glob("*.json")))==(2 if action=="finish" else 0)
                    assert not list(c.local.glob("inflight/*/ticket.json"))
                    if action=="snapshot":
                        c.call("worker","stop")
                    else:
                        proxy.fail.clear()
                    output=proc.communicate(timeout=15)[0].decode()
                    assert "连接中断" in output,output
                    if action=="snapshot":
                        assert state(c)["reason"]=="stopped" and not scalar(db,
                            "select count(*) from requests where ws=%s",name)
                    else:
                        assert proc.returncode==0 and state(c)["completed"]==2,output
                        assert not list((c.local/"outbox").glob("*.json"))
                        assert scalar(db,"select count(*) from results where ws=%s",name)==2
                        assert len(list(c.local.glob("started-*")))==2
            finally:
                proxy.fail.clear()
    print("PASS  长时间断网可停止，未获确认时保存合格结果，恢复后仅补交一次")


def test_errors(db,port):
    with setup(db,port) as (c,name):
        file = c.local/"database.json"
        file.chmod(0o644)
        assert "权限过宽" in c.run("--blocks","1",expected=2)
        file.chmod(0o600)
        c.authorize("bad"*15)
        msg = c.run("--blocks","1",expected=2)
        assert "未获授权" in msg and "bad" not in msg
        assert scalar(db,"select count(*) from requests where ws=%s",name)==0
    with setup(db,port) as (c,name):
        (c.bin/"codex").write_text("#!/bin/sh\nexit 1\n")
        assert "codex login" in c.call("worker","start","--workspace",name,expected=1)
        assert scalar(db,"select count(*) from requests where ws=%s",name)==0
    for mode, expected, finished in (("quota","quota",0),("login","error",0),("disconnect","limit",1)):
        with setup(db,port) as (c,name):
            c.mode(mode)
            c.run("--workers","2","--blocks","2",expected=1)
            assert state(c)["reason"]==expected and state(c)["completed"]==finished,state(c)
            assert not scalar(db,"select count(*) from tasks where ws=%s and state='running'",name)
    print("PASS  凭证权限与撤销、全局额度耗尽、模型登录错误、单会话中断")


if __name__=="__main__":
    with cluster() as (socketdir,db), local_api(socketdir) as (port,proxy):
        test_expiry(db,port)
        test_timeout(db,port,proxy)
        test_errors(db,port)
        test_stop(db,port,proxy)
        assert scalar(db,"select count(*) from workspaces")==0
