"""Per-Mac SSH key and private API socket. Device profiles contain no shell commands."""
import base64
import errno
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import tempfile
import time

from common import LOCAL, require, save, sha

KEY = LOCAL / "device_ed25519"
SETTINGS = LOCAL / "database.json"
PORT = 18080


def public(value):
    require(isinstance(value, str) and re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", value),
            "仅接受 Ed25519 公钥。")
    blob = base64.b64decode(value.split()[1], validate=True)
    require(blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20") and len(blob) == 51,
            "无法识别公钥。")
    return value


def device_key(create=False):
    LOCAL.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (LOCAL/"device-key.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if create and not os.path.lexists(KEY):
            require(not KEY.with_suffix(".pub").exists(), "原有私钥缺失，请联系管理员重新接入。")
            proc = subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                                   "-C", "ai4s-device", "-f", str(KEY)],
                                  capture_output=True, stdin=subprocess.DEVNULL, timeout=12)
            require(not proc.returncode, "无法生成本机密钥，请检查本机目录权限。")
        require(KEY.is_file() and not KEY.is_symlink() and not KEY.stat().st_mode & 0o077,
                "请先在本机复制公钥并交给管理员。")
        p = subprocess.run(["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", str(KEY)],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=8)
        require(not p.returncode, "本机密钥读取失败。")
        return public(" ".join(p.stdout.decode().split()[:2]))


def validate_profile(profile):
    required = {"user", "host", "port", "host_key", "client_key", "device"}
    require(isinstance(profile, dict) and set(profile) == required
            and all(isinstance(profile[k], str) for k in required - {"port"})
            and re.fullmatch("[a-z_][a-z0-9_-]{0,31}", profile["user"])
            and profile["user"] != "root"
            and re.fullmatch("[A-Za-z0-9][A-Za-z0-9.-]{0,252}", profile["host"])
            and re.fullmatch("[A-Za-z0-9_-]{1,32}", profile["device"])
            and type(profile["port"]) is int and 1 <= profile["port"] <= 65535,
            "服务器接入信息有误，请联系管理员。")
    public(profile["host_key"])
    public(profile["client_key"])
    return profile


def profile():
    if not SETTINGS.exists():
        return None
    require(not SETTINGS.is_symlink() and not SETTINGS.stat().st_mode & 0o077,
            "设备凭证权限过宽，请将 database.json 权限设为 600。")
    try:
        data = json.loads(SETTINGS.read_bytes())
        require(isinstance(data, dict), "设备配置格式无效。")
        return validate_profile(data["connection"]) if "connection" in data else None
    except (ValueError, KeyError, TypeError):
        raise ValueError("接入文件损坏，请重新导入。") from None


def sockets(info):
    # Use a short path for the macOS Unix socket limit. Never share across profiles.
    suffix = sha(json.dumps(info, sort_keys=True).encode())[:16]
    base = Path.home() / ".ssh" / ("ai4s-" + suffix)
    return base.with_suffix(".ctl"), base.with_suffix(".api")


def interface_options(host):
    # Honor an explicitly selected network interface for this host. Do not import
    # unrelated user identities, commands, forwards, or host-key policy.
    if host in ("127.0.0.1", "localhost"):
        return []
    p = subprocess.run(["/usr/bin/ssh", "-G", "-T", "-o", "CanonicalizeHostname=no", host],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=6)
    for line in p.stdout.splitlines():
        if re.fullmatch(rb"bindinterface [a-zA-Z0-9._-]{1,32}", line):
            name = line.split()[1].decode("ascii")
            if name != "none":
                return ["-B", name]
    return []


class PrivateAPI(http.client.HTTPConnection):
    """Bearer tokens on managed devices never traverse a shared local TCP port."""
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        _socket_id(self.path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


class TunnelRejected(ValueError):
    """The server explicitly rejected the key or its pinned identity changed."""


def _socket_id(path):
    try:
        item = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISSOCK(item.st_mode) and item.st_uid == os.getuid(),
            "项目 SSH 路径被其他文件占用，未改动。请核对连接设置。")
    return item.st_dev, item.st_ino


def _clear_refused(path):
    """Only unlink the very same private socket that refused a local connection."""
    before = _socket_id(path)
    if before is None:
        return True
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        code = probe.connect_ex(str(path))
    if code == errno.ENOENT:
        return _socket_id(path) is None
    if code != errno.ECONNREFUSED or _socket_id(path) != before:
        return False
    path.unlink()
    return True


def _healthy(api):
    """Probe only the private channel without credentials. HTTP errors mean SSH works."""
    if _socket_id(api) is None:
        return False
    conn = PrivateAPI(api, 3)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        require(response.status == 200, "SSH 已连接，标注服务健康检查失败。请稍后重试。")
        require(json.loads(response.read(1024)) == {"ok": True},
                "SSH 已连接，标注服务健康检查响应异常。")
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _listener(port):
    """Only consider the single IPv4 loopback listener, never an arbitrary ssh PID."""
    p = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", f"-iTCP@127.0.0.1:{port}",
                        "-sTCP:LISTEN", "-Fp"], capture_output=True, timeout=3)
    if p.returncode:
        return None
    ids = re.findall(rb"^p([0-9]+)$", p.stdout, re.M)
    return int(ids[0]) if len(ids) == 1 else None


