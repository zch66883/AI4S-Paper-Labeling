"""Per-Mac SSH key and private API socket. Device profiles contain no shell commands."""
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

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


class TunnelRejected(ValueError):
    """The server explicitly rejected the key or its pinned identity changed."""


def open_tunnel(info, close=False):
    validate_profile(info)
    require(info["client_key"] == device_key(), "接入文件属于另一台 Mac，请发送本机公钥重新申请。")
    control, api = sockets(info)
    control.parent.mkdir(mode=0o700, exist_ok=True)
    known = LOCAL / ("host-" + sha(info["host_key"].encode())[:16])
    save(known, ("ai4s-server " + info["host_key"] + "\n").encode())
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
                                  stdout=subprocess.DEVNULL, stderr=errors, timeout=15)
            if proc.returncode and "-M" in flags:
                errors.seek(0)
                message = errors.read(8192).lower()
                if b"permission denied" in message or b"host key verification failed" in message:
                    raise TunnelRejected("SSH 身份验证失败，请联系管理员核对设备授权和服务器公钥。")
            return proc.returncode == 0
    with (LOCAL / "tunnel.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if close:
            run("-O", "exit")
            return False
        if run("-O", "check"):
            return False
        require(run(*interface_options(info["host"]), "-M", "-N", "-f", "-o", "ExitOnForwardFailure=yes",
                    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                    "-o", "StreamLocalBindUnlink=yes",
                    "-L", f"127.0.0.1:{PORT}:127.0.0.1:{PORT}", "-L", f"{api}:127.0.0.1:{PORT}"),
                "SSH 连接失败。请检查网络、设备授权或本机 18080 端口占用。")
        return True
