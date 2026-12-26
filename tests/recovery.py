"""Inject transport faults into the real scheduler against a local file-only remote."""
import json
import tempfile
from pathlib import Path
from offline import PYTHON, fixture, partial, invoke


SCENARIO = r'''
import json, subprocess, sys, time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, "scripts")
import run, sync
from sync import Repo, NetworkError, NetworkTimeout

case = sys.argv.pop()
state = Path(".local/run-state.json")
real_git = Repo.git
real_fetch = Repo.fetch
real_load = Repo.load_batch
pushes = []
dropped = False
loaded = 0
# Accelerate only the retry clock. Keep subprocesses, leases and Git real.
clock = [0.0]
def sleep(seconds):
    clock[0] += max(seconds, .01)
sync.time = SimpleNamespace(time=time.time, monotonic=lambda: clock[0], sleep=sleep)

def fetch(self):
    global dropped
    if case=="timeout":
        raise NetworkError("temporary")
    if case=="stop_wait":
        if json.loads(state.read_bytes())["phase"]=="waiting":
            Path(".local/STOP-repair").touch()
        raise NetworkError("temporary")
    if case=="lost_ack" and len(pushes)==1 and not dropped:
        dropped=True
        raise NetworkError("cannot check the accepted claim yet")
    return real_fetch(self)

def load(self,base,b):
    global loaded
    loaded+=1
    if case=="download" and loaded==1:
        raise NetworkError("missing connection")
    return real_load(self,base,b)

def git(self,*args,**kwargs):
    if args[0]!="push":
        return real_git(self,*args,**kwargs)
    pushes.append(args[-1])
    if case=="rejected" and len(pushes)==2:
        return subprocess.CompletedProcess([],128,b"",b"fatal: connection reset by peer")
    if case=="expired" and len(pushes)==2:
        sync.time.time=lambda:time.time()+610
        raise subprocess.TimeoutExpired("git push",1)
    if case=="result_timeout" and len(pushes)>=2:
        raise subprocess.TimeoutExpired("git push",1)
    result=real_git(self,*args,**kwargs)
    if case=="lost_ack" and len(pushes) in (1,2):
        raise subprocess.TimeoutExpired("git push",1)
    return result

Repo.git,Repo.fetch,Repo.load_batch = git,fetch,load
sys.argv=["run.py","--execute","--device","repair","--workers","1","--blocks","1"]
rc=run.main()
result=json.loads(state.read_bytes())
assert result["phase"]=="finished",result
if case in ("timeout","result_timeout"):
    assert rc==1 and result["reason"]=="network_timeout" and 300<=clock[0]<301,(clock,result)
    assert (not pushes if case=="timeout" else result["failed"]==1)
elif case=="stop_wait":
    assert rc==0 and result["reason"]=="stopped" and not pushes and clock[0]<20
elif case=="expired":
    assert rc==1 and result["failed"]==1 and result["reason"]=="limit"
else:
    assert rc==0 and result["issued"]==result["completed"]==1,result
    if case=="lost_ack": assert dropped and len(pushes)==2
    if case=="download": assert loaded==2
    if case=="rejected": assert len(pushes)==3
'''

def test_recovery(wd):
    src,origin=fixture(wd,5000)
    local=wd/"client"
    partial(origin,local)
    cache=local/".local"
    cache.mkdir()
    def ledger():
        return json.loads(invoke(origin,"git","show","main:monitor/progress.json"))
    def exercise(case):
        log=invoke(local,PYTHON,"-c",SCENARIO,case)
        assert "暂停领取" in log,log
        if case in ("lost_ack","download","rejected"):
            assert "连接已恢复" in log,log

    (cache/"mode").write_text("disconnect")
    invoke(local,PYTHON,"scripts/run.py","--execute","--device","two-slots","--workers","2",
           "--blocks","3",expected=1)
    s=ledger()
    assert [s["tasks"][b]["status"] for b in ("001","002","003")]==["error","done","done"]
    assert s["attempts"]==3
    print("PASS  单会话断开只影响 001，继续完成 002 和 003，无整块自动重跑",flush=True)
    (cache/"mode").write_text("login")
    invoke(local,PYTHON,"scripts/run.py","--execute","--device","single","--workers","1",
           "--blocks","2",expected=1)
    assert ledger()["attempts"]==4
    assert json.loads((cache/"run-state.json").read_bytes())["reason"]=="error"
    (cache/"mode").write_text("normal")
    exercise("timeout")
    exercise("stop_wait")
    (cache/"STOP-repair").unlink()
    assert ledger()["attempts"]==4
    print("PASS  登录错误停领、模拟 300 秒持续断网、等待中主动停止",flush=True)
    for i,case in enumerate(("lost_ack","download","rejected"),5):
        exercise(case)
        s=ledger()
        assert s["attempts"]==i and s["tasks"][f"{i:03d}"]["status"]=="done"
        assert s["totals"]["running"]["batches"]==0
        assert len(list(cache.glob("started-*")))==i
        assert not (cache/s["tasks"][f"{i:03d}"]["claim"]).exists()
    print("PASS  已接受领取及结果但回执丢失、下载中断、未送达重新提交，不多领不重标",flush=True)
    exercise("expired")
    s=ledger()
    assert s["tasks"]["008"]["reason"]=="device_offline"
    assert (cache/s["tasks"]["008"]["claim"]/"answer-1.jsonl").is_file()
    assert not invoke(origin,"git","ls-tree","main","--","results/2026/008.jsonl")
    exercise("result_timeout")
    s=ledger()
    assert s["tasks"]["009"]["status"]=="running" and s["tasks"]["010"]["status"]=="pending"
    assert not invoke(origin,"git","ls-tree","main","--","results/2026/009.jsonl")
    assert (cache/s["tasks"]["009"]["claim"]/"answer-1.jsonl").is_file()
    print("PASS  恢复时已过期不交结果，持续无法提交只等一个窗口，保留远程租约待超时",flush=True)


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test_recovery(Path(tmp))
