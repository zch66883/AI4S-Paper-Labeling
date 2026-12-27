#!/usr/bin/env python3
"""Process a papers.json on an enrolled Mac or send one prepared JSONL block."""
import argparse
import hashlib
import http.client
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

PORT = 18080
MAX_BYTES = 4 * 1024**2


class UploadError(ValueError):
    """The caller should retain the file and inspect the error before trying again."""


class KnownIDs(UploadError):
    """The server rejected the whole proposal and identified existing positions."""
    def __init__(self, positions):
        self.positions = positions
        super().__init__("工作区已有相同 ID 的论文。")


def private(path):
    path = Path(path).expanduser().absolute()
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise UploadError("请使用本人保管、权限为 600 的接入文件和私钥。")
    return path


def device_token(data, workspace):
    """Mirror the Mac client's direct-grant selection. The service authorizes each write."""
    grants = data["workspaces"]
    device = data["connection"]["device"]
    if not (isinstance(grants, dict) and grants and re.fullmatch("[A-Za-z0-9_-]{1,32}", device)):
        raise ValueError()
    if any(not isinstance(item, dict) or set(item) != {"device", "token"}
           or item["device"] != device for item in grants.values()):
        raise ValueError()
    # For a new or automatically shared workspace the service evaluates the
    # original credential at request time. Never edit the stored device file.
    name = workspace if workspace in grants else min(grants)
    return grants[name]["token"]


def connection(access, key, workspace, *, mac=False):
    if mac:
        if access is not None or key is not None:
            raise UploadError("--mac 不能和 --access 或 --key 混用。")
        folder = Path.home() / "Library/Application Support/AI4S-Paper-Labeling/.local"
        access, key = folder/"database.json", folder/"device_ed25519"
        if not access.is_file() or not key.is_file():
            raise UploadError("此用户尚未接入 Mac 标注客户端，请在已接入的原机运行。")
    if access is None or key is None:
        raise UploadError("请使用 --mac 或同时提供 --access 和 --key。")
    access, key = private(access), private(key)
    try:
        data = json.loads(access.read_bytes(), object_pairs_hook=unique_object)
        c = data["connection"]
        if "upload_token" in data:
            if mac or isinstance(data.get("workspaces"), dict):
                raise ValueError()
            token = data["upload_token"]
        else:
            token = device_token(data, workspace)
        if not (re.fullmatch("[A-Za-z0-9_-]{32,128}", token)
                and re.fullmatch("[A-Za-z0-9][A-Za-z0-9.-]{0,252}", c["host"])
                and re.fullmatch("[a-z_][a-z0-9_-]{0,31}", c["user"]) and c["user"] != "root"
                and type(c["port"]) is int and 1 <= c["port"] <= 65535
                and re.fullmatch("ssh-ed25519 [A-Za-z0-9+/]{68}", c["host_key"])):
            raise ValueError()
        pub = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        if pub.returncode or " ".join(pub.stdout.decode().split()[:2]) != c["client_key"]:
            raise UploadError("此接入文件与本机私钥不匹配。")
    except UploadError:
        raise
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise UploadError("请核对标注设备或仅上传机器的接入文件和本机密钥。") from None
    return c, token, key


def exchange(conn, token, path, upload_id, body):
    try:
        kind = "application/json" if path.endswith("/known") else "application/x-ndjson"
        conn.request("POST", path, body, {"Authorization": "Bearer " + token,
                     "Idempotency-Key": upload_id, "Content-Type": kind,
                     "Connection": "close"})
        response = conn.getresponse()
        return response.status, response.read(4096)
    finally:
        conn.close()


