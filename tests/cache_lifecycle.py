"""Local, synthetic Git stores only. Check actual object IDs, not just checkout paths."""
import fcntl
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from offline import ENV, PYTHON, ROOT, fixture, invoke, partial

sys.path.insert(0, str(ROOT / "scripts"))
import cache
import run
import sync


def metadata(root):
    return root / ".local/metadata-v1.git"


def objects(store):
    # No lazy reads or borrowed objects when measuring what's on disk.
    return set(invoke(store, "git", "cat-file", "--batch-all-objects",
                      "--batch-check=%(objectname)").splitlines())


def payload(origin):
    lines = invoke(origin, "git", "ls-tree", "-r", "main", "--", "data", "results")
    return {line.split()[2] for line in lines.splitlines() if line.endswith(".jsonl")}


def test_storage(wd):
    full, origin = fixture(wd, 2500)
    thin = wd / "thin"
    partial(origin, thin)
    # An existing full checkout may contain edits and an obsolete catalog.
    sample = full / "data/2026/001.jsonl"
    sample.write_bytes(b"private local edit")
    old = full / ".local/catalog.git"
    old.mkdir(parents=True)
    (old/"keep").write_text("legacy")
    original = objects(full/".git")
    for root in (full, thin):
        before = objects(root/".git")
        with patch.object(sync, "ROOT", root), sync.Remote() as panel:
            assert not panel.listing()[0].get("issue")
            assert not objects(metadata(root)) & payload(origin)
            assert not (metadata(root)/"objects/info/alternates").exists()
            assert "GIT_ALTERNATE_OBJECT_DIRECTORIES" not in panel.env
        assert not (metadata(root)/"maintenance-time").exists()
        # Make an accidental automatic repack trigger even with a tiny fixture.
        invoke(metadata(root), "git", "config", "gc.autoPackLimit", "1")
        invoke(metadata(root), "git", "config", "gc.autoDetach", "false")
        (root/".local/mode").write_text("bad10")
        invoke(root, PYTHON, "scripts/run.py", "--execute", "--device", root.name,
               "--workers", "2", "--blocks", "2")
        s = json.loads(invoke(origin, "git", "show", "main:monitor/progress.json"))
        blocks = [b for b,t in s["tasks"].items() if t.get("device")==root.name]
        assert len(blocks)==2 and all(s["tasks"][b]["status"]=="done" for b in blocks)
        assert len(list((root/".local").glob("started-*")))==4
        for b in blocks:
            assert not (root/".local"/s["tasks"][b]["claim"]).exists()
        assert not payload(origin) & objects(metadata(root))
        assert objects(root/".git")==before
        assert not (root/".local/sync.jsonl").exists()
        assert not (metadata(root)/"objects/info/commit-graph").exists(), "unexpected auto GC"
        with patch.object(sync, "ROOT", root), sync.Repo("2026") as repo:
            base, state = repo.snapshot()
            assert repo.read(base, "results/2026/001.jsonl").count(b"\n")==500
            assert state["tasks"]["001"]["status"]=="done"
        assert not payload(origin) & objects(metadata(root))
    assert original == objects(full/".git")
    assert sample.read_bytes()==b"private local edit" and (old/"keep").read_text()=="legacy"
    assert not (thin/"data").exists() and not (thin/"results").exists()
    assert not payload(origin) & objects(thin/".git")
    print("PASS  完整及稀疏副本均按远端读取，首标和补标成功后不留回执或论文/结果对象，保留旧文件", flush=True)

    # Simulate a concurrent dashboard while the scheduler is idle between blocks.
    stamp = metadata(thin)/"maintenance-time"
    with patch.object(sync, "ROOT", thin), patch.object(cache, "PACK_LIMIT", 1):
        with sync.Repo("2026") as worker:
            worker.snapshot()
            stamp.touch()
            os.utime(stamp, (1, 1))
            with sync.Remote() as panel:
                panel.listing()
                assert not worker.maintain() and stamp.stat().st_mtime == 1
            assert stamp.stat().st_mtime == 1, "panel ran GC during an active scheduler"
            # Also check an independent process, not just descriptors in this process.
            invoke(thin, PYTHON, "scripts/monitor.py", "--workspaces")
            assert stamp.stat().st_mtime == 1
            calls = []
            actual = worker.git

            def check(*args, **kw):
                if args[0]=="gc":
                    with (thin/".local/metadata.lock").open("rb") as f:
                        try:
                            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError:
                            calls.append(args)
                        else:
                            raise AssertionError("GC did not exclude a concurrent reader")
                return actual(*args, **kw)
            with patch.object(worker, "git", side_effect=check):
                assert worker.maintain() and len(calls)==1
            assert stamp.stat().st_mtime > 1
            assert worker.snapshot()[1]["totals"]["done"]["batches"]==4
        assert not payload(origin) & objects(metadata(thin))
    print("PASS  并发看板与调度器都阻止整理，空闲独占整理后可读且无论文和结果对象", flush=True)

    (thin/".local/mode").write_text("bad11")
    invoke(thin,PYTHON,"scripts/run.py","--execute","--device","bad","--blocks","1",expected=1)
    t=json.loads(invoke(origin,"git","show","main:monitor/progress.json"))["tasks"]["005"]
    assert t["status"]=="error" and (thin/".local"/t["claim"]/"answer-1.jsonl").is_file()
    assert not payload(origin) & objects(metadata(thin))
    with patch.object(run,"LOCAL",thin/".local"):
        assert not run.cleanup_receipts({"claim":t["claim"]},"wrong")
        assert (thin/".local"/t["claim"]/"answer-1.jsonl").is_file()
    print("PASS  失败保留回执，拒绝清理与领取信息不匹配的文件", flush=True)


