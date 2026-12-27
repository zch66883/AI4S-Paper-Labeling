"""Exercise the signed universal release, real atomic exchanges and failure rollback entirely offline."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"desktop"))
import build
import updater as u


def refuse(message,operation):
    try:
        operation()
    except u.UpdateError as exc:
        assert message in str(exc),str(exc)
    else:
        raise AssertionError("Update should have stopped: "+message)


def corrupt(archive, path, value):
    result=io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as old, zipfile.ZipFile(result,"w") as z:
        for entry in old.infolist():
            original=old.read(entry)
            z.writestr(entry,value if entry.filename.endswith(path) else original)
    return result.getvalue()


def test(wd,archive):
    blob=archive.read_bytes()
    digest="sha256:"+hashlib.sha256(blob).hexdigest()
    expected=build.VERSION["version"]
    asset={"name":u.ASSET,"state":"uploaded","digest":digest}
    metadata={"tag_name":"v"+expected,"draft":False,"prerelease":False,
              "assets":[asset],"body":"- 第一条\n- 第二条\n- 第三条\n- 第四条"}
    calls=[]
    def request(url,limit=1024**2):
        calls.append(url)
        if url==u.API+"/releases/latest":
            return json.dumps(metadata).encode()
        assert url==u.WEB+"/releases/download/v"+expected+"/"+u.ASSET
        return blob
    state=wd/"Library/Application Support/AI4S-Paper-Labeling"
    local=state/".local"
    local.mkdir(parents=True,mode=0o700)
    settings=local/"database.json"
    settings.write_bytes(b'{"workspaces":{}}')
    settings.chmod(0o600)
    (local/"device_ed25519").write_text("DO NOT REPLACE")
    root=wd/"Applications with spaces"
    root.mkdir()
    app=root/u.BUNDLE
    meta=app/"Contents/Info.plist"
    meta.parent.mkdir(parents=True)
    before=dict(CFBundleIdentifier=u.IDENTIFIER,CFBundleExecutable="PaperLabeler",
                CFBundleShortVersionString="1.3.4",CFBundleVersion="9")
    meta.write_bytes(plistlib.dumps(before))
    assert u.version("1.10.1")>u.version("1.9.99")
    with patch.object(u,"request",request):
        plan=u.check(state,app)
        assert plan["app"] and plan["latest"]==expected and plan["notes"]=="第一条\n第二条\n第三条"
        assert calls==[u.API+"/releases/latest"] and u.app_version(app)=="1.3.4"
        def install():
            return u.install(state,app,plan["ticket"])
        with (local/"scheduler.lock").open("a+b") as handle:
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
            refuse("正在标注",install)
            assert len(calls)==1
        for key in ["draft","prerelease"]:
            metadata[key]=True
            refuse("正式版",lambda:u.check(state,app))
            metadata[key]=False
        metadata["tag_name"]="v1.2.0"
        refuse("高于",lambda:u.check(state,app))
        metadata["tag_name"]="v"+expected
        asset["digest"]=""
        refuse("校验值",lambda:u.check(state,app))
        asset["digest"]="sha256:"+"a"*64
        refuse("已变化",install)
        asset["digest"]=digest
        print("PASS  仅查询正式版，排除草稿、预发布、降级及异常摘要，调度锁禁止安装")
        original=blob
        blob+=b"damaged"
        refuse("校验失败",install)
        blob=corrupt(original,"scripts/run.py",b"changed")
        asset["digest"]="sha256:"+hashlib.sha256(blob).hexdigest()
        plan=u.check(state,app)
        refuse("签名",install)
        blob=original
        asset["digest"]=digest
        plan=u.check(state,app)
        real=u.app_version
        def reject_installed(bundle):
            value=real(bundle)
            if bundle==app and value==expected:
                raise u.UpdateError("模拟安装后复核失败")
            return value
        with patch.object(u,"app_version",reject_installed):
            refuse("复核失败",install)
        assert u.app_version(app)=="1.3.4"
        assert not list(root.glob(".ai4s-update-*"))
        print("PASS  校验失败不覆盖旧应用，真实交换后复核失败可回退")
        assert install()["restart"]
        assert not u.check(state,app)["app"]
        assert u.app_version(app)==expected
        assert plistlib.loads(meta.read_bytes())["CFBundleVersion"]==str(build.VERSION["build"])
        assert not (wd/".git").exists()
        assert settings.read_bytes()==b'{"workspaces":{}}' and not settings.stat().st_mode & 0o077
        assert (local/"device_ed25519").read_text()=="DO NOT REPLACE"
        res=app/"Contents/Resources"
        assert (res/"updater.py").read_bytes()==(ROOT/"desktop/updater.py").read_bytes()
        actual={f.relative_to(res/"client").as_posix() for f in (res/"client").rglob("*") if f.is_file()}
        wanted={"config.json"} | {"scripts/"+x+".py" for x in build.SCRIPTS} | {"rules/"+x for x in build.RULES}
        wanted |= {"uploader/"+x+".py" for x in build.UPLOADER}
        assert actual==wanted
        for path in actual:
            assert (res/"client"/path).read_bytes()==(ROOT/path).read_bytes(),path
        with zipfile.ZipFile(archive) as z:
            contents={n.split("/Contents/")[1] for n in z.namelist()}
            assert contents=={"Resources/client/"+x for x in wanted} | {"Resources/updater.py","Resources/AppIcon.icns",
                "Info.plist", "_CodeSignature/CodeResources", "MacOS/PaperLabeler"}
        env=dict(HOME=str(wd),PATH="/usr/bin:/bin",LANG="en_US.UTF-8")
        scripts=res/"client/scripts"
        status=subprocess.check_output([sys.executable,"-B","-E","-s",scripts/"worker.py","status"],env=env)
        assert "暂无运行记录" in status.decode() or "未启动" in status.decode()
        check=subprocess.run([sys.executable,"-B","-E","-s",scripts/"portal.py","status"],env=env,capture_output=True)
        assert check.returncode==1 and "接入文件" in check.stderr.decode()
        subprocess.run(["/usr/bin/codesign","--verify","--strict","--all-architectures",app],check=True)
        print("PASS  双架构签名包升级、设置与设备密钥保留、包内脚本无仓库可运行、再次检查为最新")
        print("SHA-256",digest[7:])


if __name__=="__main__":
    subprocess.run([sys.executable,"-B",ROOT/"tests/docs.py"],check=True)
    with tempfile.TemporaryDirectory() as tmp:
        wd=Path(tmp)
        if len(sys.argv)==2:
            archive=Path(sys.argv[1]).resolve()
        else:
            archive=wd/u.ASSET
            build.build(wd/u.BUNDLE)
            build.package(wd/u.BUNDLE,archive)
        test(wd,archive)
