"""Exercise genuine SSH, temporary PostgreSQL, private files and a fake model on loopback only."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess as sp
import tempfile
import time

from database import Client, check, cluster, local_api, scalar
import devices


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def sshd(root, port, api_port, keyfile):
    exe = shutil.which("sshd") or "/usr/sbin/sshd"
    key = root / "test_host"
    cfg = root / "test_sshd_config"
    sp.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    user = pwd.getpwuid(os.getuid()).pw_name
    cfg.write_text(f"""HostKey {key}
ListenAddress 127.0.0.1
Port {port}
PidFile {root}/sshd.pid
AuthorizedKeysFile {keyfile}
AllowUsers {user}
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowTcpForwarding local
AllowStreamLocalForwarding no
MaxSessions 0
PermitOpen 127.0.0.1:{api_port}
UsePAM no
LogLevel ERROR
""")
    proc = sp.Popen([exe, "-D", "-e", "-f", cfg], stdin=sp.DEVNULL, stderr=sp.PIPE)
    try:
        for _ in range(150):
            if proc.poll() is not None:
                raise RuntimeError(proc.stderr.read().decode())
            if (root/"sshd.pid").exists():
                break
            time.sleep(.025)
        yield dict(host="127.0.0.1", port=port, user=user, host_key=devices.pubfile(key.with_suffix(".pub")))
    finally:
        proc.terminate()
        log = proc.communicate(timeout=8)[1].decode()
        if log.strip():
            print("test sshd:",log[:600])


def test(db, api_port, proxy, td, name):
    root = Path(td)
    folder = root / "access"
    folder.mkdir(mode=0o700)
    mac = root / "mac"
    mac.mkdir()
    local_port = free_port()
    c = Client(mac, api_port, name)
    tunnel = mac/"scripts/tunnel.py"
    code = tunnel.read_text().replace('127.0.0.1:{PORT}:127.0.0.1:{PORT}',
                                      f'127.0.0.1:{local_port}:127.0.0.1:{{PORT}}')
    # Local daemon listens on a distinct random port. Keep both ACL layers pinned to that port.
    if os.environ.get("AI4S_SSH_TEST_DEBUG"):
        code = code.replace('"/usr/bin/ssh", *options', '"/usr/bin/ssh", "-vv", *options')
        code = code.replace('stderr=subprocess.DEVNULL', 'stderr=None')
    tunnel.write_text(code)
    devices.PREFIX = devices.PREFIX.replace(":18080", ":"+str(api_port))
    accessfile = folder/"authorized_keys"
    tokenfile = root/"test.device.json"
    device = "mac-test"
    def sql(stmt):
        value = db.execute(stmt).fetchone()[0]
        db.commit()
        return value
    assert devices.enabled(sql) == [name]
    pub = json.loads(c.call("portal", "public-key"))["key"]
    assert json.loads(c.call("portal", "public-key"))["key"] == pub
    assert not (c.local/"device_ed25519").stat().st_mode & 0o077
    assert not list(c.local.glob("database*"))
    with sshd(root, free_port(), api_port, accessfile) as config:
        with devices.registry(folder) as (keys, write):
            devices.issue(sql, config, keys, write, device, pub, [name], tokenfile)
        assert not tokenfile.stat().st_mode & 0o077
        assert devices.inventory(sql)[device] == [name]
        wrong = root / "wrong.device.json"
        info = json.loads(tokenfile.read_bytes())
        info["connection"]["client_key"] = config["host_key"]
        wrong.write_bytes(devices.dump(info))
        assert "另一台" in c.call("portal","import",str(wrong),expected=1)
        assert not (c.local/"database.json").exists()
        print("PASS per-Mac keypair, stable public key, incorrect device refused")
        c.call("portal", "import", str(tokenfile))
        try:
            views = json.loads(c.call("portal", "status", name))
            assert views[0]["device"] == device
            assert "token" not in views[0]
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",name)==0
            from http.client import HTTPConnection
            conn = HTTPConnection("127.0.0.1", local_port, timeout=5)
            conn.request("GET", "/health")
            assert json.loads(conn.getresponse().read())["ok"] is True
            conn.close()
            print("PASS one profile for both website and labeling, connection check reserves no blocks")
            stored = c.local/"database.json"
            before = stored.read_bytes()
            assert not stored.stat().st_mode & 0o077
            invalid = json.loads(before)
            invalid["workspaces"][name]["token"] = "invalid"*7
            wrong.write_bytes(devices.dump(invalid))
            msg = c.call("portal","import",str(wrong),expected=1)
            assert "未获授权" in msg and "invalid" not in msg and before==stored.read_bytes()
            c.call("portal", "disconnect")
            time.sleep(.25)
            assert json.loads(c.call("portal", "status", name))[0]["device"] == device
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",name)==0
            assert "完成 1 块" in c.run("--workers", "1", "--blocks", "1")
            print("PASS device grant, failed import preserves settings, automatic SSH reconnect, real API via private socket")
            with devices.registry(folder) as (keys, write):
                assert devices.remove(sql, device) == 1
                del keys[device]
                write()
            assert device not in devices.inventory(sql)
            assert "未获授权" in c.call("portal","status",name,expected=1)
            assert "未获授权" in c.run("--blocks", "1", expected=2)
            assert scalar(db, "SELECT count(*) FROM results WHERE ws=%s", name) == 1
            assert scalar(db, "SELECT count(*) FROM requests WHERE ws=%s", name) == 1
            c.call("portal", "disconnect")
            time.sleep(.25)
            assert "SSH 身份验证失败" in c.call("portal", "status", name, expected=1)
            assert "SSH 身份验证失败" in c.run("--blocks", "1", expected=2)
            assert json.loads((c.local/"run-state.json").read_bytes())["reason"]=="access"
            assert scalar(db, "SELECT count(*) FROM requests WHERE ws=%s", name) == 1
            print("PASS revoked device cannot claim via existing tunnel, new SSH login denied; history retained")
        finally:
            c.call("portal","disconnect")


if __name__ == "__main__":
    with cluster() as (socketdir, db), local_api(socketdir) as (port, proxy):
        with check.fixture(db, 2) as (name, _, _), tempfile.TemporaryDirectory(prefix=".test-ai4s-",dir=Path.home()) as td:
            db.execute("UPDATE workspaces SET synthetic=false WHERE name=%s AND revision='test'",(name,))
            db.commit()
            try:
                test(db, port, proxy, td, name)
            finally:
                db.execute("UPDATE workspaces SET synthetic=true WHERE name=%s AND revision='test'",(name,))
                db.commit()
