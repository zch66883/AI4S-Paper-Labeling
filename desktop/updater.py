"""Install official standalone macOS releases under the per-user scheduler lock."""
import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = "zch66883/AI4S-Paper-Labeling"
API = "https://api.github.com/repos/" + REPO
WEB = "https://github.com/" + REPO
ASSET = "AI4S-Paper-Labeling-macOS.zip"
BUNDLE = "AI4S 论文标注.app"
IDENTIFIER = "org.ai4s.paperlabeling.local"


class UpdateError(Exception):
    pass


def require(ok, message):
    if not ok:
        raise UpdateError(message)


def version(s):
    require(isinstance(s, str) and re.fullmatch(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", s),
            "软件版本号格式有误。")
    return tuple(map(int, s.split(".")))


def request(url, limit=1024*1024):
    # Public endpoints only. No local GitHub credentials are sent to release URLs.
    proc = subprocess.run(["/usr/bin/curl", "-q", "--fail", "--silent", "--location",
                           "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "5",
                           "--connect-timeout", "10", "--max-time", "40", "--retry", "1",
                           "--max-filesize", str(limit), "--user-agent", "AI4S-Paper-Labeling", url],
                          capture_output=True, timeout=90)
    require(proc.returncode == 0 and 0 < len(proc.stdout) <= limit,
            "无法读取 GitHub 更新，请检查网络后重试。")
    return proc.stdout


def app_version(app):
    meta = plistlib.loads((app/"Contents/Info.plist").read_bytes())
    require(meta.get("CFBundleIdentifier") == IDENTIFIER and meta.get("CFBundleExecutable") == "PaperLabeler",
            "应用标识不匹配，已停止更新。")
    value = meta["CFBundleShortVersionString"]
    version(value)
    return value


def check(root, app):
    current = app_version(app)
    release = json.loads(request(API+"/releases/latest"))
    tag = release["tag_name"]
    require(tag.startswith("v") and not release["draft"] and not release["prerelease"],
            "暂时没有可用的正式版。")
    latest = tag[1:]
    newer = version(latest) > version(current)
    require(version(latest) >= version(current), "本机版本高于 GitHub 正式版，已保留。")
    items = [x for x in release["assets"] if x["name"] == ASSET and x["state"] == "uploaded"]
    require(len(items)==1, "正式版安装包尚未发布完整。")
    digest = items[0].get("digest") or ""
    require(re.fullmatch("sha256:[0-9a-f]{64}",digest), "安装包缺少可验证的校验值。")
    plan = dict(current=current, latest=latest, app=newer, digest=digest)
    plan["ticket"] = hashlib.sha256(json.dumps(plan,sort_keys=True).encode()).hexdigest()
    bullets = [s[2:].strip() for s in (release.get("body") or "").splitlines() if s.startswith("- ")]
    plan["notes"] = "\n".join(bullets[:3])[:240] if newer else ""
    return plan


@contextlib.contextmanager
def exclusive(root):
    local = root/".local"
    local.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (local/"scheduler.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("本机正在标注或更新，请稍后重试。") from None
        yield


def prepare_app(directory, plan):
    data = request(f"{WEB}/releases/download/v{plan['latest']}/{ASSET}", 32*1024*1024)
    require("sha256:"+hashlib.sha256(data).hexdigest()==plan["digest"],
            "安装包校验失败，已保留原版本。")
    archive = directory/"release.zip"
    archive.write_bytes(data)
    with zipfile.ZipFile(archive) as z:
        require(sum(e.file_size for e in z.infolist()) <= 128*1024*1024, "安装包大小异常。")
        for entry in z.infolist():
            path = Path(entry.filename)
            require(".local" not in path.parts and "__pycache__" not in path.parts, "安装包包含本机状态。")
            mode = entry.external_attr >> 16
            require(path.parts[:2] == (BUNDLE, "Contents") and ".." not in path.parts
                    and stat.S_ISREG(mode) and not entry.is_dir(), "安装包结构异常。")
            target = directory/path
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open("xb") as f:
                f.write(z.read(entry))
            target.chmod(0o755 if mode & 0o111 else 0o644)
    new = directory/BUNDLE
    require(app_version(new) == plan["latest"] and (new/"Contents/Resources/updater.py").is_file(),
            "安装包版本或内容不匹配。")
    resources = new / "Contents/Resources/client"
    for component in ("config.json", "scripts/worker.py", "scripts/run.py", "scripts/portal.py",
                      "scripts/tunnel.py", "scripts/resilience.py", "scripts/quota.py", "scripts/dbclient.py",
                      "scripts/monitor.py", "scripts/validate.py", "scripts/common.py",
                      "scripts/import_papers.py", "uploader/push.py", "uploader/relay.py", "uploader/inbox.py",
                      "rules/标注提示词.md", "rules/补标提示词.md"):
        require((resources/component).is_file(), "安装包缺少客户端组件。")
    config = json.loads((resources / "config.json").read_bytes())
    require(Path(config["rules"]).name == config["rules"] and (resources/"rules"/config["rules"]).is_file(),
            "安装包缺少标注词表。")
    arch = subprocess.run(["/usr/bin/lipo", "-archs", str(new / "Contents/MacOS/PaperLabeler")],
                          capture_output=True, timeout=20)
    require(arch.returncode == 0 and {b"arm64", b"x86_64"} <= set(arch.stdout.split()),
            "安装包缺少支持的处理器架构。")
    sig = subprocess.run(["/usr/bin/codesign","--verify","--strict","--all-architectures",str(new)],
                         capture_output=True, timeout=30)
    require(sig.returncode==0, "应用签名检查未通过。")
    return new


def swap(a,b):
    # macOS renamex_np(RENAME_SWAP) exchanges two sibling-volume bundles atomically.
    rename = ctypes.CDLL(None,use_errno=True).renamex_np
    rename.argtypes = [ctypes.c_char_p,ctypes.c_char_p,ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(os.fsencode(a),os.fsencode(b),2):
        raise UpdateError("请将应用移到可写的文件夹后重试。")


def install(root, app, ticket):
    # Re-read the release under lock. Automatic and interactive installs use identical checks.
    with exclusive(root):
        require(not app.is_symlink() and app.is_dir(), "请从可写文件夹打开原始应用。")
        plan = check(root, app)
        require(plan["ticket"] == ticket and plan["app"], "正式版已变化，请重新检查更新。")
        with tempfile.TemporaryDirectory(dir=app.parent, prefix=".ai4s-update-") as tmp:
            candidate = prepare_app(Path(tmp), plan)
            require(app_version(app) == plan["current"], "本机版本已变化，请重新检查。")
            swap(app, candidate)
            try:
                require(app_version(app) == plan["latest"], "安装未通过复核。")
            except BaseException:
                swap(app, candidate)
                raise
    return {"restart": True}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("action", choices=("check","install"))
    parser.add_argument("app",type=Path)
    parser.add_argument("ticket",nargs="?")
    args=parser.parse_args()
    root=Path.cwd().resolve()
    if args.action=="check":
        result=check(root,args.app)
    else:
        result=install(root,args.app,args.ticket)
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    try:
        main()
    except UpdateError as exc:
        sys.exit(str(exc))
    except subprocess.TimeoutExpired:
        sys.exit("连接超时，请检查网络后重试。")
    except (OSError,ValueError,TypeError,KeyError,AttributeError,zipfile.BadZipFile,plistlib.InvalidFileException):
        sys.exit("更新未完成，请把应用移到可写文件夹后重试。")
