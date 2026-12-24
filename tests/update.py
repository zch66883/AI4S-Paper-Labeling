"""Mac-only offline update test using temporary Git repositories and a real signed app."""
import fcntl
import hashlib
import json
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"desktop"))
import build
import updater as u


def git(root, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                    *args], cwd=root, stderr=subprocess.PIPE, text=True).strip()


def change(repo, path, content):
    dest = repo/path
    dest.parent.mkdir(exist_ok=True,parents=True)
    dest.write_text(content)
    git(repo,"add",path)
    git(repo,"commit","-qm",path)


def fails(expected, operation):
    try:
        operation()
    except u.UpdateError as exc:
        assert expected in str(exc), str(exc)
    else:
        raise AssertionError("Expected refusal: "+expected)


def test(wd, zip_path):
    src, root = wd/"source", wd/"clone with space"
    src.mkdir()
    git(src,"init","-q","-b","main")
    change(src,"config.json","{}")
    change(src,"scripts/run.py","old")
    change(src,"rules/rule.md","old")
    change(src,"desktop/version.json",'{"version":"1.2.1","build":4}')
    change(src,".gitignore",".local/\n/AI4S 论文标注.app/\n")
    change(src,"data/2026/001.jsonl","sample")
    git(src,"config","uploadpack.allowFilter","true")
    git(wd,"clone","-q","--filter=blob:none","--sparse","--no-tags",src.as_uri(),str(root))
    git(root,"sparse-checkout","set","--no-cone","/*","!/*/","/scripts/","/rules/","/desktop/")
    app = root/u.BUNDLE
    (app/"Contents").mkdir(parents=True)
    info = {"CFBundleIdentifier":u.IDENTIFIER, "CFBundleExecutable":"PaperLabeler",
            "CFBundleShortVersionString":"1.2.1"}
    (app/"Contents/Info.plist").write_bytes(plistlib.dumps(info))
    (root/".local").mkdir()
    (root/".local/settings").write_text("keep")
    old = git(root,"rev-parse","HEAD")
    change(src,"scripts/run.py","updated")
    change(src,"desktop/version.json",(ROOT/"desktop/version.json").read_text())
    change(src,"rules/rule.md","new")
    version = build.VERSION["version"]
    data = zip_path.read_bytes()
    blob = {"name":u.ASSET, "state":"uploaded","digest":"sha256:"+hashlib.sha256(data).hexdigest()}
    release = {"tag_name":"v"+version,"draft":False,"prerelease":False,"assets":[blob],"body":"- 测试升级"}
    fetched=[]
    def request(url, limit=None):
        if url==u.API+"/releases/latest":
            return json.dumps(release).encode()
        if url==u.API+"/git/trees/main":
            files=u.components(src,"HEAD")
            return json.dumps({"tree":[{"path":k,"sha":v} for k,v in files.items()]}).encode()
        assert url==u.WEB+"/releases/download/v"+version+"/"+u.ASSET
        fetched.append(url)
        return data
    assert u.version("1.10.0")>u.version("1.9.9")
    fails("发布仓库",lambda:u.check(root,app))
    with patch.object(u,"ORIGINS",{src.as_uri()}), patch.object(u,"request",request):
        plan=u.check(root,app)
        assert plan["app"] and plan["project"] and not fetched
        assert u.app_version(app)=="1.2.1" and git(root,"rev-parse","HEAD")==old
        print("PASS  只检查元数据，不下载应用，不改本地版本或工作树",flush=True)
        def install():
            return u.install(root,app,plan["ticket"])
        with (root/".local/scheduler.lock").open("ab") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            fails("正在标注",install)
        path=root/"scripts/run.py"
        path.write_text("user edit")
        fails("未提交",install)
        assert path.read_text()=="user edit" and not fetched
        path.write_text("old")
        change(src,"rules/rule.md","newer")
        fails("已变化",install)
        plan=u.check(root,app)
        data+=b"corrupt"
        fails("校验失败",install)
        data=data[:-7]
        assert git(root,"rev-parse","HEAD")==old and u.app_version(app)=="1.2.1"
        print("PASS  任务互斥、保留本地改动、确认期间版本变化、拒绝校验不符的安装包",flush=True)
        original=u.git
        def fail_merge(folder,*args,**opts):
            if args[0]=="merge":
                assert u.app_version(app)==version
                raise u.UpdateError("测试文件冲突")
            return original(folder,*args,**opts)
        with patch.object(u,"git",fail_merge):
            fails("文件冲突",install)
        assert git(root,"rev-parse","HEAD")==old and u.app_version(app)=="1.2.1"
        # An untracked file must survive even when sparse checkout would overwrite it.
        conflict=root/"rules/new.md"
        change(src,"rules/new.md","incoming")
        conflict.write_text("my local notes")
        plan=u.check(root,app)
        fails("rules/new.md",install)
        assert conflict.read_text()=="my local notes" and path.read_text()=="old"
        assert git(root,"rev-parse","HEAD")==old and u.app_version(app)=="1.2.1"
        conflict.unlink()
        change(src,"rules/private/extra.md","new")
        plan=u.check(root,app)
        link=root/"rules/private"
        link.symlink_to(wd,target_is_directory=True)
        fails("rules/private",install)
        assert link.is_symlink() and not (wd/"extra.md").exists()
        link.unlink()
        assert install()["restart"]
        assert conflict.read_text()=="incoming"
        assert u.app_version(app)==version and path.read_text()=="updated"
        assert (root/"rules/rule.md").read_text()=="newer" and not (root/"data").exists()
        assert (root/".local/settings").read_text()=="keep"
        assert (app/"Contents/Resources/updater.py").read_bytes()==(ROOT/"desktop/updater.py").read_bytes()
        assert not git(root,"status","--porcelain")
        print("PASS  同名文件和链接冲突、合并失败还原应用、联合升级、保留设置和稀疏检出",flush=True)
        change(src,"monitor/progress.json","{}")
        plan=u.check(root,app)
        assert not plan["app"] and not plan["project"]
        change(src,"rules/extra.md","extra")
        plan=u.check(root,app)
        assert plan["project"] and not plan["app"]
        n=len(fetched)
        assert not install()["restart"] and len(fetched)==n
        assert (root/"rules/extra.md").is_file()
        change(root,"scripts/run.py","local commit")
        change(src,"scripts/run.py","remote commit")
        plan=u.check(root,app)
        fails("分歧",install)
        assert path.read_text()=="local commit"
        print("PASS  忽略进度提交、独立更新项目、拒绝分叉历史",flush=True)


if __name__=="__main__":
    if subprocess.call([sys.executable, "-B", str(ROOT / "tests/docs.py")]):
        sys.exit("请先修正文档，再验证发布包。")
    with tempfile.TemporaryDirectory() as tmp:
        wd=Path(tmp).resolve()
        if len(sys.argv)==2:
            archive=Path(sys.argv[1])
        else:
            archive=wd/u.ASSET
            build.build(wd/u.BUNDLE)
            build.package(wd/u.BUNDLE,archive)
        test(wd,archive)
