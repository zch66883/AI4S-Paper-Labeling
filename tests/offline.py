"""Offline only. Local file transport, isolated copies and fake model subprocesses."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHONPATH", "AI4S_SCHEDULER_FD"))}
ENV.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
           GIT_TERMINAL_PROMPT="0", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
FAKE = r'''#!/usr/bin/env python3
import json, pathlib, sys, time, os
argv = sys.argv
assert argv[1] == "exec" and "--no-subagents" in argv and "--no-read-memories" in argv
assert argv[argv.index("-m")+1] == "gpt-6.3-astra" and argv[argv.index("--effort")+1] == "low"
data = sys.stdin.buffer.read().decode()
rows = [json.loads(x) for x in data.splitlines() if x.startswith("[")]
assert len(rows) and all(len(r) in (2,3) for r in rows)
assert all(isinstance(r[1], dict) and "id" in r[1] for r in rows)
if len(rows)>1:
    assert any(r[1].get("extra")=="sample_title" for r in rows)
    assert any("abstract" not in r[1] for r in rows)
out = pathlib.Path(argv[argv.index("-o")+1])
local=out.parents[1]
test=(local/"mode").read_text() if (local/"mode").exists() else ""
ticket=json.loads((out.parent/"ticket.json").read_bytes())
attempt=2 if len(rows[0])==3 else 1
(local/("started-"+str(os.getpid()))).write_text(ticket["batch"])
if test=="login" or (test=="disconnect" and ticket["batch"]=="001"):
    reason="unauthorized" if test=="login" else "stream disconnected before completion"
    print(json.dumps(dict(type="turn.failed",error=dict(message=reason))))
    sys.exit(1)
if test=="quota" and ticket["batch"]=="001":
    time.sleep(.5)
    print(json.dumps(dict(type="turn.failed",error=dict(message="usage_limit_reached"))))
    sys.exit(1)
if test=="missing":
    print(json.dumps(dict(type="turn.completed")))
    sys.exit(0)
if test in ("quota","wait"):
    time.sleep(30)
if test=="slow":
    time.sleep(1.5)
if test=="bad11":
    rows=rows[11:]
if test=="bad10" and attempt==1:
    rows=rows[10:]
if test=="repeat":
    rows=rows[1:]
records=[]
for i, *_ in reversed(rows):
    term = "复核" if test=="revised" else "研究"
    records.append(json.dumps(dict(index=i,fixed=["研究论文","AI","机器学习"],dynamic=[term+str(i)]),ensure_ascii=False))
out.write_text("解释不参与解析\n"+"\n".join(records)+"\n", encoding="utf-8")
print(json.dumps(dict(type="turn.completed",usage=dict(input_tokens=2,output_tokens=1))))
'''
RACE = '''
import sys, time
from pathlib import Path
sys.path.insert(0,"scripts")
import run
from sync import Repo
gate, device = sys.argv[1:]
original = Repo.commit
def race(self, base, files, title):
    c = original(self, base, files, title)
    if not hasattr(self, "waited"):
        self.waited = True
        Path(gate, device).write_text(base)
        until = time.monotonic() + 20
        while not all(Path(gate, d).exists() for d in ("A","B")):
            if time.monotonic()>until: raise TimeoutError("race barrier")
            time.sleep(.03)
    return c
Repo.commit = race
sys.argv = ["run.py","--execute","--device",device,"--workers","4","--blocks","4"]
sys.exit(run.main())
'''


def invoke(cwd, *cmd, expected=0):
    p = subprocess.run(cmd, cwd=cwd, env=ENV, capture_output=True, timeout=90)
    if p.returncode != expected:
        raise RuntimeError(str(cmd[:2])+"\n"+p.stdout.decode() + p.stderr.decode())
    return p.stdout.decode()


def fixture(wd, count=5304):
    src = wd/"source"
    src.mkdir()
    for folder in ("rules", "scripts"):
        shutil.copytree(ROOT/folder, src/folder, ignore=shutil.ignore_patterns("__pycache__"))
    for f in ("config.json", ".gitignore", ".gitattributes", "README.md"):
        shutil.copy2(ROOT/f, src/f)
    fake = wd/"mock-worker"
    fake.write_text(FAKE, encoding="utf-8")
    fake.chmod(0o700)
    p = src/"scripts/run.py"
    code = p.read_text()
    p.write_text(code[:code.index("def codex_executable():")] +
                 "def codex_executable():\n    return " + repr(str(fake)) + "\n\n" + code[code.index("def quota_error("):])
    p = src/"scripts/sync.py"
    p.write_text(p.read_text().replace("min_gap = 11", "min_gap = 0"))
    f=wd/"synthetic.jsonl"
    f.write_text("".join(json.dumps(dict(id=(i if i%3 else "duplicate"),
                                      **({"extra":"sample_title"} if i%2 else {"abstract":f"fake_abstract {i}"})))
                         +"\n" for i in range(count)))
    invoke(src,PYTHON,"scripts/split.py","--create",str(f))
    invoke(src,PYTHON,"scripts/monitor.py","--init")
    invoke(src,PYTHON,"scripts/run.py")
    invoke(src,"git","init","-q","-b","main")
    invoke(src,"git","add",".")
    commit(src)
    origin=wd/"remote.git"
    invoke(wd,"git","clone","-q","--bare",str(src),str(origin))
    invoke(origin,"git","config","uploadpack.allowFilter","true")
    invoke(origin,"git","config","uploadpack.allowAnySHA1InWant","true")
    invoke(src,"git","remote","add","origin",origin.as_uri())
    return src, origin


def commit(src):
    invoke(src,"git","-c","user.email=offline@example.invalid","-c","user.name=Offline","commit","-qm","fixture")


def partial(origin, local):
    invoke(local.parent,"git","clone","-q","--filter=blob:none","--sparse","--single-branch",
           "--branch","main","--no-tags",origin.as_uri(),str(local))
    invoke(local,"git","sparse-checkout","set","--no-cone","/*","!/*/","/rules/","/scripts/")


def test_read_retry():
    from unittest.mock import patch
    sys.path.insert(0, str(ROOT/"scripts"))
    from sync import git
    lost = subprocess.CompletedProcess([], 128, b"", b"LibreSSL SSL_connect: SSL_ERROR_SYSCALL")
    denied = subprocess.CompletedProcess([], 128, b"", b"Authentication failed")
    ok = subprocess.CompletedProcess([], 0, b"ok", b"")
    for cmd, replies in [("cat-file", [lost, ok]), ("fetch", [lost, lost, ok]),
                         ("fetch", [lost]*3), ("fetch", [denied]), ("push", [lost])]:
        with patch("sync.sync_log"), patch("sync.time.sleep"), \
                patch("sync.subprocess.run", side_effect=replies) as run:
            assert git(cmd, check=False) is replies[-1]
            assert run.call_count == len(replies)
    print("PASS  临时网络故障只重试读取，写入与认证失败不重复执行", flush=True)


def test_article_types():
    sys.path.insert(0, str(ROOT/"scripts"))
    from common import dump
    from validate import ARTICLE_TYPES, annotate, encode, partition, validate
    names = ["研究论文","综述","数据资源","研究方案","观点评论","其他学术文献"]
    assert ARTICLE_TYPES == set(names)
    def line(i, labels, dynamic=None):
        return dump(dict(index=i, fixed=labels, dynamic=dynamic or []))
    for label in names:
        assert not partition(line(1, [label]), [1])[1]
    for labels in [[], ["AI"], ["Review"], ["文献综述"], ["综述","研究论文"],
                   ["综述","综述"], ["综述","排除"], ["综述","机器学习"]]:
        assert partition(line(1, labels), [1])[1]
    assert partition(line(1, ["排除"], ["研究"]), [1])[1]
    assert partition(line(1, ["综述"], ["综述"]), [1])[1]
    rows = [(i, {"id":i, "title":str(i)}) for i in range(1,6)]
    calls = []
    def model(prompt):
        assert all(name.encode() in prompt for name in names)
        calls.append([json.loads(l)[0] for l in prompt.splitlines() if l.startswith(b"[")])
        if len(calls) == 1:
            return (line(1, ["AI4S","自主实验室","领域综述","综述"]) + line(2, ["排除"])
                    + line(3, ["观点评论"]) + line(4, []) + line(5, ["综述","研究论文"]))
        return line(4, ["数据资源"]) + line(5, ["研究方案"])
    items = annotate(rows, model)
    assert calls == [[1,2,3,4,5],[4,5]]
    assert [i["fixed"] for i in items] == [
        ["综述","AI4S","自主实验室","领域综述"], [], ["观点评论"], ["数据资源"], ["研究方案"]]
    validate(encode(items), [1,2,3,4,5])
    for labels in [["排除"], ["AI","综述"], ["AI"], ["观点评论","综述"]]:
        try:
            validate(dump(dict(id=1, fixed=labels, dynamic=[])), [1])
        except ValueError:
            continue
        raise AssertionError(labels)
    print("PASS  六类单选、排除与无主题区分、类型置首、领域综述并存、类型异常补标",flush=True)


def test_dynamic_labels():
    sys.path.insert(0, str(ROOT/"scripts"))
    from common import dump
    from validate import make_input, validate
    rows = [(1, {"id": 1, "title": "医学影像"})]
    for errors in (None, {1: "缺失"}):
        prompt = make_input(rows, errors).decode()
        assert prompt.count("### 3．自主抽取动态标签") == 1
        assert "能够概括多篇同类论文" in prompt and "无须逐项覆盖" in prompt
        assert "1–2 个" in prompt and "必要时可增加至3个" in prompt
        assert "通常为2-4个" not in prompt
    legacy = ["三维医学图像分割", "低秩适配", "几何约束", "二维到三维迁移"]
    validate(dump(dict(id=1, fixed=["研究论文"], dynamic=legacy)), [1])
    print("PASS  首标和补标采用同一研究方向提示词，兼容已有的四标签结果", flush=True)


def test_lab_labels():
    sys.path.insert(0, str(ROOT/"scripts"))
    from validate import partition
    from common import dump
    def accepted(*labels):
        line = dump(dict(index=1, fixed=["研究论文", *labels], dynamic=[]))
        good, _ = partition(line, [1])
        return 1 in good
    assert accepted("AI4S", "科学智能体", "科研任务规划")
    assert accepted("AI4S", "自主实验室", "实验仿真", "自主性分级")
    assert accepted("AI4S", "自主实验室", "科学智能体", "实验数据解析", "科研任务规划")
    assert not accepted("AI4S", "自主实验室", "科学智能体", "科学智能体")
    assert not accepted("AI4S", "自主实验室", "自动化合成")
    assert not accepted("AI4S", "科学智能体", "实验仿真")
    assert not accepted("自主实验室", "科学智能体")
    print("PASS  F4 和 F6 共享科学智能体，父标签校验与平铺去重", flush=True)


def test_jsonl():
    sys.path.insert(0, str(ROOT/"scripts"))
    from validate import annotate, check, encode, inputs, validate
    from common import dump, sha
    papers = [dict(id="repeat" if i%2 else i, title=f"论文 {i}") for i in range(1,501)]
    papers[470] = {"id": 0, "自定义": {"terms": ["a", None]}, "index": 8, "empty": "",
                   "other": False, "notes": "line 1\nline 2", "scores": [0, 1.5]}
    papers[6] = {"任意信息": "保留全部字段"}
    papers[86] = {"id": "repeat", "abstract": None, "keywords": []}
    raw = b"".join(map(dump, papers))
    m = {"batches": {"001": {"count": len(papers), "sha256": sha(raw)}}}
    rows = inputs("001", m, raw)
    assert rows == [(paper.get("id"), paper) for paper in papers]
    def run(n, bad_again=False):
        attempts=[]
        def call(prompt):
            entries=[json.loads(line) for line in prompt.decode().splitlines() if line.startswith("[")]
            for entry in entries:
                assert len(entry) == (3 if attempts else 2)
                assert entry[1] == papers[entry[0]-1]
                if attempts:
                    assert isinstance(entry[2], str) and entry[2]
            indexes=[entry[0] for entry in entries]
            attempts.append(indexes)
            good={i:dump(dict(index=i,fixed=["研究论文","AI"],dynamic=[str(i)])) for i in indexes}
            if len(attempts)==1:
                for i in range(1,n+1):
                    k = [471,7,87,121,333,20,29,44,131,250,498][i-1]
                    if i==1: good[k]=dump(dict(index=k,fixed=["研究论文","工程设计"],dynamic=[]))
                    elif i==2: good[k]+=good[k]
                    elif i==3: good[k]=b"{broken json\n"
                    elif i==4: good[k]=dump(dict(index=k,fixed=["研究论文","unknown"],dynamic=[]))
                    elif i==5: good[k]=dump(dict(index=k,fixed=["研究论文","AI","AI"],dynamic=[]))
                    else: del good[k]
            elif bad_again:
                del good[471]
            return b"".join(reversed(list(good.values())))
        try:
            items=annotate(rows,call)
        except ValueError as exc:
            assert n>10 or bad_again,exc
        else:
            assert n<=10 and not bad_again
            validate(encode(items),[p.get("id") for p in papers])
            assert [v["dynamic"] for v in items]==[[str(i)] for i in range(1,501)]
        assert list(map(len,attempts))==([500,n] if 1<=n<=10 else [500]),attempts
    for n in (0,1,10,11):
        run(n)
    run(1,True)
    check(dict(id="x",fixed=["研究论文","AI4S"],dynamic=[]),"id","x")
    print("PASS  首标和补标保留全部字段、缺失和重复 ID、错行、乱序、0/1/10/11 篇边界",flush=True)


def test(wd):
    src,origin=fixture(wd)
    a,b,gate=wd/"a",wd/"b",wd/"gate"
    gate.mkdir()
    def show(path,ref="main"):
        return invoke(origin,"git","show",ref+":"+path)
    def read():
        return json.loads(show("monitor/progress.json"))
    def listing(local):
        return json.loads(invoke(local,PYTHON,"scripts/monitor.py","--workspaces"))
    def cached(local,kind="data"):
        tree = invoke(origin,"git","ls-tree","-r","main","--",kind+"/2026")
        ids={l.split()[2]:Path(l.split()[-1]).stem for l in tree.splitlines() if l.endswith(".jsonl")}
        have=invoke(local,"git","cat-file","--batch-all-objects","--batch-check=%(objectname)")
        return {ids[obj] for obj in have.splitlines() if obj in ids}
    def mode(local,name):
        (local/".local").mkdir(exist_ok=True)
        (local/".local/mode").write_text(name)
    def app(local, *args, expected=0):
        return invoke(local,PYTHON,"scripts/worker.py",*args,expected=expected)
    def wait(local,check,timeout=40):
        end=time.monotonic()+timeout
        while not check():
            if time.monotonic()>end:
                raise TimeoutError(app(local,"status"))
            time.sleep(.15)
    def done(local):
        wait(local,lambda: "已停止" in app(local,"status"))
        r=json.loads((local/".local/run-state.json").read_bytes())
        assert r["phase"]=="finished",app(local,"status")
        return r
    for local in (a,b):
        partial(origin,local)
        assert not (local/"data").exists()
        assert listing(local)[0]["count"]==5304
        assert not cached(local)
    # Provision another workspace remotely, after both thin clients were cloned.
    f=wd/"small"
    f.write_text('{"id":"S","metadata":{"topics":["test"]}}\n')
    name="测试 2027"
    invoke(src,PYTHON,"scripts/split.py","--workspace",name,"--create",str(f))
    invoke(src,PYTHON,"scripts/monitor.py","--workspace",name,"--init")
    invoke(src,"git","add",".")
    commit(src)
    invoke(src,"git","push","-q","origin","main")
    assert [x["name"] for x in listing(a)]==["2026",name] and not cached(a)
    assert len(listing(src))==2
    app(src,"start","--workspace",name,"--workers","4","--blocks","1")
    assert done(src)["completed"]==1
    assert listing(a)[1]["completed"]==1
    assert read()["totals"]["done"]["papers"]==0
    assert json.loads(show("results/"+name+"/001.jsonl"))["id"]=="S"
    print("PASS  本地没有 data，仍能发现远端新增工作区，分区进度与结果独立，完整副本和部分克隆均可用",flush=True)
    ps=[subprocess.Popen([PYTHON,"-c",RACE,str(gate),device],cwd=local,env=ENV,
                         stdout=subprocess.PIPE,stderr=subprocess.STDOUT) for local,device in [(a,"A"),(b,"B")]]
    for p in ps:
        log=p.communicate(timeout=90)[0].decode()
        assert p.returncode==0, log
    assert (gate/"A").read_bytes()==(gate/"B").read_bytes()
    s=read()
    assert s["totals"]["done"]==dict(batches=8,papers=4000)
    for local,device in [(a,"A"),(b,"B")]:
        assigned={n for n,t in s["tasks"].items() if t.get("device")==device}
        assert len(assigned)==4 and not cached(local) and not cached(local,"results")
        assert not list((local/".local").glob("*/ticket.json"))
        assert {p.read_text() for p in (local/".local").glob("started-*")} == assigned
    assert not invoke(a,"git","status","--porcelain")
    assert "4,001 / 5,305" in show("monitor/progress.svg")
    assert "4,000 / 5,304" in show("monitor/workspaces/2026/progress.svg")
    print("PASS  多机竞争、各取 4 块、总进度和工作区进度",flush=True)
    for n,k in (("bad10",1),("bad11",0),("repeat",0)):
        mode(a,n)
        app(a,"start","--workers","4","--blocks","1")
        live=done(a)
        assert live["issued"]==1 and live["completed"]==k,live
    assert read()["totals"]["error"]["batches"]==2
    assert read()["totals"]["done"]["papers"]==4500
    rows=[json.loads(x) for x in show("results/2026/009.jsonl").splitlines()]
    assert rows[0]==dict(id=4000,fixed=["研究论文","AI","机器学习"],dynamic=["研究1"])
    assert rows[-1]["id"]==4499
    app(a,"start")
    assert done(a)["issued"]==0
    mode(a,"bad11")
    app(a,"start","--retry-errors")
    assert done(a)["failed"]==2 # An error produced in this run is not retried.
    mode(a,"normal")
    app(a,"start","--retry-errors")
    assert done(a)["completed"]==2
    assert read()["totals"]["done"]["papers"]==5304
    assert "100.00%" in show("monitor/progress.svg")
    assert len(show("results/2026/011.jsonl").splitlines())==304
    print("PASS  真正的脚本仅补 10 行，11 行和补标失败转异常，按开关整块重领，尾块 304 篇",flush=True)
    path="results/2026/001.jsonl"
    old=show(path)
    other_result=show("results/"+name+"/001.jsonl")
    attempts=read()["attempts"]
    mode(a,"revised")
    replace=[PYTHON,"scripts/run.py","--workspace","2026","--device","A","--replace-block","001","--execute"]
    invoke(a,*replace)
    new=show(path)
    assert new!=old and "复核1" in new and read()["attempts"]==attempts+1
    assert read()["totals"]["done"]["papers"]==5304
    mode(a,"bad11")
    invoke(a,*replace,expected=1)
    assert show(path)==new and read()["tasks"]["001"]["status"]=="error"
    assert read()["totals"]["done"]["papers"]==4804
    mode(b,"normal")
    app(b,"start","--retry-errors")
    assert done(b)["completed"]==1 and show(path)==old
    assert show("results/"+name+"/001.jsonl")==other_result
    mode(a,"missing")
    invoke(a,PYTHON,"scripts/run.py","--device","A","--workspace",name,"--replace-block","001",
           "--execute",expected=1)
    t=json.loads(show("monitor/workspaces/"+name+"/progress.json"))["tasks"]["001"]
    assert t["status"]=="error" and show("results/"+name+"/001.jsonl")==other_result
    assert json.loads(show("monitor/usage/"+name+"/001-"+t["claim"]+".json"))["calls"]==1
    print("PASS  有效新结果替换同名文件，失败保留旧文件，跨区隔离，未生成文件直接异常",flush=True)
    # Fresh local-only remote for close, stop, quota, and expired leases.
    other=wd/"lifecycle"
    other.mkdir()
    src,origin=fixture(other,2000)
    a=other/"client"
    partial(origin,a)
    mode(a,"quota")
    app(a,"start","--workers","3","--blocks","3")
    r=done(a)
    assert r["reason"]=="quota" and r["failed"]==3,r
    s=read()
    assert all(s["tasks"][b]["reason"]=="quota_exhausted" for b in ("001","002","003"))
    mode(a,"slow")
    app(a,"start","--workers","1","--retry-errors")
    wait(a,lambda:read()["tasks"]["004"]["status"]=="running")
    app(a,"start",expected=1)
    app(a,"stop")
    r=done(a)
    assert r["completed"]==1 and r["reason"]=="stopped",r
    mode(a,"wait")
    prev=set((a/".local").glob("started-*"))
    owner=subprocess.Popen([PYTHON,"-c","import time;time.sleep(60)"],env=ENV)
    try:
        app(a,"start","--workers","2","--retry-errors","--owner-pid",str(owner.pid))
        wait(a,lambda:len(set((a/".local").glob("started-*"))-prev)==2)
    finally:
        owner.terminate()
        owner.wait()
    assert done(a)["reason"]=="app_closed"
    assert sum(r.get("reason")=="app_closed" for r in read()["tasks"].values())==2
    assert read()["totals"]["done"]["papers"]==500
    for path in (set((a/".local").glob("started-*"))-prev):
        try: os.kill(int(path.name.split("-")[1]),0)
        except ProcessLookupError: pass
        else: raise AssertionError("子进程未退出")
    print("PASS  额度耗尽中断本机全部会话，停止按钮让在途块完成，关闭应用终止子进程并标记异常",flush=True)
    invoke(a,PYTHON,"-c",'''
import sys,time
sys.path.insert(0,"scripts")
from sync import Repo
from claim import reserve,finish,heartbeat
with Repo("2026") as repo:
    _,s=repo.snapshot()
    allow={b:t["claim"] for b,t in s["tasks"].items() if t["status"]=="error"}
    t=reserve(repo,"old",1,eligible=allow)[0]
    before=time.time
    time.time=lambda:before()+180
    heartbeat(repo,[t])
    time.time=lambda:before()+610
    assert not heartbeat(repo)
    time.time=lambda:before()+790
    assert heartbeat(repo)==[t["batch"]]
    time.time=before
    _,s=repo.snapshot()
    b=t["batch"]
    assert s["tasks"][b]["reason"]=="device_offline"
    newer=reserve(repo,"new",1,eligible={b:t["claim"]})[0]
    assert finish(repo,[dict(ticket=t,error="late")])=={b:"stale"}
    assert finish(repo,[dict(ticket=newer,error="bad")])=={b:"error"}
    assert not reserve(repo,"old",1,eligible={b:t["claim"]})
''')
    print("PASS  心跳续期、失联异常、拒绝过期回执与旧异常重领",flush=True)


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("请勿使用 python -O 运行测试")
    test_read_retry()
    test_article_types()
    test_dynamic_labels()
    test_lab_labels()
    test_jsonl()
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp))