def _retire_orphan(port, control, expected):
    # A 2.2 master started beside an old .ctl can lose multiplexing entirely.
    # Match UID, executable, exact pinned options, both forwards and target twice.
    if not Path("/usr/sbin/lsof").is_file():
        return
    pid = _listener(port)
    if not pid or pid <= 1:
        return
    for _ in range(2):
        row = subprocess.run(["/bin/ps", "-ww", "-o", "uid=,command=", "-p", str(pid)],
                             capture_output=True, timeout=3, text=True).stdout.strip().split(None, 1)
        if (len(row) != 2 or row[0] != str(os.getuid()) or row[1] not in expected
                or _listener(port) != pid or _socket_id(control) is not None):
            return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(10):
        time.sleep(.1)
        if _listener(port) != pid:
            return
    raise ValueError("本机旧 SSH 转发尚未退出，请稍后重新连接。")


def open_tunnel(info, close=False):
    validate_profile(info)
    require(info["client_key"] == device_key(), "接入文件属于另一台 Mac，请发送本机公钥重新申请。")
    control, api = sockets(info)
    control.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = control.parent.lstat()
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
            and not directory.st_mode & 0o022, "请检查本机 SSH 目录的所有者和写入权限。")
    known = LOCAL / ("host-" + sha(info["host_key"].encode())[:16])
    # -F ignores unrelated local SSH configuration. Host keys come only from the approved file.
    options = ["-F", "/dev/null", "-S", str(control), "-i", str(KEY), "-p", str(info["port"]),
               "-l", info["user"], "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "HostKeyAlias=ai4s-server", "-o", "GlobalKnownHostsFile=/dev/null",
               "-o", "UserKnownHostsFile=" + known.name, "-o", "IdentitiesOnly=yes",
               "-o", "IdentityAgent=none", "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no",
               "-o", "ConnectTimeout=8", "-o", "ConnectionAttempts=1"]

    def run(*flags):
        # ssh -f may keep a pipe open. Collect only the immediate failure privately.
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.run(["/usr/bin/ssh", *options, *flags, info["host"]], cwd=LOCAL,
                                  env=dict(os.environ, LC_ALL="C"), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=errors, timeout=15 if "-M" in flags else 4)
            if proc.returncode and "-M" in flags:
                errors.seek(0)
                message = errors.read(8192).lower()
                if b"permission denied" in message or b"host key verification failed" in message:
                    raise TunnelRejected("SSH 身份验证失败，请联系管理员核对设备授权和服务器公钥。")
                if b"address already in use" in message:
                    raise ValueError("本机转发端口或路径被占用，未关闭其他进程。请核对 18080 端口。")
            return proc.returncode == 0

    def stop_master():
        require(run("-O", "exit"), "无法关闭本项目 SSH 连接，请稍后重试。")
        for _ in range(30):
            if _socket_id(control) is None and _socket_id(api) is None:
                break
            time.sleep(.05)

    with (LOCAL / "tunnel.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _socket_id(api)
        if _socket_id(control) and run("-O", "check"):
            if not close:
                if _healthy(api):
                    return False
                time.sleep(.3)
                if _healthy(api):
                    return False
            stop_master()
        require(_clear_refused(control), "本机 SSH 控制连接无响应，已保留现有连接。")
        if close:
            _clear_refused(api)
            return False
        save(known, ("ai4s-server " + info["host_key"] + "\n").encode())
        master = [*interface_options(info["host"]), "-M", "-N", "-f", "-o", "ExitOnForwardFailure=yes",
                  "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2"]
        board = f"127.0.0.1:{PORT}:127.0.0.1:{PORT}"
        forwards = ["-L", board, "-L", f"{api}:127.0.0.1:{PORT}"]
        expected = {" ".join(["/usr/bin/ssh", *options, *master, "-o", "StreamLocalBindUnlink="+mode,
                              *forwards, info["host"]]) for mode in ("yes", "no")}
        _retire_orphan(int(board.split(":")[1]), control, expected)
        require(_clear_refused(api), "本机专用标注通道仍在使用，未改动其他连接。")
        require(run(*master, "-o", "StreamLocalBindUnlink=no", *forwards),
                "SSH 连接失败。请检查网络、设备授权或本机 18080 端口占用。")
        require(_socket_id(control) and run("-O", "check"), "SSH 控制连接未建立，请重新连接。")
        try:
            require(_healthy(api), "SSH 已启动，专用标注通道暂未连通。请稍后重试。")
        except Exception:
            # Do not strand a newly created but unusable connection after an import.
            stop_master()
            raise
        return True


def ensure_tunnel():
    info = profile()
    if info:
        open_tunnel(info)
