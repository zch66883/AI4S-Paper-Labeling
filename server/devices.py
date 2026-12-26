"""Administrator-only device enrollment. No network listener and no stored plaintext tokens."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import dump, require, sha, workspace
from tunnel import public, validate_profile

PREFIX = 'restrict,port-forwarding,permitopen="127.0.0.1:18080",command="/bin/false" '
DEVICE = r"[A-Za-z0-9_-]{1,32}"


def compose(sql):
    """SQL goes through stdin. Neither SSH private keys nor raw device tokens go to psql."""
    command = ["docker", "compose", "-p", "ai4s_paper", "-f", "compose.yaml", "exec", "-T", "db",
               "psql", "-XqtA", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "ai4s"]
    p = subprocess.run(command, input=sql.encode(), capture_output=True, timeout=30)
    require(p.returncode == 0, "数据库操作未确认，请先运行 list 核对。")
    return json.loads(p.stdout)


def literal(value):
    return "convert_from(decode('" + value.encode().hex() + "','hex'),'UTF8')"


def pubfile(path):
    return public(" ".join(path.read_text().split()[:2]))


@contextmanager
def registry(folder, key_directory=None):
    """The file belongs to the dedicated tunnel account. Refuse any foreign key entries."""
    with (folder / ".devices.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = key_directory or folder
        require(target.is_dir() and not target.is_symlink() and not target.stat().st_mode & 0o022,
                "请检查 SSH 公钥专用目录。")
        path = target / "authorized_keys"
        require(not path.is_symlink(), "请使用独立的项目公钥目录。")
        keys = {}
        for line in path.read_text().splitlines() if path.exists() else []:
            key, _, device = line.partition(" ai4s:")
            require(key.startswith(PREFIX) and re.fullmatch(DEVICE, device) and device not in keys,
                    "发现非本项目条目或重复设备，未改动公钥文件。")
            keys[device] = public(key[len(PREFIX):])
        def write():
            content = "".join(PREFIX + k + " ai4s:" + d + "\n" for d, k in sorted(keys.items()))
            with tempfile.NamedTemporaryFile(dir=target, delete=False) as stream:
                stream.write(content.encode())
                os.fchmod(stream.fileno(), 0o644)
            os.replace(stream.name, path)
        yield keys, write


def inventory(sql):
    return sql("""SELECT coalesce(jsonb_object_agg(device, names), '{}'::jsonb)
                  FROM (SELECT device,jsonb_agg(ws ORDER BY ws) AS names
                        FROM (SELECT device,ws FROM credentials
                              UNION SELECT device,ws FROM automatic_access) AS grants
                        GROUP BY device) AS devices""")


def enabled(sql):
    return sql("""SELECT coalesce(jsonb_agg(name ORDER BY name DESC),'[]'::jsonb)
                  FROM workspaces WHERE enabled AND NOT synthetic""")


def remove(sql, device):
    return sql("WITH revoked AS (DELETE FROM credentials WHERE device=" + literal(device)
               + " RETURNING ws) SELECT count(*) FROM revoked")


def issue(sql, config, keys, write, device, key, names, output, *, follow_new=True):
    require(re.fullmatch(DEVICE, device) and device not in keys and device not in inventory(sql),
            "设备代号已占用或格式无效，请先核对设备清单。")
    require(key not in keys.values(), "该公钥已登记，请核对原设备。")
    require(names and len(set(names)) == len(names), "请提供有效的标注工作区。")
    info = validate_profile(dict(config, device=device, client_key=key))
    grants = {workspace(w): {"device": device, "token": secrets.token_urlsafe(32)} for w in names}
    # The private file is exclusive and created with mode 600, including under a permissive umask.
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    added = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(dump(dict(connection=info, workspaces=grants), pretty=True))
        if grants:
            values = ",".join("(" + literal(w) + "," + literal(sha(entry["token"].encode())) + ")"
                              for w, entry in grants.items())
            result = sql(f"""WITH wanted(ws,fp) AS (VALUES {values}),
                allowed AS (SELECT ws,fp FROM wanted JOIN workspaces ON name=ws
                            WHERE enabled AND (NOT synthetic OR revision='test')),
                issued AS (INSERT INTO credentials(fingerprint,ws,device,follow_new)
                           SELECT fp,ws,{literal(device)},{'true' if follow_new else 'false'} FROM allowed
                           WHERE (SELECT count(*) FROM allowed)={len(grants)}
                           RETURNING ws) SELECT count(*) FROM issued""")
            require(result == len(grants), "工作区不存在或未开放，未发放权限。")
            added = True
        keys[device] = key
        write()
    except BaseException:
        output.unlink(missing_ok=True)
        if added:
            remove(sql, device)
        raise


def main():
    p = argparse.ArgumentParser(description="项目专用设备管理。必须在独立 Compose 目录执行。")
    p.add_argument("--access", type=Path, default=Path("access"), help="专用接入目录，须已配置独立隧道账号")
    p.add_argument("--keys", type=Path, help="专用 SSH 公钥目录，默认与接入目录相同")
    commands = p.add_subparsers(dest="action", required=True)
    grant = commands.add_parser("issue")
    grant.add_argument("device")
    grant.add_argument("--pub", type=Path, help="本机公钥文件，默认粘贴公钥")
    grant.add_argument("--out", type=Path, help="默认生成 设备代号.device.json")
    grant.add_argument("--workspace", action="append", help="仅授权指定工作区。省略时包含所有开放的正式工作区和后续新增区")
    commands.add_parser("list")
    commands.add_parser("revoke").add_argument("device")
    args = p.parse_args()
    folder = args.access
    require(folder.is_dir() and not folder.is_symlink() and not folder.stat().st_mode & 0o022,
            "请先配置专用接入目录，仅管理员可写。")
    with registry(folder, args.keys) as (keys, write):
        if args.action == "issue":
            require(re.fullmatch(DEVICE, args.device), "请使用字母、数字、下划线或短横线作为设备代号。")
            args.out = args.out or Path(args.device + ".device.json")
            follow_new = not args.workspace
            args.workspace = args.workspace or enabled(compose)
            require(args.workspace, "当前没有开放的工作区。")
            key = pubfile(args.pub) if args.pub else public(" ".join(input("粘贴此 Mac 的公钥并回车  ").split()[:2]))
            config = json.loads((folder / "server.json").read_bytes())
            require(set(config) == {"host", "user", "port", "host_key"}, "请核对 server.json。")
            require(args.out.name.endswith(".device.json") and folder.resolve() not in args.out.resolve().parents,
                    "请将 .device.json 私密文件写到接入公钥目录之外。")
            issue(compose, config, keys, write, args.device, key, args.workspace, args.out, follow_new=follow_new)
            print("已签发", args.out.name)
        elif args.action == "list":
            grants = inventory(compose)
            for device in sorted(set(keys) | set(grants)):
                print(device, "已登记" if device in keys else "缺少项目公钥",
                      "、".join(grants.get(device, [])) or "缺少标注凭证")
        else:
            require(args.device in keys, "未登记此公钥，请核对设备清单。")
            count = remove(compose, args.device)
            del keys[args.device]
            write()
            print("已移除公钥，撤销", count, "个直接凭证及其自动授权。已建立的隧道需单独断开。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc) if isinstance(exc, ValueError) else "请检查配置、输出路径和 Compose 权限。")
