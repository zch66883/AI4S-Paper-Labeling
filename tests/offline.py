"""Label compatibility, order, split, validation and synthetic model output. No service."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
FAKE = r'''#!/usr/bin/env python3
import json, pathlib, sys, time, os
argv = sys.argv
if argv[1:] == ["login", "status"]:
    sys.exit(0)
if argv[1:] == ["app-server", "--listen", "stdio://"]:
    samples=pathlib.Path.home()/"weekly.json"
    for line in sys.stdin:
        msg=json.loads(line)
        if msg["method"]=="initialized":continue
        if msg["method"]=="initialize":
            result={}
        elif msg["method"]=="account/read":
            assert msg["params"]=={"refreshToken":False}
            result={"account":{"type":"chatgpt","email":"fixture@example.invalid","planType":"pro"}}
        else:
            assert msg["method"]=="account/rateLimits/read"
            pending=json.loads(samples.read_text())
            week,short=pending.pop(0)
            samples.write_text(json.dumps(pending))
            windows=[dict(windowDurationMins=10080,usedPercent=100-week),
                     dict(windowDurationMins=300,usedPercent=100-short)]
            if len(pending)%2:windows.reverse()
            result=dict(rateLimitsByLimitId=dict(codex=dict(limitId="codex",
                        primary=windows[0],secondary=windows[1])))
        print(json.dumps(dict(id=msg["id"],result=result)),flush=True)
    sys.exit(0)
assert argv[1] == "exec" and "--no-subagents" in argv and "--no-read-memories" in argv
assert argv[argv.index("-m")+1] == "gpt-6.3-astra" and argv[argv.index("--effort")+1] == "low"
data = sys.stdin.buffer.read().decode()
rows = [json.loads(x) for x in data.splitlines() if x.startswith("[")]
assert len(rows) and all(len(r) in (2,3) for r in rows)
assert all(isinstance(r[1], dict) and "id" in r[1] for r in rows)
if len(rows)>1 and "extra" in rows[0][1]:
    assert any(r[1].get("extra")=="sample_title" for r in rows)
    if rows[0][0] == 1: assert "abstract" not in rows[0][1]
elif len(rows)>1:
    assert all(set(r[1])=={"id","title","article_type","abstract","keywords"} for r in rows)
out = pathlib.Path(argv[argv.index("-o")+1])
local=out.parents[2]
test=(local/"mode").read_text() if (local/"mode").exists() else ""
ticket=json.loads((out.parent/"ticket.json").read_bytes())
attempt=2 if len(rows[0])==3 else 1
(local/("started-"+str(os.getpid()))).write_text(ticket["batch"])
if test in ("retry_stale","retry_repair"):
    mark=local/("tried-"+ticket["batch"]+"-"+str(attempt))
    if not mark.exists():
        mark.touch()
        # A failed process may leave a plausible answer before losing its stream.
        out.write_text("\n".join(json.dumps(dict(index=i,fixed=["排除"],dynamic=[]))
                                 for i,*_ in rows)+"\n")
        print(json.dumps(dict(type="turn.failed",error=dict(message="stream disconnected before completion"))))
        sys.exit(1)
    if test=="retry_stale":
        print(json.dumps(dict(type="turn.completed")))
        sys.exit(0)
    if attempt==1:
        rows=rows[1:]
if test in ("transient","rate","busy","config"):
    mark=local/("tried-"+ticket["batch"])
    if not mark.exists() or test!="transient":
        mark.touch()
        reason={"rate":"HTTP 429 too many requests","busy":"503 service unavailable",
                "transient":"stream disconnected before completion",
                "config":"model_not_found"}[test]
        print(json.dumps(dict(type="turn.failed",error=dict(message=reason))))
        sys.exit(1)
if test=="quota_mix":
    if ticket["batch"]=="002":
        time.sleep(.4)
        print(json.dumps(dict(type="turn.failed",error=dict(message="usage_limit_reached"))))
        sys.exit(1)
    if ticket["batch"]!="001":
        time.sleep(20)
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
if test=="flaky":
    mark=local/("attempted-"+ticket["batch"])
    if ticket["batch"]=="002" or (ticket["batch"]=="001" and not mark.exists()):
        mark.touch()
        rows=[]
if test=="bad11":
    rows=rows[11:]
if test=="bad10" and attempt==1 and rows[0][0]==1:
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
        invalid = [471,7,87,121,333,20,29,44,131,250,498][:n]
        def call(prompt):
            entries=[json.loads(line) for line in prompt.decode().splitlines() if line.startswith("[")]
            for entry in entries:
                assert len(entry) == (3 if len(attempts)>=2 else 2)
                assert entry[1] == papers[entry[0]-1]
                if len(attempts)>=2:
                    assert isinstance(entry[2], str) and entry[2]
            indexes=[entry[0] for entry in entries]
            attempts.append(indexes)
            good={i:dump(dict(index=i,fixed=["研究论文","AI"],dynamic=[str(i)])) for i in indexes}
            if len(attempts)<=2:
                for i,k in enumerate(invalid,1):
                    if k not in good: continue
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
        assert list(map(len,attempts))==([300,200,n] if 1<=n<=10 else [300,200]),attempts
    for n in (0,1,10,11):
        run(n)
    run(1,True)
    check(dict(id="x",fixed=["研究论文","AI4S"],dynamic=[]),"id","x")
    print("PASS  首标和补标保留全部字段、缺失和重复 ID、错行、乱序、0/1/10/11 篇边界",flush=True)


def test_split():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for folder in ["rules", "scripts"]:
            shutil.copytree(ROOT/folder, root/folder)
        shutil.copyfile(ROOT/"config.json", root/"config.json")
        source = root/"workset.jsonl"
        rows = [json.dumps({"id": i}).encode() + b"\n" for i in range(1003)]
        source.write_bytes(b"".join(rows))
        def run(*args):
            return json.loads(subprocess.check_output([PYTHON, "-B", "scripts/split.py", *args], cwd=root))
        assert run("--create", source)["blocks"] == 4
        assert run("--verify", "--source", source)["papers"] == 1003
        from common import dump, sha
        ws = root/"data"/"stripe"
        ws.mkdir()
        entries = {}
        for i in range(3):
            body = b"".join(rows[i::3])
            b = f"{i+1:03}"
            (ws/(b+".jsonl")).write_bytes(body)
            entries[b] = dict(first=i+1, stride=3, bytes=len(body), count=len(rows[i::3]), sha256=sha(body))
        (ws/"manifest.json").write_bytes(dump(dict(year="stripe", size=500, layout="stripe-v1",
                    count=len(rows), source_sha256=sha(source.read_bytes()), batches=entries)))
        assert run("--workspace", "stripe", "--verify", "--source", source)["papers"] == 1003
        assert not (root/".git").exists()
    print("PASS  顺序分块、末块与历史交错布局均可逐字节还原")


if __name__ == "__main__":
    test_article_types()
    test_dynamic_labels()
    test_lab_labels()
    test_jsonl()
    test_split()