# Use real local Git and a fake worker. Accelerate only the maintenance check.
LONG_RUN = r"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, "scripts")
import cache, run, sync
run.MAINTENANCE_CHECK = 0
cache.PACK_LIMIT = 1
original_session = run.session
original_git = sync.Repo.git
original_finish = run.finish
events = []
tempdirs = set()
finished = []
def delayed(exe, ticket, repo, raw, abort):
    if ticket["batch"]=="002":
        deadline = time.monotonic()+15
        while "001" not in finished:
            assert time.monotonic()<deadline, "first slot never settled"
            time.sleep(.05)
    return original_session(exe, ticket, repo, raw, abort)
def finish(*args):
    outcome = original_finish(*args)
    finished.extend(outcome)
    events.append(("done", sorted(outcome)))
    return outcome
def observe(self, *args, **kw):
    options = kw.get("env", {})
    if args[0]=="fetch":
        assert "--no-auto-maintenance" in args
        if "GIT_DIR" in options:
            assert args[-2]=="origin" and len(args[-1])==40
            tempdirs.add(options["GIT_DIR"])
    if args[0]=="push":
        assert options["GIT_OBJECT_DIRECTORY"]!=str(self.cache.path)
        tempdirs.add(options["GIT_OBJECT_DIRECTORY"])
    if args[0]=="gc":
        state = json.loads(Path(".local/run-state.json").read_bytes())
        assert state["issued"]==state["completed"] and state["failed"]==0, state
        events.append(("gc", state["issued"]))
    return original_git(self, *args, **kw)
run.session = delayed
run.finish = finish
sync.Repo.git = observe
sys.argv=["run.py","--execute","--device","idle","--workers","2","--blocks","3"]
assert run.main()==0
assert [("done",["001"]),("done",["002"]),("gc",2),("done",["003"])] == events[:4], events
assert len(tempdirs)>=8 and all(not Path(p).exists() for p in tempdirs)
"""


def test_long_run(wd):
    wd.mkdir()
    _, origin = fixture(wd, 2000)
    client = wd/"client"
    partial(origin, client)
    invoke(client, PYTHON, "-B", "-c", LONG_RUN)
    assert not payload(origin) & objects(metadata(client))
    s = json.loads(invoke(origin, "git", "show", "main:monitor/progress.json"))
    assert s["attempts"]==3 and s["tasks"]["004"]["status"]=="pending"
    assert not list((client/".local").glob("*/ticket.json"))
    print("PASS  连续标注先等两块结算，独占整理后再领取下一块，释放输入和提交临时目录", flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请勿使用 python -O 运行测试")
    with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, ENV, clear=True):
        test_storage(Path(td).resolve())
        test_long_run(Path(td).resolve() / "long")
