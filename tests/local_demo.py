"""Private end-to-end demo with a real temporary PostgreSQL, API and mock model."""
import argparse
from contextlib import ExitStack
import fcntl
import json
from io import BytesIO
import os
from pathlib import Path
import platform
import shutil
import subprocess as sp
import uuid

from database import ROOT, cluster, local_api, scalar
from automatic_access import grant
from common import dump, save, sha
from live_upload import mac, block
from workset import add
from continuity import exercise, finished
from recovery import wait_until, state


def wait_for_workers(c):
    lock = c.local/"scheduler.lock"
    if not lock.exists():
        return
    (c.local/"STOP-demo").touch()
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)


def smoke(c,db):
    before = (c.local/"database.json").read_bytes()
    with exercise(c,"--follow","--workers","2") as proc:
        wait_until(lambda:state(c).get("completed")==1 and state(c).get("phase")=="listening")
        assert "2026 · 002" in c.call("demo_send","2026")
        assert "2027 · 001" in c.call("demo_send","2027")
        wait_until(lambda:state(c).get("completed")==3 and state(c).get("phase")=="listening")
        inbox = c.root/"模拟收件箱"
        def read_folder():
            return json.loads(c.call("demo_import","scan","--workspace","2028","--scope","demo",
                                     "--session",uuid.uuid4().hex,"--folder",str(inbox)))["stats"]
        reply=read_folder()
        assert reply["sent"]==300 and reply["pending"]==200 and reply["created"]
        tail,=inbox.glob("待上传-*.json")
        assert len(json.loads(tail.read_bytes()))==200
        save(inbox/"papers.json",dump([json.loads(row) for row in block("more",100).splitlines()]))
        reply=read_folder()
        assert reply["sent"]==300 and not reply["pending"] and not tail.exists()
        assert list(inbox.glob("*.json"))==[inbox/"papers.json"]
        wait_until(lambda:state(c).get("completed")==5 and state(c).get("phase")=="listening")
        (c.local/"STOP-demo").touch()
        finished(proc)
    assert scalar(db,"SELECT count(*) FROM results")==5
    assert scalar(db,"SELECT count(*) FROM ingest_uploaders")==0
    assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE sender='device:demo'")==4
    assert (c.local/"database.json").read_bytes()==before
    print("PASS  同一设备凭证标注、工作区接续、500+100 篇文件合并和尾块清理，共 5 块 1,500 篇模拟论文。")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--smoke",action="store_true")
    p.add_argument("--binary",type=Path,help="Optional local build produced with -D LOCAL_DEMO")
    opt=p.parse_args()
    with ExitStack() as stack:
        socket_dir, db = stack.enter_context(cluster())
        port, _ = stack.enter_context(local_api(socket_dir,uploads=True))
        # Start with an existing import and a single ordinary labeling device.
        body = block("sample",300)
        meta = dict(first=1,stride=1,count=300,bytes=len(body),sha256=sha(body))
        manifest = dump(dict(year="2026",count=300,size=300,layout="sequential",
                             source_sha256=sha(body),batches={"001":meta}))
        add(db,"2026",manifest,BytesIO(body))
        db.execute("UPDATE workspaces SET enabled=true,share_with_devices=false WHERE name='2026'")
        c=mac(stack,port,"2026",grant(db,"2026","demo"),"demo")
        save(c.root/"模拟收件箱/papers.json",dump([json.loads(row) for row in block("folder",500).splitlines()]))
        c.env["AI4S_DEMO_PORT"]=str(port)
        # No fallback to a real CLI even if the fixture executable disappears.
        run=c.root/"scripts/run.py"
        original = run.read_text()
        if original.count('cli = shutil.which("codex")') != 1:
            raise RuntimeError("无法锁定模拟标注程序，已退出演示。")
        run.write_text(original.replace('cli = shutil.which("codex")',
                                        'cli = str(LOCAL.parent / "bin/codex")'))
        c.mode("slow")
        (c.root/"weekly.json").write_bytes(dump([[90,90]]*1000))
        shutil.copyfile(ROOT/"tests/demo_send.py",c.root/"scripts/demo_send.py")
        save(c.local/"demo.json",dump({"port":port}))
        stack.callback(wait_for_workers,c)
        if opt.smoke:
            smoke(c,db)
            return
        binary=opt.binary.resolve() if opt.binary else c.root/"AI4S-Demo"
        if not opt.binary:
            sp.run(["xcrun","swiftc","-swift-version","5","-target",platform.machine()+"-apple-macosx13.0",
                    "-D","LOCAL_DEMO","-parse-as-library",ROOT/"desktop/App.swift","-o",binary],check=True)
        print("已启动本地演示。关闭演示窗口后将清理模拟数据。",flush=True)
        env=dict(os.environ,**c.env)
        env["PATH"]=str(c.bin)+":/usr/bin:/bin"
        sp.run([binary],cwd=c.root,env=env,check=True)


if __name__=="__main__":
    main()
