"""Desktop connection tools. Checks and imports never reserve work."""
import argparse
import fcntl
import json
from pathlib import Path
import subprocess
import sys

from common import BUNDLED, LOCAL, dump, require, save, workspace
from tunnel import device_key, open_tunnel, profile, validate_profile
from dbclient import Database, SETTINGS, additional, entries, listing, parse_entry, progress_counts


def import_device(source):
    """Validate every supplied credential over the tunnel before replacing local settings."""
    require(source.is_file() and not source.is_symlink() and source.stat().st_size <= 65536,
            "请选择管理员发放的 JSON 文件。")
    try:
        data = json.loads(source.read_bytes())
        incoming = data["workspaces"]
    except (KeyError, TypeError, ValueError):
        raise ValueError("无法识别设备凭证文件。") from None
    require(isinstance(incoming, dict), "接入文件没有工作区信息。")
    info = validate_profile(data["connection"]) if "connection" in data else None
    require(not BUNDLED or info, "请选择管理员为此 Mac 签发的接入文件。")
    require(incoming, "接入文件中没有可标注的工作区。")
    for name, entry in incoming.items():
        workspace(name)
        parse_entry(entry)
        require(not info or entry["device"] == info["device"], "工作区与设备代号不符。")
    LOCAL.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (LOCAL / "scheduler.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("本机有任务或正在更新，请在空闲时导入凭证。") from None
        opened = False
        try:
            if info:
                opened = open_tunnel(info)
                new = {"connection": info, "workspaces": incoming}
            else:
                require(not profile(), "请使用管理员为本机签发的完整接入文件。")
                current = entries() if SETTINGS.exists() else {}
                current.update(incoming)
                new = {"workspaces": current}
            for name, entry in incoming.items():
                Database(name, entry=entry, connection=info).snapshot(timeout=6)
            save(SETTINGS, dump(new))
        except BaseException:
            if opened:
                open_tunnel(info, close=True)
            raise
    return {"imported": list(incoming)}


def status(selected=None):
    if not SETTINGS.exists():
        raise ValueError("请先导入管理员发放的接入文件。")
    assigned = entries()
    require(assigned, "请先导入管理员发放的接入文件。")
    info = profile()
    if info:
        open_tunnel(info)
    assigned.update(additional(assigned, optional=True))
    spaces = [s for s in listing() if s["name"] in assigned and not s.get("issue")]
    require(spaces, "服务器没有开放此设备对应的工作区。")
    target = next((s for s in spaces if s["name"] == selected), spaces[0])
    # The UI reports Connected only after authenticating. Checking never reserves a block.
    client = Database(target["name"], entry=assigned[target["name"]])
    snapshot = client.snapshot(timeout=6)
    # A block can finish between dashboard refreshes. Reuse this authenticated
    # read, so a just-drained workspace doesn't display the earlier pending count.
    if "additions" in snapshot:
        target.update(progress_counts(snapshot["tasks"].values(), snapshot["now"], "status"))
    target["device"] = client.device
    return spaces


def main():
    p = argparse.ArgumentParser(description="连接标注服务和导入设备凭证")
    p.add_argument("action", choices=["status", "connect", "disconnect", "import", "public-key"])
    p.add_argument("value", nargs="?", default="")
    args = p.parse_args()
    if args.action == "public-key":
        result = {"key": device_key(create=True)}
    elif args.action == "import":
        result = import_device(Path(args.value))
    elif args.action == "status":
        result = status(args.value)
    else:
        info = profile()
        require(info, "请先导入本机接入文件。")
        open_tunnel(info, close=args.action == "disconnect")
        result = {"ok": True}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except subprocess.TimeoutExpired:
        sys.exit("SSH 连接超时，请检查网络和主机配置。")
    except (ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, TypeError):
        sys.exit("请检查本机目录权限或服务响应。")
