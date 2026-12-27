"""One pass of the Mac folder importer. The foreground app owns the timer."""
import argparse
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

from common import LOCAL, ROOT, SIZE, dump, require, save, sha
from dbclient import entries, device_entry
from tunnel import PrivateAPI, open_tunnel, profile, sockets
import validate

sys.path.insert(0, str(ROOT / "uploader"))
import push
import relay
from inbox import VisibleInbox


class Stopped(Exception):
    pass


def production():
    info = profile()
    require(info is not None, "请先在连接设置里导入本机的设备文件。")
    assigned = entries()
    device = device_entry(assigned)
    require(device is not None and device["device"] == info["device"], "本机设备身份不一致，请重新接入。")
    folder = relay.directory(LOCAL, info)

    def sender(workspace, stop):
        token = assigned.get(workspace, device)["token"]
        connected = False

        def send(path, uid, body):
            nonlocal connected
            if not connected:
                open_tunnel(info)
                connected = True
            if stop.exists():
                raise Stopped()
            try:
                return push.exchange(PrivateAPI(sockets(info)[1], 35), token, path, uid, body)
            except (OSError, http.client.HTTPException):
                connected = False
                raise
        return send
    return folder, sender


def lookup(send, ws, ids):
    """Only query IDs of residual papers. Never transmit a short paper block here."""
    body = dump(ids)
    status, raw = send("/v1/ingest/" + quote(ws, safe="") + "/known", sha(body), body)
    if status != 200:
        if not ids:
            reason = {401:"请重新核对设备凭证。", 403:"本机无权向此工作区上传。",
                      404:"标注服务器尚未启用新版导入。", 409:"工作区暂未开放。"}
            raise ValueError(f"HTTP {status} " + reason.get(status,"上传服务暂不可用。") + "原文件已保留。")
        raise ValueError(f"HTTP {status} 尾块未能核对历史 ID，已保存在本机。")
    try:
        result = json.loads(raw)
        known = result["positions"]
        if (result["workspace"] == ws and result["sha256"] == sha(body) and isinstance(known, list)
                and all(type(i) is int and 1 <= i <= len(ids) for i in known)
                and known == sorted(set(known))):
            return known
    except (ValueError, KeyError, TypeError):
        pass
    raise ValueError("无法核对历史 ID，已保留本机数据。")


def main(context=production):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("status", "scan", "resume", "flush"))
    p.add_argument("--workspace")
    p.add_argument("--folder", type=Path)
    p.add_argument("--ticket")
    p.add_argument("--scope")
    p.add_argument("--session", type=str)
    args = p.parse_args()
    os.umask(0o077)
    folder, sender = context()
    result = dict(scope=folder.name)
    if args.action != "status":
        require(args.scope == folder.name, "本机连接已变化，请重新选择监控文件夹。")
        require(args.session and len(args.session) == 32 and
                all(c in "0123456789abcdef" for c in args.session), "导入任务编号无效。")
        push.validate_workspace(args.workspace)
        require((args.action == "scan") == bool(args.folder), "请选择专用论文文件夹。")
        require((args.action == "flush") == bool(args.ticket), "请先确认要手动上传的尾块。")
        watched = args.folder.resolve() if args.folder else None
        if watched:
            require(watched.is_dir() and LOCAL.resolve() != watched and LOCAL.resolve() not in watched.parents,
                    "请选择单独保存论文的文件夹，不能选应用状态目录。")
        stop = LOCAL / ("import-" + args.session + ".stop")
        progress = LOCAL / ("import-" + args.session + ".json")
        transport = sender(args.workspace, stop)

        def update(info):
            if stop.exists():
                raise Stopped()
            save(progress, dump(info))

        def send(path, uid, body):
            if stop.exists():
                raise Stopped()
            return transport(path, uid, body)

        # The single-paper prompt is header + '[1,' + paper + ']\n'.
        limit = validate.MAX_CHARS - len(validate._header(validate._instructions(None), 1)) - 4
        require(SIZE == relay.SIZE, "分块版本不一致，请重新安装完整客户端。")
        mirror = VisibleInbox()
        try:
            # Never move real files on an old, disabled or unauthorized service.
            # No paper or identifier leaves the Mac during this preflight.
            if (watched and mirror.discover(watched, stop.exists)) or args.action != "scan":
                lookup(send, args.workspace, [])
            result["stats"] = relay.process(folder, args.workspace, [], send, watch=watched,
                ticket=args.ticket, flush=args.action == "flush", report=update,
                stop=stop.exists, limit=limit, mirror=mirror, check_ids=lambda w,ids: lookup(send,w,ids))
        except Stopped:
            result["stats"] = {"stopped": True}
        except (OSError, subprocess.SubprocessError, http.client.HTTPException):
            result["error"] = "导入未完成，请检查文件权限、磁盘空间和 SSH 连接。"
        except ValueError as exc:
            result["error"] = str(exc)[:140]
        finally:
            result["visible"] = mirror.summary()
            progress.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)
    result["queues"] = relay.list_pending(folder)
    print(json.dumps(result, ensure_ascii=False))


def run(context=production):
    try:
        main(context)
    except (OSError, subprocess.SubprocessError):
        sys.exit("无法访问本机导入队列，请检查目录权限和空间。")
    except ValueError as exc:
        sys.exit(str(exc)[:140])


if __name__ == "__main__":
    run()
