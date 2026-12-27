"""Exercise genuine SSH, temporary PostgreSQL, private files and a fake model on loopback only."""
from concurrent.futures import ThreadPoolExecutor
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
from recovery import state, wait_until
import devices


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def sshd(root, port, api_port, keyfile, *, read_files=False):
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
AllowTcpForwarding {"no" if read_files else "local"}
AllowStreamLocalForwarding no
MaxSessions {1 if read_files else 0}
{"Subsystem sftp internal-sftp -R" if read_files else ""}
{"ForceCommand internal-sftp -R" if read_files else ""}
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


def stale(path):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        sock.listen()
    assert path.is_socket()


def interrupted_submission(c, db, name, proxy):
    # Lose both endpoints during a real reservation. No GUI call repairs this one.
    ctl = next((c.root/".ssh").glob("ai4s-*.ctl"))
    cli = c.bin/"codex"
    cli.write_text(cli.read_text().replace("time.sleep(30)",
                   "while not (local/'release').exists(): time.sleep(.04)"))
    c.mode("wait")
    proxy.log.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(c.run, "--workers", "1", "--blocks", "1")
        try:
            wait_until(lambda: any(c.local.glob("started-*")))
            ticket = scalar(db,"SELECT t->>'claim' FROM tasks WHERE ws=%s AND batch='001'",name)
            pid = state(c)["pid"]
            for path in (ctl, ctl.with_suffix(".api")):
                path.unlink()
                stale(path)
        finally:
            (c.local/"release").touch()
        wait_until(lambda:state(c).get("phase")=="waiting")
        assert "完成 1 块" in job.result(timeout=30)
    assert state(c)["pid"]==pid and state(c)["completed"]==1
    assert scalar(db,"SELECT claim FROM results WHERE ws=%s",name)==ticket
    assert proxy.log.count("claim")==proxy.log.count("finish")==1
    assert not list((c.local/"outbox").glob("*.json"))
    assert not list((c.local/"unsubmitted").glob("*.json"))
    print("PASS  提交前双通道拒绝连接，后台自行重建隧道，原进程和领取号只结算一次")


def tunnel_recovery(c, name, port, proxy):
    # All sockets and processes below belong to this disposable test home.
    ctl = next((c.root/".ssh").glob("ai4s-*.ctl"))
    api = ctl.with_suffix(".api")
    def connected():
        assert json.loads(c.call("portal", "status", name))[0]["device"] == "mac-test"
        assert ctl.is_socket() and api.is_socket()
    def master():
        return sp.check_output(["/usr/bin/ssh", "-F", "/dev/null", "-S", ctl,
                                "-O", "check", "127.0.0.1"], stderr=sp.STDOUT)
    c.call("portal", "disconnect")
    for path in (ctl, api):
        stale(path)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: connected(), range(3)))
    first = master()
    connected()
    assert first == master()
    print("PASS  重启残留的两个拒绝连接套接字同时恢复，并发检查复用同一个 SSH 进程")
    proxy.fail.add("health")
    try:
        assert "健康检查" in c.call("portal", "status", name, expected=1)
        assert master() == first
    finally:
        proxy.fail.clear()
    api.unlink()
    stale(api)
    assert first == master()
    connected()
    second = master()
    assert second != first
    print("PASS  服务返回 503 保留健康 SSH，控制存活但专用通道失效时重建")
    # A master that lost its control path still owns its TCP forward.
    ctl.unlink()
    stale(ctl)
    api.unlink()
    stale(api)
    connected()
    assert master() != second
    print("PASS  精确识别失去控制路径的本项目残留转发并重建")
    c.call("portal", "disconnect")
    for path in (ctl, api):
        path.write_text("keep")
        assert "未改动" in c.call("portal", "status", name, expected=1)
        assert path.read_text() == "keep"
        path.unlink()
        path.symlink_to(c.local/"database.json")
        assert "未改动" in c.call("portal", "status", name, expected=1)
        assert path.is_symlink()
        path.unlink()
    with socket.socket() as other:
        other.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        other.bind(("127.0.0.1",port))
        other.listen()
        assert "占用" in c.call("portal","status",name,expected=1)
        other.settimeout(2)
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            other.accept()[0].close()
    connected()
    print("PASS  不移除普通文件或符号链接，不关闭其他应用的端口，冲突解除后恢复")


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
            tunnel_recovery(c, name, local_port, proxy)
            assert before == stored.read_bytes()
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",name)==0
            invalid = json.loads(before)
            invalid["workspaces"][name]["token"] = "invalid"*7
            wrong.write_bytes(devices.dump(invalid))
            msg = c.call("portal","import",str(wrong),expected=1)
            assert "未获授权" in msg and "invalid" not in msg and before==stored.read_bytes()
            c.call("portal", "disconnect")
            time.sleep(.25)
            assert json.loads(c.call("portal", "status", name))[0]["device"] == device
            assert scalar(db,"SELECT count(*) FROM requests WHERE ws=%s",name)==0
            interrupted_submission(c, db, name, proxy)
            assert before == stored.read_bytes()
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