def send(profile, token, key, path, upload_id, body):
    # SSH -W provides a single direct-tcpip channel. No local listener, shell,
    # account password, SSH agent, remote command or persistent control socket.
    with tempfile.TemporaryDirectory(prefix="paper-upload-") as d:
        Path(d, "known_hosts").write_text("ai4s-publisher " + profile["host_key"] + "\n")
        args = ["ssh", "-F", "/dev/null", "-T", "-W", f"127.0.0.1:{PORT}",
                "-i", str(key), "-p", str(profile["port"]), "-l", profile["user"],
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
                "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlias=ai4s-publisher",
                "-o", "UpdateHostKeys=no", "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", "UserKnownHostsFile=known_hosts", "-o", "ConnectTimeout=10",
                "-o", "ForwardAgent=no", profile["host"]]
        a, b = socket.socketpair()
        with a, b, subprocess.Popen(args, cwd=d, stdin=b, stdout=b, stderr=subprocess.DEVNULL) as ssh:
            b.close()
            a.settimeout(35)
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=35)
            conn.sock = a
            try:
                return exchange(conn, token, path, upload_id, body)
            finally:
                if ssh.poll() is None:
                    ssh.terminate()
                    try:
                        ssh.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        ssh.kill()


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def text(value):
    return isinstance(value, str) and "\0" not in value and not re.search(r"[\ud800-\udfff]", value)


def validate_workspace(workspace):
    if not (isinstance(workspace, str) and workspace and len(workspace) <= 64 and workspace[0].isalnum()
            and all(c.isalnum() or c in "._-" for c in workspace)):
        raise UploadError("工作区名称无效。")


def valid_paper(row):
    return (isinstance(row, dict) and set(row)=={"id","title","article_type","abstract","keywords"}
            and ((type(row["id"]) is int or text(row["id"]))
                 and str(row["id"]).strip() and len(str(row["id"])) <= 1024)
            and text(row["title"])
            and (row["article_type"] is None or text(row["article_type"]))
            and text(row["abstract"]) and row["abstract"].strip()
            and (row["keywords"] is None or isinstance(row["keywords"],list)
                 and all(map(text, row["keywords"]))))


