"""Run an actual signed Mac ZIP in a disposable home with real loopback SSH and Postgres.

The optional --upgrade-from flag exercises the previous app's public GitHub updater
after publication. Without the flag, the entire rehearsal is offline.
"""
import argparse
import ast
from contextlib import redirect_stdout
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess as sp
import sys
import tempfile
import time
import uuid
from unittest.mock import patch
import zipfile

from database import ROOT, check, cluster, local_api, scalar
from enrollment import free_port, sshd
from automatic_access import create
from recovery import wait_until
import devices
sys.path.insert(0, str(ROOT/"uploader"))
import push


def setup(home):
    bin_dir = home/"bin"
    bin_dir.mkdir()
    (bin_dir/"python3").symlink_to(sys.executable)
    tree = ast.parse((ROOT/"tests/offline.py").read_text())
    fake = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign)
                and getattr(n.targets[0],"id",None)=="FAKE")
    (bin_dir/"codex").write_text(fake)
    (bin_dir/"codex").chmod(0o700)
    return dict(HOME=str(home), PATH=str(bin_dir), LANG="en_US.UTF-8", PYTHONDONTWRITEBYTECODE="1")


def verify(app, archive):
    sp.run(["/usr/bin/codesign","--verify","--strict","--all-architectures",app],check=True)
    binary = app/"Contents/MacOS/PaperLabeler"
    assert set(sp.check_output(["/usr/bin/lipo","-archs",binary]).split())=={b"x86_64",b"arm64"}
    with zipfile.ZipFile(archive) as z:
        for member in z.namelist():
            assert (app.parent/member).read_bytes()==z.read(member)


