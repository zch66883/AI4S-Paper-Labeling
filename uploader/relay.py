"""Mac-side import of cumulative crawler arrays. Only confirmed receipts retire queued data."""
from contextlib import contextmanager, closing, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
import unicodedata

import push
from push import UploadError

SIZE = 300
FIELDS = ("id", "title", "article_type", "abstract", "keywords")
GROUPS = {
    '广告': ('advertisement','advertisements','advertising','advertorial','广告'),
    '讣告': ('obituary','obituaries','讣告'),
    '征稿或会议通知': ('call for papers','call for abstracts','conference announcement',
                    'meeting announcement','征稿启事','会议通知'),
    '勘误通知': ('author correction','publisher correction','correction','erratum','corrigendum'),
    '撤稿或关注声明': ('retraction note','retraction notice','editorial expression of concern'),
    '新闻报道': ('news','news feature','news explainer','news q&a','news focus'),
    '职业栏目': ('career news','career column','career feature','career guide','career q&a','where i work'),
    '播客或视频': ('nature podcast','nature careers podcast','nature video'),
}
EXCLUDED = {name:category for category,names in GROUPS.items() for name in names}


def category(value):
    if not isinstance(value, str):
        return None
    key = ' '.join(unicodedata.normalize('NFKC', value).casefold().split())
    return EXCLUDED.get(key)


def has_abstract(row):
    abstract = row.get('abstract')
    return isinstance(abstract, str) and bool(abstract.strip())


def fail(reason):
    raise UploadError(reason)


def invalid_constant(value):
    raise ValueError("not JSON")


def records(path, sha):
    """Stream one complete UTF-8 JSON array, including validation after its closing bracket."""
    decoder = json.JSONDecoder(object_pairs_hook=push.unique_object, parse_constant=invalid_constant)
    if not path.is_file():
        fail("请选择已下载完成的 papers.json。")
    with path.open("r", encoding="utf-8-sig", newline="") as fp:
        before = os.fstat(fp.fileno())
        buf, i, end = "", 0, False

        def more():
            nonlocal buf, i, end
            chunk = fp.read(131072)
            if chunk:
                sha.update(chunk.encode("utf-8"))
                buf = buf[i:] + chunk
                i = 0
            else:
                end = True
            return bool(chunk)

        def peek():
            nonlocal i
            while True:
                while i < len(buf) and buf[i] in " \n\r\t":
                    i += 1
                if i < len(buf):
                    return buf[i]
                if end or not more():
                    return ""

        if peek() != "[":
            fail("文件最外层须是 JSON 数组。请下载完整的 papers.json，不能使用 Git LFS 指针。")
        i += 1
        number = 0
        while peek() != "]":
            if number:
                if peek() != ",":
                    fail(f"第 {number} 篇后缺少分隔符或文件尚未写完。")
                i += 1
            number += 1
            if peek() != "{":
                fail(f"第 {number} 篇不是完整的 JSON 对象。")
            while True:
                try:
                    row, i = decoder.raw_decode(buf, i)
                    break
                except json.JSONDecodeError:
                    # Avoid reading a truncated or malformed multi-GB file into memory.
                    if len(buf)-i > 16*1024**2 or not more():
                        fail(f"第 {number} 篇 JSON 不完整、格式错误或原记录过大。")
            yield number, row
        i += 1
        if peek():
            fail("数组结束后还有其他内容，请核对 JSON。")
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            fail("读取期间文件已变化，请在写入完成后重试。")


def input_records(path, sha):
    if path.suffix.lower() != ".jsonl":
        yield from records(path, sha)
        return
    with path.open("rb") as fp:
        for i, raw in enumerate(fp, 1):
            sha.update(raw)
            if not raw.endswith(b"\n"):
                fail("JSONL 最后一行未结束，请等文件写完或补上换行。")
            row = json.loads(raw.decode("utf-8-sig" if i == 1 else "utf-8"),
                             object_pairs_hook=push.unique_object, parse_constant=invalid_constant)
            if not isinstance(row, dict):
                fail(f"第 {i} 行需要一篇 JSON 对象。")
            yield i, row


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def paper_key(value):
    return hashlib.sha256(encoded(value).encode("utf-8")).digest()