def prepare(workspace, filename, upload_id=None):
    """Read once. An offline check never loads access files or opens a connection."""
    validate_workspace(workspace)
    with Path(filename).open("rb") as file:
        body = file.read(MAX_BYTES + 1)
    if not body.endswith(b"\n"):
        body += b"\n"
    count = body.count(b"\n")
    if not body.strip() or len(body) > MAX_BYTES or count > 300:
        raise UploadError("请提供 1 至 300 行、不超过 4 MiB 的 JSONL 文件。")
    if b"\r" in body.replace(b"\r\n", b"\n"):
        raise UploadError("请使用 LF 或 CRLF 换行，每行一篇。")
    digest = hashlib.sha256(body).hexdigest()
    if upload_id is None:
        upload_id = digest
    if not isinstance(upload_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", upload_id):
        raise UploadError("上传编号无效。")
    for i, line in enumerate(body[:-1].split(b"\n"), 1):
        try:
            row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
            valid = valid_paper(row)
        except (ValueError,RecursionError):
            valid = False
        if not valid:
            raise UploadError(f"第 {i} 行格式无效，请核对 UTF-8、五个字段和非空摘要。")
    return body, dict(workspace=workspace, upload_id=upload_id, sha256=digest, count=count)


def push(workspace, filename, *, access=None, key=None, mac=False, upload_id=None, attempts=3):
    """Return the confirmed receipt. Retry the same immutable bytes and key only."""
    body, expected = prepare(workspace, filename, upload_id)
    c, token, key = connection(access, key, workspace, mac=mac)
    def transport(path, uid, data):
        return send(c, token, key, path, uid, data)
    return transmit(body, expected, transport, attempts)


def transmit(body, expected, transport, attempts=3, *, relay=False, manual=False):
    workspace, upload_id = expected["workspace"], expected["upload_id"]
    if type(attempts) is not int or not 1 <= attempts <= 8:
        raise UploadError("尝试次数须在 1 到 8 之间。")
    if relay and expected["count"] != 300 and not manual:
        raise UploadError("不足 300 篇，请手动上传尾块。")
    path = "/v1/ingest/" + quote(workspace, safe="") + ("/append" if relay else "/blocks")
    if relay and manual:
        path += "?manual=1"
    for i in range(attempts):
        try:
            status, raw = transport(path, upload_id, body)
        except (OSError, http.client.HTTPException):
            status, raw = 503, b""
        if status == 200:
            try:
                reply = json.loads(raw)
                if (all(reply[k] == v for k,v in expected.items()) and type(reply["count"]) is int
                        and re.fullmatch("[0-9]{3,10}", reply["batch"])
                        and type(reply["created_workspace"]) is bool):
                    return reply
            except (ValueError, KeyError, TypeError):
                pass
            raise UploadError("回执与原文件不符，请保留原文件和上传编号。")
        if status not in (408, 429) and status < 500:
            try:
                detail = json.loads(raw)["detail"]
                if relay and status == 409 and isinstance(detail, dict) and detail.get("code") == "known_ids":
                    positions = detail["positions"]
                    if (all(detail[k] == expected[k] for k in ("workspace", "upload_id", "sha256"))
                            and isinstance(positions, list) and positions
                            and all(type(n) is int and 1 <= n <= expected["count"] for n in positions)
                            and positions == sorted(set(positions))):
                        raise KnownIDs(positions)
                if not isinstance(detail, str):
                    detail = ""
            except KnownIDs:
                raise
            except (ValueError, KeyError, TypeError):
                detail = ""
            if relay:
                reason = {401:"请核对设备凭证。", 403:"本机无权向这个工作区上传。",
                          404:"标注服务器尚未启用新版导入接口。",
                          409:"工作区或回执冲突，请核对服务端状态。", 422:"请检查论文格式和长度。"}
                raise UploadError(f"HTTP {status} " + reason.get(status, "请核对服务端状态。"))
            raise UploadError(f"HTTP {status} {detail[:160]}")
        if i+1 < attempts:
            time.sleep(min(10, 2**i))
    raise UploadError("未取得回执，请检查 SSH、网络及服务状态，用原文件和相同上传编号重试。")


def main():
    p = argparse.ArgumentParser(description="在已接入的 Mac 导入 papers.json，或上传单个 JSONL 块。")
    p.add_argument("workspace")
    p.add_argument("filename", type=Path, nargs="?")
    p.add_argument("--check", action="store_true", help="只在本地检查基本格式，无需接入文件，不联网")
    p.add_argument("--mac", action="store_true", help="只读使用当前 Mac 已接入的标注设备配置和原密钥")
    p.add_argument("--access", type=Path, help="本机已有的 .device.json、database.json 或 .upload.json")
    p.add_argument("--key", type=Path, help="与接入文件配对的本机 SSH 私钥路径")
    p.add_argument("--upload-id", help="同一工作区内稳定的上传编号，默认取文件 SHA-256")
    p.add_argument("--attempts", type=int, default=3)
    p.add_argument("--from-ssh", metavar="HOST", help="用本机已有的 SSH 别名只读下载远端 JSON 文件")
    p.add_argument("--flush", action="store_true", help="手动发送本工作区不足 300 篇的尾块")
    p.add_argument("--pending", action="store_true", help="只查看此 Mac 上工作区的待上传数量")
    args = p.parse_args()
    if (args.filename is None or args.filename.suffix.lower() == ".json"
            or args.from_ssh or args.flush or args.pending):
        import relay
        print(json.dumps(relay.cli(args), ensure_ascii=False))
        return
    if args.check:
        _, info = prepare(args.workspace, args.filename, args.upload_id)
        print(json.dumps(dict(checked_locally=True, **info),ensure_ascii=False))
        return
    print(json.dumps(push(args.workspace, args.filename, access=args.access, key=args.key, mac=args.mac,
                          upload_id=args.upload_id, attempts=args.attempts), ensure_ascii=False))


if __name__ == "__main__":
    sys.modules["push"] = sys.modules[__name__]
    try:
        main()
    except UploadError as exc:
        sys.exit(str(exc))
    except OSError:
        sys.exit("无法读取文件或保存待上传数据，请检查路径、权限和剩余空间。")
