"""Manual macOS updater bundled in the app. No model calls, remote writes or background polling."""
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
PROJECT = ("desktop", "scripts", "rules", "config.json")
ORIGINS = {WEB, WEB + ".git", f"git@github.com:{REPO}.git", f"ssh://git@github.com/{REPO}.git"}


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
            "暂时无法从 GitHub 读取更新。请检查网络，稍后再试。")
    return proc.stdout


def git(root, *args, timeout=30):
    env = {k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    proc = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=root, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    require(proc.returncode == 0, {
        "fetch": "未能下载项目更新，请检查 GitHub 连接和仓库权限。",
        "merge-base": "本地提交与发布仓库有分歧，已停止更新。请先处理本地提交。",
        "merge": "项目无法快进更新。请检查文件冲突和目录权限。",
        "symbolic-ref": "请先将项目切换到 main 分支。"
    }.get(args[0], "无法读取项目，请确认选择了完整的 Git 项目目录。"))
    return os.fsdecode(proc.stdout) if "-z" in args else proc.stdout.decode().strip()


def repository(root):
    require(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root,
            "请选择项目根目录。")
    require(git(root, "remote", "get-url", "--all", "origin") in ORIGINS,
            "该项目的 origin 与发布仓库不一致，无法自动更新。")


def clean(root):
    repository(root)
    require(git(root, "symbolic-ref", "--short", "HEAD") == "main", "请先切换到 main 分支。")
    require(not git(root, "status", "--porcelain", "--untracked-files=no"),
            "项目有未提交的修改。请先保存或处理这些修改，再重新检查更新。")
    gitdir = Path(git(root, "rev-parse", "--absolute-git-dir"))
    require(not any((gitdir/p).exists() for p in ("MERGE_HEAD","CHERRY_PICK_HEAD","rebase-merge","rebase-apply")),
            "项目正在合并或变基，请完成后重试。")
    return git(root, "rev-parse", "HEAD")


def check_new_paths(root, head, tip):
    # A sparse checkout can silently replace untracked files even with --no-overwrite-ignore.
    added = git(root,"diff","--no-renames","--diff-filter=A","--name-only","-z",head,tip,"--")
    for name in added.split("\0"):
        if not name:
            continue
        path = root/name
        require(not os.path.lexists(path), f"本机已有同名文件或目录 {name}，请先处理后再更新。")
        for folder in path.parents:
            if folder == root:
                break
            require(not folder.is_symlink() and (not folder.exists() or folder.is_dir()),
                    f"本机路径 {folder.relative_to(root)} 与新文件冲突，已停止更新。")


def components(root, rev):
    result = {}
    for row in git(root, "ls-tree", rev, "--", *PROJECT).splitlines():
        meta, name = row.split("\t", 1)
        result[name] = meta.split()[-1]
    return result


def app_version(app):
    meta = plistlib.loads((app/"Contents/Info.plist").read_bytes())
    require(meta.get("CFBundleIdentifier") == IDENTIFIER and meta.get("CFBundleExecutable") == "PaperLabeler",
            "应用标识不匹配，已停止更新。")
    value = meta["CFBundleShortVersionString"]
    version(value)
    return value


def check(root, app):
    repository(root)
    current = app_version(app)
    release = json.loads(request(API+"/releases/latest"))
    tag = release["tag_name"]
    require(tag.startswith("v") and not release["draft"] and not release["prerelease"],
            "暂时没有可用的正式版。")
    latest = tag[1:]
    newer = version(latest) > version(current)
    require(version(latest) >= version(current), "本机版本高于 GitHub 当前正式版，无需降级。")
    items = [x for x in release["assets"] if x["name"] == ASSET and x["state"] == "uploaded"]
    require(len(items)==1, "正式版安装包尚未发布完整。")
    digest = items[0].get("digest") or ""
    require(re.fullmatch("sha256:[0-9a-f]{64}",digest), "安装包缺少可验证的校验值。")
    tree = json.loads(request(API+"/git/trees/main"))
    remote = {i["path"]:i["sha"] for i in tree["tree"] if i["path"] in PROJECT}
    require(not tree.get("truncated") and set(remote)==set(PROJECT), "线上项目目录不完整。")
    project = components(root, "HEAD") != remote
    # Ignore commits that only change claims, results, data or dashboard progress.
    plan = dict(current=current, latest=latest, app=newer, project=project, files=remote, digest=digest)
    plan["ticket"] = hashlib.sha256(json.dumps(plan,sort_keys=True).encode()).hexdigest()
    bullets = [s[2:].strip() for s in (release.get("body") or "").splitlines() if s.startswith("- ")]
    plan["notes"] = "\n".join(bullets[:3])[:240] if newer else ""
    return plan


@contextlib.contextmanager
def exclusive(root):
    local = root/".local"
    local.mkdir(mode=0o700, exist_ok=True)
    with (local/"scheduler.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("本机正在标注或更新，请等任务结束后重试。") from None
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
        raise UpdateError("无法替换应用，请将应用移至本机可写的文件夹后重试。")


def install(root, app, ticket):
    with exclusive(root):
        head = clean(root)
        plan = check(root, app)
        require(plan["ticket"]==ticket and (plan["app"] or plan["project"]),
                "版本或项目已变化，请重新检查更新。")
        if plan["project"]:
            git(root, "fetch", "--no-tags", "--no-recurse-submodules", "origin",
                "refs/heads/main:refs/remotes/origin/main", timeout=180)
            tip = git(root, "rev-parse", "refs/remotes/origin/main")
            git(root, "merge-base", "--is-ancestor", head, tip)
            require(components(root,tip)==plan["files"], "检查后项目已变更，请重新检查更新。")
            check_new_paths(root,head,tip)
        else:
            tip = head
        target = json.loads(git(root, "show", tip+":desktop/version.json"))
        require(target["version"]==plan["latest"], "项目与安装包版本暂不一致，请稍后再试。")
        require(not app.is_symlink() and app.is_dir(), "请选择原始应用进行更新。")
        # Stage on the same volume. Never discard, stash or reset local changes.
        parent = app.parent if plan["app"] else root/".local"
        with tempfile.TemporaryDirectory(dir=parent,prefix=".ai4s-update-") as tmp:
            candidate = prepare_app(Path(tmp),plan) if plan["app"] else None
            require(clean(root)==head and app_version(app)==plan["current"], "本地状态已变化，请重新检查。")
            if plan["project"]:
                check_new_paths(root,head,tip)
            if candidate:
                swap(app,candidate)
            try:
                if plan["project"]:
                    git(root, "merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", tip, timeout=180)
            except BaseException:
                if candidate:
                    swap(app,candidate)
                raise
    return {"restart":plan["app"]}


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
        sys.exit("检查或下载更新超时，请检查网络后重试。")
    except (OSError,ValueError,TypeError,KeyError,AttributeError,zipfile.BadZipFile,plistlib.InvalidFileException):
        sys.exit("更新未完成，请检查项目、安装包和目录权限。")