def scan(paths, db=None, *, write=False, limit=None, report=None, inbox=None):
    stats = dict(total=0, no_abstract=0, excluded=0, duplicate=0, added=0)
    source = hashlib.sha256()
    unique = set()
    for file_no, path in enumerate(paths, 1):
        digest = hashlib.sha256()
        try:
            for position, row in input_records(path, digest):
                stats["total"] += 1
                if inbox and not ("id" in row and any(k in row for k in ("abstract","article_type","keywords"))):
                    fail("包含非论文记录，已保留原文件。")
                if report and stats["total"] % 5000 == 0:
                    report(dict(stats))
                if not has_abstract(row):
                    stats["no_abstract"] += 1
                    continue
                if category(row.get("article_type")):
                    stats["excluded"] += 1
                    continue
                paper = {k: row.get(k) for k in FIELDS}
                if not push.valid_paper(paper):
                    fail(f"第 {file_no} 个文件第 {position} 篇的 ID、标题、类型或关键词格式无效。")
                line = encoded(paper) + "\n"
                data = line.encode("utf-8")
                if len(data) > push.MAX_BYTES or (limit and len(line) > limit):
                    fail(f"第 {file_no} 个文件第 {position} 篇单篇超限，请核对原始数据。")
                key = paper_key(paper["id"])
                if write:
                    duplicate = not db.execute("INSERT OR IGNORE INTO seen VALUES(?)", (key,)).rowcount
                else:
                    duplicate = key in unique or (db is not None and db.execute(
                        "SELECT 1 FROM seen WHERE k=?", (key,)).fetchone() is not None)
                    unique.add(key)
                if duplicate:
                    stats["duplicate"] += 1
                    if inbox:
                        inbox.link(key, None)
                    continue
                if write:
                    seq = db.execute("INSERT INTO pending(line) VALUES(?)", (data,)).lastrowid
                    if inbox:
                        inbox.link(key, seq)
                stats["added"] += 1
        except UploadError:
            raise
        except (ValueError, RecursionError):
            fail(f"第 {file_no} 个文件包含无效 UTF-8、重复键或不规范的 JSON。")
        source.update(digest.digest())
    stats["source"] = source.hexdigest()
    return stats


def directory(local, profile):
    """No credential in names or database. CLI and the signed Mac app share one queue."""
    scope = [profile[k] for k in ("host_key", "host", "port", "device", "client_key")]
    return local / "imports" / hashlib.sha256(encoded(scope).encode()).hexdigest()


def database(folder, ws):
    push.validate_workspace(ws)
    return folder / (hashlib.sha256(ws.encode()).hexdigest() + ".sqlite3")


def check_private(path):
    if path.is_symlink() or (path.exists() and (path.stat().st_uid != os.getuid()
                                               or path.stat().st_mode & 0o077)):
        fail("导入队列权限异常，请检查本机私有目录。")