def test(db, port, proxy, home, archive, previous):
    env=setup(home)
    storage=home/"Library/Application Support/AI4S-Paper-Labeling"
    local=storage/".local"
    folder=home/"access"
    folder.mkdir(mode=0o700)
    candidate=previous or archive
    sp.run(["/usr/bin/ditto","-x","-k",candidate,home],check=True)
    app=home/"AI4S 论文标注.app"
    verify(app,candidate)
    resources=app/"Contents/Resources"
    scripts=resources/"client/scripts"
    client_port=free_port()
    def run(*args,cwd=home,expected=0,timeout=55):
        p=sp.run([sys.executable,"-E","-s","-B",*args],cwd=cwd,env=env,
                 capture_output=True,timeout=timeout)
        assert p.returncode==expected,(p.returncode,p.stderr.decode()[:300])
        return p.stdout
    def portal(action,*args,expected=0,module="portal"):
        # Redirect only SSH's loopback endpoint numbers, in memory. No production
        # host, a user's viewer tunnel, or installed file is touched.
        wrapper=f"""import sys, subprocess
sys.path.insert(0,{str(scripts)!r})
import {module} as tool
original=subprocess.run
def test_ports(args,*a,**kw):
    args=[('127.0.0.1:{client_port}:127.0.0.1:{port}' if v=='127.0.0.1:18080:127.0.0.1:18080'
           else v.replace('.api:127.0.0.1:18080','.api:127.0.0.1:{port}').replace(
               '-iTCP@127.0.0.1:18080','-iTCP@127.0.0.1:{client_port}') if isinstance(v,str) else v)
           for v in args]
    return original(args,*a,**kw)
subprocess.run=test_ports
tool.main()"""
        return run("-c",wrapper,action,*args,expected=expected)
    def sql(statement):
        row=db.execute(statement).fetchone()[0]
        db.commit()
        return row
    def admin(*args, key=""):
        out=io.StringIO()
        # Same issue/list/revoke parser and registry, only SQL uses the temporary cluster.
        with patch.object(devices,"compose",sql), patch.object(sys,"argv",[
                "device","--access",str(folder),*args]), patch("builtins.input",return_value=key), redirect_stdout(out):
            devices.main()
        return out.getvalue()
    def upgrade(action,*args):
        return json.loads(run(resources/"updater.py",action,app,*args,cwd=storage,timeout=170))
    pub=json.loads(run(scripts/"portal.py","public-key"))["key"]
    tokenfile=home/"qa-mac.device.json"
    with sshd(home,free_port(),port,folder/"authorized_keys") as config, \
            patch.object(devices,"PREFIX",devices.PREFIX.replace(":18080",":"+str(port))):
        (folder/"server.json").write_bytes(check.dump(config))
        names=devices.enabled(sql)
        assert len(names)==2 and "已签发" in admin("issue","qa-mac","--out",str(tokenfile),key=pub)
        assert "qa-mac" in admin("list") and not tokenfile.stat().st_mode & 0o077
        try:
            assert sorted(json.loads(portal("import",tokenfile))["imported"])==sorted(names)
            tokenfile.unlink()
            files=[local/"database.json",local/"device_ed25519",local/"device_ed25519.pub"]
            preserved=[p.read_bytes() for p in files]
            assert scalar(db,"SELECT count(*) FROM requests")==0
            if previous:
                before=plistlib.loads((app/"Contents/Info.plist").read_bytes())["CFBundleShortVersionString"]
                plan=upgrade("check")
                assert plan["app"] and plan["current"]==before
                assert plan["digest"]=="sha256:"+hashlib.sha256(archive.read_bytes()).hexdigest()
                verify(app,previous)
                assert plan["ticket"]==upgrade("check")["ticket"]
                assert upgrade("install",plan["ticket"])["restart"]
                verify(app,archive)
                assert not upgrade("check")["app"]
                assert [p.read_bytes() for p in files]==preserved
                print("PASS  在线正式版检查、暂缓、再检查、升级、复核、设备密钥及接入配置保留")
            verify(app,archive)
            snapshot=json.loads(portal("status",names[0]))
            assert snapshot[0]["device"]=="qa-mac" and len(snapshot)==2
            conn=http.client.HTTPConnection("127.0.0.1",client_port,timeout=5)
            conn.request("GET","/api/progress?blocks_only=true")
            assert len(json.loads(conn.getresponse().read())["workspaces"])==2
            conn.close()
            assert scalar(db,"SELECT count(*) FROM requests")==0
            print("PASS  签名包生成公钥、管理员粘贴签发、导入文件、私有 SSH，看进度零领取")
            proxy.drop={"claim","finish"}
            worker=scripts/"worker.py"
            run(worker,"start","--workspace",names[0],"--current-only","--workers","2")
            pid=json.loads((local/"scheduler.json").read_bytes())["pid"]
            def done():
                state=local/"run-state.json"
                data=json.loads(state.read_bytes()) if state.exists() else {}
                return data.get("pid")==pid and data.get("phase")=="finished"
            wait_until(done,40)
            assert not proxy.drop
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",names[0])==2
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",names[1])==0
            assert "完成 1 块" in run(scripts/"run.py","--workspace",names[0],"--blocks","1","--execute").decode()
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",names[1])==1
            # The server accepts this claim, but the reply is lost immediately
            # before the cutoff. The app may only recover it by reading the snapshot.
            proxy.drop={"claim"}
            proxy.log.clear()
            end=int(time.time())+3
            run(worker,"start","--workspace",names[1],"--workers","1","--deadline",str(end))
            pid=json.loads((local/"scheduler.json").read_bytes())["pid"]
            wait_until(done,35)
            timed=json.loads((local/"run-state.json").read_bytes())
            assert timed["reason"]=="deadline" and timed["issued"]==timed["completed"]==1
            assert not proxy.drop and proxy.log.count("claim")==1 and time.time()>=end
            assert scalar(db,"SELECT count(*) FROM results WHERE ws=%s",names[1])==2
            print("PASS  正式包定时领取，到点只核对已分配任务并收尾，未补领")
            assert scalar(db,"SELECT count(*) FROM tasks WHERE state='error'")==2
            proxy.drop={"claim","finish"}
            run(worker,"start","--workspace",names[1],"--workers","2","--blocks","1","--errors-first")
            info=json.loads((local/"scheduler.json").read_bytes())
            assert info["errorsFirst"]
            pid=info["pid"]
            wait_until(done,40)
            assert not proxy.drop
            assert scalar(db,"SELECT state FROM tasks WHERE ws=%s AND batch='003'",names[1])=="done"
            assert scalar(db,"SELECT count(*) FROM attempts WHERE batch='003'")==1
            assert scalar(db,"SELECT (entry->>'calls')::int FROM attempts WHERE batch='003'")==2
            assert "完成 0 块" in run(scripts/"run.py","--workspace",names[0],"--blocks","1","--execute").decode()
            assert scalar(db,"SELECT state FROM tasks WHERE ws=%s AND batch='003'",names[0])=="error"
            print("PASS  签名包默认跳过红块，手动重试共用限额，500 篇分两次调用，丢失回执仍只结算一块")
            for temp in ("inflight","outbox"):
                assert not list((local/temp).glob("**/*"))
            assert [p.read_bytes() for p in files]==preserved
            for path in local.rglob("*"):
                if path.is_file():
                    assert b"sample_title" not in path.read_bytes()
                    assert b"synthetic input" not in path.read_bytes()
            assert not any((home/d).exists() for d in (".git","data","monitor","results"))
            # A new workspace appears on the signed app over the original SSH
            # tunnel. Neither the device file nor the keys get rewritten.
            limited = home/"limited.device.json"
            key = home/"limited"
            sp.run(["/usr/bin/ssh-keygen","-q","-t","ed25519","-N","","-f",key],check=True)
            admin("issue","limited","--workspace",names[0],"--out",str(limited),
                  key=devices.pubfile(key.with_suffix(".pub")))
            create(db,"new-zone",True)
            sys.modules["api"].cache.clear()
            grants = devices.inventory(sql)
            assert grants["limited"] == [names[0]] and "new-zone" in grants["qa-mac"]
            rows = json.loads(portal("status","new-zone"))
            assert next(r for r in rows if r["name"]=="new-zone")["device"] == "qa-mac"
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws='new-zone'") == 0
            run(worker,"start","--workspace","new-zone","--workers","1","--current-only")
            pid=json.loads((local/"scheduler.json").read_bytes())["pid"]
            wait_until(done,35)
            assert json.loads((local/"run-state.json").read_bytes())["reason"] == "empty"
            assert scalar(db,"SELECT count(*) FROM results WHERE ws='new-zone'") == 1
            assert [p.read_bytes() for p in files]==preserved
            assert "已移除" in admin("revoke","limited")
            print("PASS  签名包原 SSH 连接直接发现并完成新增区，接入配置和密钥不变，限定签发保持原区")
            for i in range(4):
                create(db, "weekly-"+str(i), True)
            sys.modules["api"].cache.clear()
            samples=home/"weekly.json"
            samples.write_text(json.dumps([[18,3],[18,100],[12,80],[13,40]]))
            proxy.log.clear()
            run(worker,"start","--workspace","weekly-3","--workers","1","--blocks","4","--stop-on-refresh")
            info=json.loads((local/"scheduler.json").read_bytes())
            pid=info["pid"]
            wait_until(done,40)
            guarded=json.loads((local/"run-state.json").read_bytes())
            assert info["stopOnRefresh"] and guarded["reason"]=="quota_refreshed"
            assert guarded["issued"]==guarded["completed"]==proxy.log.count("claim")==3
            assert not json.loads(samples.read_text())
            assert not scalar(db,"SELECT count(*) FROM requests WHERE ws='weekly-0'")
            assert scalar(db,"SELECT count(*) FROM results WHERE ws LIKE %s","weekly-%")==3
            print("PASS  签名包按周额度 18、18、12、13 跨区领取三次，忽略短窗口增长，第四次停领")
            # Use the signed scheduler, an independent publisher key and the real
            # 20-second idle interval. Do not special-case the application code.
            publish_key = home/"upload_ed25519"
            sp.run(["/usr/bin/ssh-keygen","-q","-t","ed25519","-N","","-f",publish_key],check=True)
            access = home/"collector.upload.json"
            assert "已签发" in admin("issue-upload","collector","--workspace","new-zone","--out",
                                    str(access),key=devices.pubfile(publish_key.with_suffix(".pub")))
            assert "仅上传" in admin("list")
            run(worker,"start","--workspace","new-zone","--workers","1","--current-only","--follow")
            info=json.loads((local/"scheduler.json").read_bytes())
            pid=info["pid"]
            assert info["follow"] and info["currentOnly"]
            def listening(completed):
                state=json.loads((local/"run-state.json").read_bytes())
                return state["pid"]==pid and state["phase"]=="listening" and state["completed"]==completed
            def push_mac(ws, *, denied=False):
                # Run the delivered CLI with an isolated HOME. Redirect only the
                # test sshd's permitted API port, leaving the app's tunnel intact.
                entry = f"import sys; sys.path.insert(0,{str(ROOT/'uploader')!r}); import push; push.PORT={port}; push.main()"
                p = sp.run([sys.executable,"-E","-s","-B","-c",entry,ws,paper,"--mac"],
                           cwd=home,env=dict(env,PATH="/usr/bin:/bin"),
                           capture_output=True,timeout=30)
                assert b"Bearer " not in p.stderr+p.stdout
                if denied:
                    assert p.returncode!=0 and b"403" in p.stderr
                    return
                assert p.returncode==0, p.stderr[:250]
                return json.loads(p.stdout)
            try:
                wait_until(lambda:listening(0),12)
                paper=home/"paper.jsonl"
                paper.write_bytes(check.dump(dict(id="example",title="Sample",article_type=None,
                                                 abstract="Synthetic sample only.",keywords=[])))
                assert "允许上传" in admin("list")
                assert "已暂停上传" in admin("set-upload","qa-mac","off")
                assert "上传已暂停" in admin("list")
                push_mac("new-zone",denied=True)
                assert next(r for r in json.loads(portal("status","new-zone"))
                            if r["name"]=="new-zone")["device"]=="qa-mac"
                assert "已允许上传" in admin("set-upload","qa-mac","on")
                proxy.drop.add("blocks")
                uploaded=push_mac("new-zone")
                assert uploaded["batch"]=="002" and push_mac("new-zone")==uploaded
                paper.write_bytes(check.dump(dict(id="another",title="Second sample",article_type=None,
                                                 abstract="Another synthetic sample.",keywords=[])))
                with patch.object(push,"PORT",port):
                    receipt=push.push("new-zone",paper,access=access,key=publish_key)
                assert receipt["batch"]=="003"
                wait_until(lambda:listening(2),45)
                assert scalar(db,"SELECT count(*) FROM results WHERE ws='new-zone'")==3
                assert [p.read_bytes() for p in files]==preserved
            finally:
                run(worker,"stop")
                wait_until(done,12)
            assert "已撤销上传权限" in admin("revoke","collector")
            assert "collector" not in admin("list")
            print("PASS  签名包等待时使用原 Mac 和仅上传机器各追加一块，原进程接续，单独暂停上传不影响标注")
            assert push_mac("2031")["created_workspace"]
            # The direct credentials differ. For each workspace the correct
            # one must be selected, including the non-default second entry.
            for name in names:
                assert push_mac(name)["batch"]=="004"
            assert scalar(db,"SELECT count(*) FROM ingest_blocks WHERE sender='device:qa-mac'")==4
            assert [p.read_bytes() for p in files]==preserved
            print("PASS  --mac 复用原设备逐区凭证和 SSH 私钥，创建共享区，未改写接入文件")
            def watch(action,*args):
                payload=json.loads(portal(action,*args,module="import_papers"))
                assert not payload.get("error"),payload.get("error")
                return payload
            folder_scope=watch("status")["scope"]
            inbox=home/"folder"
            inbox.mkdir(mode=0o700)
            input_file=inbox/"papers.json"
            def scan(*inputs):
                input_file.write_bytes(check.dump([dict(id=i,title="T",abstract="Sample",article_type="unknown",
                                                   extra=1) for i in inputs]))
                return watch("scan","--workspace","2032","--scope",folder_scope,
                             "--folder",inbox,"--session",uuid.uuid4().hex)
            first=scan(*range(500))
            assert first["stats"]["sent"]==300 and first["queues"]["2032"]["manual"]==200
            tail,=inbox.glob("待上传-*.json")
            assert input_file.exists() and len(json.loads(tail.read_bytes()))==200
            journal=inbox/"Journal"/"2026"
            journal.mkdir(parents=True)
            nested=journal/"papers.json"
            nested.write_bytes(check.dump([dict(id=i,title="T",abstract="Sample") for i in range(550,600)]))
            combined=scan(*range(550))
            assert not combined["queues"] and combined["stats"]["sent"]==300
            assert not combined["visible"]["warning"]
            assert nested.exists() and input_file.exists() and journal.is_dir()
            assert len(json.loads(input_file.read_bytes()))==550 and len(json.loads(nested.read_bytes()))==50
            assert not tail.exists() and not list(inbox.glob("待上传-*.json"))
            assert scan(600,601)["queues"]["2032"]["manual"]==2
            ticket=watch("status")["queues"]["2032"]["ticket"]
            final=watch("flush","--workspace","2032","--scope",folder_scope,
                        "--session",uuid.uuid4().hex,"--ticket",ticket)
            assert not final["queues"] and list(inbox.glob("*.json"))==[input_file]
            nested.write_bytes(check.dump([dict(id=i,title="T",abstract="Sample") for i in range(702,902)]))
            assert not scan(*range(602,702))["queues"]
            assert db.execute("SELECT nrows FROM ingest_blocks WHERE ws='2032' ORDER BY first_row").fetchall()==[(300,),(300,),(2,),(300,)]
            assert scalar(db,"SELECT ids FROM batches WHERE ws='2032' AND batch='004'")==list(range(602,902))
            assert [p.read_bytes() for p in files]==preserved
            print("PASS  签名包经本机专用 SSH 套接字上传，合并嵌套同名文件，保留手动尾块并独立追加，设备配置不变")
            assert "已移除" in admin("revoke","qa-mac")
            assert "qa-mac" not in admin("list")
            # Use the executable entry point here to check the user-facing denial.
            run(scripts/"portal.py","status",names[0],expected=1)
            verify(app,archive)
            print("PASS  包内真实后台调度、领取和提交回执丢失、当前区范围、指定块数跨区、清理、撤销和签名复核")
        finally:
            run(scripts/"portal.py","disconnect")


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("archive",type=Path)
    p.add_argument("--upgrade-from",type=Path)
    args=p.parse_args()
    with cluster() as (sock,db),local_api(sock,uploads=True) as (port,proxy), \
            check.fixture(db,3,width=500),check.fixture(db,3,width=500), \
            tempfile.TemporaryDirectory(prefix=".ai4s-qa-",dir=Path.home()) as td:
        db.execute("""UPDATE tasks SET t=t||jsonb_build_object(
            'status','error','claim',repeat('b',32),'started',1,'ended',2,'failures',2,'device','test-0')
            WHERE batch='003'""")
        db.execute("UPDATE workspaces SET synthetic=false WHERE revision='test'")
        db.commit()
        try:
            test(db,port,proxy,Path(td),args.archive.resolve(),args.upgrade_from and args.upgrade_from.resolve())
        finally:
            db.execute("UPDATE workspaces SET synthetic=true WHERE revision='test'")
            db.commit()