@contextmanager
def queue(path, ws, *, write):
    """Open only a private, workspace-specific database. Never store SSH credentials."""
    try:
        check_private(path.parent.parent)
        check_private(path.parent)
        check_private(path)
        if not write and not path.exists():
            yield None
            return
        if write:
            path.parent.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.parent.mkdir(exist_ok=True, mode=0o700)
            if not path.exists():
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"),
                                     uri=True, timeout=2)) as db:
            if write:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS meta(ws TEXT NOT NULL UNIQUE);
                    CREATE TABLE IF NOT EXISTS seen(k BLOB PRIMARY KEY) WITHOUT ROWID;
                    CREATE TABLE IF NOT EXISTS pending(seq INTEGER PRIMARY KEY, line BLOB NOT NULL);
                    CREATE INDEX IF NOT EXISTS pending_count ON pending(seq);
                    CREATE TABLE IF NOT EXISTS frozen(n INTEGER NOT NULL, digest TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS sources(k BLOB PRIMARY KEY, stamp TEXT NOT NULL) WITHOUT ROWID;
                """)
                with db:
                    db.execute("INSERT INTO meta SELECT ? WHERE NOT EXISTS (SELECT 1 FROM meta)", (ws,))
            if db.execute("SELECT ws FROM meta").fetchall() != [(ws,)]:
                fail("导入队列与工作区不匹配，已停止。")
            yield db
    except sqlite3.Error:
        fail("无法读写导入队列，请检查本机剩余空间、文件权限及其他导入任务。")


@contextmanager
def exclusive(path):
    check_private(path.parent.parent)
    check_private(path.parent)
    path.parent.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    lock = path.with_suffix(".lock")
    check_private(lock)
    fd = os.open(lock, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("这个工作区正在导入，请稍后重试。")
        yield


def next_block(db, through=None):
    """Freeze the exact next bytes on disk before transmission, even for a manual tail."""
    frozen = db.execute("SELECT n,digest FROM frozen").fetchone()
    maximum = frozen[0] if frozen else SIZE
    seqs, body = [], bytearray()
    for seq, line in db.execute("SELECT seq,line FROM pending WHERE seq<=? ORDER BY seq LIMIT ?",
                                (through if through is not None else 2**63-1, maximum)):
        if len(body) + len(line) > push.MAX_BYTES:
            break
        body.extend(line)
        seqs.append(seq)
    digest = hashlib.sha256(body).hexdigest()
    if frozen and (len(seqs), digest) != frozen:
        fail("待确认块与原始内容不符，已停止。")
    return seqs, bytes(body), digest, bool(frozen)


def pending(db):
    n = db.execute("SELECT count(*) FROM pending").fetchone()[0] if db else 0
    if not n:
        return dict(pending=0, manual=0, unconfirmed=False, ticket="")
    seqs, _, digest, frozen = next_block(db)
    if not seqs:
        fail("待上传的第一篇超过服务端的大小上限。")
    return dict(pending=n, manual=len(seqs) if len(seqs) < SIZE else 0,
                unconfirmed=frozen, ticket=digest)


def list_pending(folder):
    result = {}
    check_private(folder.parent)
    check_private(folder)
    for path in folder.glob("*.sqlite3"):
        check_private(path)
        try:
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
                ws = db.execute("SELECT ws FROM meta").fetchone()[0]
                if path == database(folder, ws):
                    state = pending(db)
                    if state["pending"]:
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name='exports'").fetchone():
                            row = db.execute("SELECT folder FROM exports LIMIT 1").fetchone()
                            if row:
                                state["folder"] = row[0]
                        result[ws] = state
        except (sqlite3.Error, TypeError):
            fail("无法读取本机导入队列，请检查磁盘。")
    return result


def preview(paths, folder=None, ws=None, **opts):
    if folder is None:
        return dict(scan(paths, **opts), **pending(None))
    with queue(database(folder, ws), ws, write=False) as db:
        if db:
            db.execute("BEGIN")
        return dict(scan(paths, db, **opts), **pending(db))


def stamp(path, root=None):
    # A download can replace an intermediate directory after discovery. Never
    # follow a new symlink when reading a source or moving it out of the inbox.
    if root is not None and (root not in path.parents or Path(os.path.realpath(path.parent)) != path.parent):
        fail("文件夹位置已变化，已保留原文件。")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        fail("请使用普通文件，不能使用链接。")
    return encoded([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


def source_files(folder, stop=None, *, skipped=None):
    """One root-first snapshot for one workspace. Ignore links and our hidden staging trees."""
    if not folder.is_dir():
        fail("未找到监控文件夹，请检查路径或磁盘连接。")

    def on_error(exc):
        if not exc.filename or Path(exc.filename) == folder:
            raise exc
        if isinstance(exc, FileNotFoundError):
            return  # A downloader removed a temporary directory during the walk.
        if skipped is None:
            raise exc
        skipped(Path(exc.filename))

    result = []
    for current, dirs, names in os.walk(folder, topdown=True, onerror=on_error, followlinks=False):
        if stop and stop():
            return []
        parent = Path(current)
        dirs[:] = sorted(name for name in dirs if not name.startswith(".")
                         and not name.lower().endswith((".app", ".download", ".part"))
                         and not (parent/name).is_symlink())
        for name in sorted(names):
            if stop and stop():
                return []
            lower = name.lower()
            if (name.startswith(".") or lower == "database.json" or
                    lower.endswith((".device.json", ".upload.json")) or
                    not lower.endswith((".json", ".jsonl"))):
                continue
            path = parent/name
            if not path.is_symlink() and path.is_file():
                result.append(path)
    return result


def collect(db, folder, limit, report, stop, mirror=None):
    """Each input file is atomic. A half-written file never blocks other finalized files."""
    stats = scan([])
    stats.update(files=0, unchanged=0, invalid=0, issue="")
    candidates = {}
    sources = mirror.discover(folder, stop) if mirror else source_files(folder, stop)
    for path in sources:
        if stop and stop():
            break
        try:
            initial = stamp(path, folder)
            if mirror and mirror.skip(path, initial):
                stats["unchanged"] += 1
                continue
            candidates[path] = initial
        except (OSError, UploadError):
            continue
    # Compare all candidate files over a shared quiet period. Slow, partial
    # transfers also have to pass full JSON parsing and a post-read stat.
    if candidates:
        for _ in range(10):
            if stop and stop():
                break
            time.sleep(.1)
    for path, initial in candidates.items():
        if stop and stop():
            break
        stats["files"] += 1
        key = hashlib.sha256(os.fsencode(path.absolute())).digest()
        try:
            before = stamp(path, folder)
            if before != initial:
                fail("文件仍在写入，稍后再试。")
            if not mirror and db.execute("SELECT stamp FROM sources WHERE k=?", (key,)).fetchone() == (before,):
                stats["unchanged"] += 1
                continue
            with db:
                if mirror:
                    mirror.begin_file(path, before)
                part = scan([path], db, write=True, limit=limit, report=report, inbox=mirror)
                if mirror and not part["total"]:
                    fail("空文件留在原处，等待下一次检查。")
                if stamp(path, folder) != before:
                    fail("读取期间文件仍在更新。")
                if not mirror:
                    db.execute("INSERT OR REPLACE INTO sources VALUES(?,?)", (key, before))
            for field in ("total","no_abstract","excluded","duplicate","added"):
                stats[field] += part[field]
        except (UploadError, OSError) as exc:
            stats["invalid"] += 1
            if mirror:
                mirror.invalid(path, initial)
            if not stats["issue"]:
                name = "".join(c for c in str(path.relative_to(folder)) if c.isprintable())[-60:]
                reason = str(exc) if isinstance(exc, UploadError) else "读取失败，请核对文件权限。"
                stats["issue"] = name + " · " + reason
    return stats


def process(folder, ws, paths, transport, *, flush=False, expected=None, ticket=None, watch=None,
            attempts=3, limit=None, report=None, stop=None, mirror=None, check_ids=None):
    """Commit the entire input or none. Never send a short block without explicit consent."""
    if watch is not None:
        watch = watch.resolve()
    path = database(folder, ws)
    with exclusive(path), queue(path, ws, write=True) as db:
        if mirror is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='exports'").fetchone():
            if db.execute("SELECT 1 FROM exports LIMIT 1").fetchone():
                fail("该工作区有文件夹待上传数据，请在 Mac 客户端处理。")
        with mirror.session(db, ws, watch) if mirror else nullcontext():
            result = drain(db, ws, paths, transport, flush=flush, expected=expected, ticket=ticket,
                           watch=watch, attempts=attempts, limit=limit, report=report, stop=stop,
                           mirror=mirror, check_ids=check_ids)
        return result


def drain(db, ws, paths, transport, *, flush, expected, ticket, watch,
          attempts, limit, report, stop, mirror, check_ids):
    if watch is not None:
        if flush or paths or ticket is not None:
            fail("监控文件夹只能上传满 300 篇的块。")
        stats = collect(db, watch, limit, report, stop, mirror)
    with db:
        if watch is None:
            stats = scan(paths, db, write=True, limit=limit, report=report)
        if expected is not None and stats["source"] != expected:
            fail("文件在预览后已变化，请重新预览。")
        if ticket is not None and (not ticket or pending(db)["ticket"] != ticket):
            fail("本机待上传内容已变化，请重新确认。")
    through = None
    if ticket is not None:
        selected = next_block(db)[0]
        if not flush or len(selected) >= SIZE:
            fail("手动上传仅用于不足 300 篇的块。")
        through = selected[-1]
    stats.update(sent=0, blocks=0, known=0, created=False, last="", stopped=False)
    if report:
        report(dict(stats, **pending(db)))
    while True:
        if stop and stop():
            stats["stopped"] = True
            break
        seqs, body, digest, frozen = next_block(db, through)
        n = len(seqs)
        if not n or (n < SIZE and not flush):
            break
        if not frozen:
            with db:
                db.execute("INSERT INTO frozen VALUES(?,?)", (n, digest))
        expected_reply = dict(workspace=ws, upload_id="mac-"+digest, sha256=digest, count=n)
        try:
            result = push.transmit(body, expected_reply, transport, attempts,
                                   relay=True, manual=(n < SIZE and flush))
        except push.KnownIDs as conflict:
            # No part of the proposal was published. Remove only the IDs that
            # the service has explicitly confirmed in this exact workspace.
            drop = [seqs[i-1] for i in conflict.positions]
            stats["known"] += len(drop)
        else:
            stats["sent"] += n
            stats["blocks"] += 1
            stats["created"] |= result["created_workspace"]
            stats["last"] = result["batch"]
            drop = seqs
        with db:
            db.executemany("DELETE FROM pending WHERE seq=?", ((i,) for i in drop))
            db.execute("DELETE FROM frozen")
        if report:
            report(dict(stats, **pending(db)))
        if flush and n < SIZE and drop == seqs:
            # One confirmation never authorizes a second short block.
            break
    db.execute("PRAGMA incremental_vacuum(1024)")
    if check_ids and watch and not stats["stopped"]:
        # A previous lookup may have been interrupted, or another Mac may
        # have confirmed the same IDs. Only ask about IDs, never send a short body.
        seqs, body, _, frozen = next_block(db)
        if not frozen and 0 < len(seqs) < SIZE:
            positions = check_ids(ws, [json.loads(row)["id"] for row in body.splitlines()])
            with db:
                db.executemany("DELETE FROM pending WHERE seq=?", ((seqs[i-1],) for i in positions))
            stats["known"] += len(positions)
    return dict(stats, **pending(db))


@contextmanager
def download(host, remote, *, config=None):
    """Use the user's existing crawler host alias for one SFTP get. No labeling key is passed."""
    remote = str(remote)
    if (not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*", host)
            or not remote.startswith("/") or not remote.isprintable()
            or any(c in remote for c in "\"\\*?[]{}") or not remote.lower().endswith(".json")):
        fail("请使用已有 SSH 别名和远端 JSON 文件的绝对路径。")
    with tempfile.TemporaryDirectory(prefix="ai4s-source-") as tmp:
        opts = ["StrictHostKeyChecking=yes", "ForwardAgent=no", "ClearAllForwardings=yes",
                "ControlMaster=no", "ControlPath=none", "PermitLocalCommand=no",
                "BatchMode=yes", "ConnectTimeout=12", "UpdateHostKeys=no"]
        cmd = ["/usr/bin/sftp", "-q", "-b", "-"]
        if config is not None:
            cmd += ["-F", str(config)]
        cmd += [flag for opt in opts for flag in ("-o", opt)] + [host]
        try:
            result = subprocess.run(cmd, input=f'get "{remote}" source.json\n'.encode(),
                                    cwd=tmp, capture_output=True, timeout=1800)
        except subprocess.TimeoutExpired:
            fail("下载超时，未导入这份文件。")
        path = Path(tmp)/"source.json"
        if result.returncode or not path.is_file() or path.is_symlink():
            fail("SFTP 下载未完成，请检查爬虫服务器的 SSH 别名、已核验的主机公钥及文件权限。")
        yield path


def cli(args):
    ws, src = args.workspace, args.filename
    push.validate_workspace(ws)
    if args.access or args.key or args.upload_id is not None or not 1 <= args.attempts <= 8:
        fail("导入 papers.json 请使用 --mac，上传编号由程序管理。尝试次数为 1 到 8。")
    if src and src.suffix.lower() != ".json":
        fail("请提供 papers.json 或用原有单块命令投递 JSONL。")
    if args.check:
        if not src or args.flush or args.pending or args.from_ssh:
            fail("--check 只检查本地文件，不下载、上传或使用接入凭证。")
        return dict(preview([src]), checked_locally=True, workspace=ws)
    if not args.mac or args.pending and (args.flush or src or args.from_ssh) or args.from_ssh and not src:
        fail("请在已接入的 Mac 上使用 --mac，--pending 仅用于查看。")
    c, token, key = push.connection(None, None, ws, mac=True)
    folder = directory(key.parent, c)
    if args.pending:
        with queue(database(folder, ws), ws, write=False) as db:
            return dict(pending(db), workspace=ws)

    def send(path, uid, data):
        return push.send(c, token, key, path, uid, data)

    def sync(paths):
        return dict(process(folder, ws, paths, send, flush=args.flush, attempts=args.attempts),
                    workspace=ws)

    if args.from_ssh:
        with download(args.from_ssh, src) as path:
            return sync([path])
    return sync([src] if src else [])
