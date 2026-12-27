"""Preserve original paper files. Publish only the current queue and mark confirmed Finder status."""
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import sys
import tempfile
import uuid

from relay import SIZE, fail, paper_key, pending, source_files, stamp

MANAGED = re.compile(r"^(待上传|待确认)-(.+)-([0-9]+)篇-([0-9a-f]{12})\.json$")


UPLOADED = "已上传"
PARTIAL = "部分待传"
TAG_ATTR = b"com.apple.metadata:_kMDItemUserTags"


def finder_status(path, folder, expected, status):
    """Update just our two Finder tags on the verified inode. Never open the data for writing."""
    if sys.platform != "darwin":
        raise OSError("Finder tags unavailable")
    if stamp(path, folder) != expected:
        raise ValueError("source changed")
    # macOS Python 3.9 does not expose os.getxattr. Use Apple's descriptor
    # variants so an atomic replacement cannot redirect a tag to another file.
    libc = ctypes.CDLL(None, use_errno=True)
    args = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    get, put = libc.fgetxattr, libc.fsetxattr
    get.argtypes, get.restype = args, ctypes.c_ssize_t
    put.argtypes, put.restype = args, ctypes.c_int
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if [before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns] != json.loads(expected):
            raise ValueError("source changed")
        n = get(fd, TAG_ATTR, None, 0, 0, 0)
        if n < 0:
            if ctypes.get_errno() != errno.ENOATTR:
                raise OSError("cannot read Finder tags")
            tags = []
        else:
            if not 0 < n <= 1024*1024:
                raise OSError("invalid Finder tags")
            buf = ctypes.create_string_buffer(n)
            if get(fd,TAG_ATTR,buf,n,0,0) != n:
                raise OSError("Finder tags changed")
            try:
                tags = plistlib.loads(buf.raw)
            except Exception as exc:
                raise OSError("invalid Finder tags") from exc
            if not isinstance(tags,list) or not all(isinstance(t,str) for t in tags):
                raise OSError("invalid Finder tags")
        kept = [t for t in tags if t.split("\n",1)[0] not in (UPLOADED,PARTIAL)]
        if status:
            kept.append(status + ("\n2" if status == UPLOADED else "\n7"))
        if tags != kept:
            data = plistlib.dumps(kept, fmt=plistlib.FMT_BINARY)
            if put(fd,TAG_ATTR,data,len(data),0,0) != 0:
                raise OSError("cannot set Finder tags")
        current = stamp(path, folder)
        # Setting Finder metadata changes ctime but never the paper bytes or mtime.
        if json.loads(current)[:4] != json.loads(expected)[:4]:
            raise ValueError("source changed")
        return current
    finally:
        os.close(fd)


def prepare_sources(db):
    """A paper may occur in several source files, including while a receipt is outstanding."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS inbox_files(
            id INTEGER PRIMARY KEY, folder TEXT NOT NULL, name TEXT NOT NULL, stamp TEXT NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 0, applied TEXT, UNIQUE(folder,name));
        CREATE TABLE IF NOT EXISTS inbox_keys(seq INTEGER PRIMARY KEY, paper BLOB NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS inbox_links(
            seq INTEGER NOT NULL, source INTEGER NOT NULL, PRIMARY KEY(seq,source)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS inbox_source ON inbox_links(source);
        CREATE TRIGGER IF NOT EXISTS inbox_confirm AFTER DELETE ON pending BEGIN
            UPDATE inbox_files SET confirmed=1 WHERE confirmed=0 AND
                id IN (SELECT source FROM inbox_links WHERE seq=OLD.seq);
            DELETE FROM inbox_links WHERE seq=OLD.seq;
            DELETE FROM inbox_keys WHERE seq=OLD.seq;
        END;
    """)
    # Older clients and the standalone CLI can have queued rows without provenance.
    with db:
        for seq,line in db.execute("SELECT seq,line FROM pending WHERE seq NOT IN (SELECT seq FROM inbox_keys)"):
            db.execute("INSERT INTO inbox_keys VALUES(?,?)",(seq,paper_key(json.loads(line)["id"])))


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def export_rows(folder, ws, kind, rows, count):
    """Only publish a complete JSON array. A new unpredictable name never replaces the prior copy."""
    name = f"{kind}-{ws}-{count}篇-{uuid.uuid4().hex[:12]}.json"
    final = folder/name
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".ai4s-", suffix=".tmp", delete=False) as fp:
        tmp = Path(fp.name)
        try:
            fp.write(b"[\n")
            n = 0
            for (line,) in rows:
                if n:
                    fp.write(b",\n")
                fp.write(line.rstrip(b"\n"))
                n += 1
            if n != count:
                fail("剩余论文数量变化，原文件已保留。")
            fp.write(b"\n]\n")
            fp.flush()
            os.fsync(fp.fileno())
            if os.path.lexists(final):
                fail("待上传文件名称冲突，原文件已保留。")
            os.rename(tmp, final)
        finally:
            tmp.unlink(missing_ok=True)
    sync_dir(folder)
    return final


class VisibleInbox:
    def __init__(self):
        self.previous = {}
        self.output = []
        self.warning = ""
        self.restore = False
        self._sources = None

    def discover(self, folder, stop=None):
        # Permission checks, managed-file checks and ingestion all use the
        # same list. Files arriving during this pass belong to the next one.
        if self._sources is None:
            def skipped(path):
                name = str(path.relative_to(folder))[-60:]
                self.warning = self.warning or f"无法读取子文件夹「{name}」，本次已跳过。请检查访问权限。"
            self._sources = source_files(folder, stop, skipped=skipped)
            self._root = folder
        if self._root != folder:
            fail("监控目录已变化，请重新选择文件夹。")
        return self._sources

    def source(self, path):
        return (str(self.folder), str(path.relative_to(self.folder)))

    def skip(self, path, mark):
        return path in self.previous or self.db.execute(
            "SELECT stamp FROM inbox_files WHERE folder=? AND name=?", self.source(path)).fetchone() == (mark,)

    def begin_file(self, path, mark):
        # In the same transaction as parsing. A malformed replacement cannot
        # orphan the previous version's pending rows or claim a successful upload.
        source = self.source(path)
        self.db.execute("""DELETE FROM inbox_links WHERE source IN (
            SELECT id FROM inbox_files WHERE folder=? AND name=?)""", source)
        self.current = self.db.execute(
            "INSERT OR REPLACE INTO inbox_files(folder,name,stamp) VALUES(?,?,?)",(*source,mark)).lastrowid
        self.known = False

    def link(self, key, seq):
        if seq is not None:
            self.db.execute("INSERT INTO inbox_keys VALUES(?,?)",(seq,key))
        else:
            match = self.db.execute("SELECT seq FROM inbox_keys WHERE paper=?",(key,)).fetchone()
            if not match:
                # An ID in seen and no longer queued has a confirmed receipt
                # or was already present in this workspace.
                if not self.known:
                    self.db.execute("UPDATE inbox_files SET confirmed=1 WHERE id=?",(self.current,))
                    self.known = True
                return
            seq = match[0]
        self.db.execute("INSERT OR IGNORE INTO inbox_links VALUES(?,?)",(seq,self.current))

    def invalid(self, path, mark):
        # An in-place rewrite may keep the prior Finder metadata. Do not leave
        # an old success tag on a newly truncated or invalid JSON file.
        if not self.db.execute("SELECT 1 FROM inbox_files WHERE folder=? AND name=?",self.source(path)).fetchone():
            return
        try:
            finder_status(path,self.folder,mark,"")
        except (ValueError,OSError):
            self.warning = "原件正在变化或无法更新 Finder 标签，请稍后再检查。"

    def refresh_tags(self):
        # Link removal and receipt confirmation are one SQLite transaction.
        # Unknown receipts keep all their links, even after a restart.
        rows = self.db.execute("""SELECT id,name,stamp,applied,confirmed,
            EXISTS(SELECT 1 FROM inbox_links WHERE source=f.id)
            FROM inbox_files f WHERE folder=?""",(str(self.folder),)).fetchall()
        with self.db:
            for source,name,mark,applied,confirmed,waiting in rows:
                status = (PARTIAL if waiting else UPLOADED) if confirmed else ""
                if status == applied:
                    continue
                path = self.folder/name
                try:
                    current = finder_status(path,self.folder,mark,status)
                except FileNotFoundError:
                    continue
                except ValueError:
                    self.warning = "文件在上传时发生变化，已保留新版本，下次检查时重新读取。"
                except OSError:
                    self.warning = "原件已保留，但部分 Finder 标签未能更新。请检查文件权限和磁盘支持。"
                else:
                    self.db.execute("UPDATE inbox_files SET applied=?,stamp=? WHERE id=?",(status,current,source))

    @contextmanager
    def session(self, db, ws, watch):
        # A directory can be consumed by only one workspace at a time, even in
        # separate app instances. The private queue lock additionally guards a
        # device/workspace pair against a simultaneous command-line import.
        db.execute("CREATE TABLE IF NOT EXISTS exports(folder TEXT, name TEXT, stamp TEXT)")
        old = db.execute("SELECT folder,name,stamp FROM exports").fetchall()
        if not old and watch is None:
            yield  # A non-folder queue made by the standalone Mac CLI.
            return
        folder = Path(old[0][0]) if old else watch.resolve()
        if (watch is not None and watch.resolve() != folder) or not folder.is_dir():
            fail("该工作区仍有本机待上传文件，请先选择上次的监控文件夹。")
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fail("另一个导入任务正在使用这个文件夹。")
            self.folder = folder
            self.ws = ws
            self.db = db
            prepare_sources(db)
            self.previous = {folder/name: mark for _,name,mark in old if name}
            self.before = pending(db)
            self.dirty = any(not name for _,name,_ in old)
            for path in self.previous:
                if not path.is_file() or stamp(path) != self.previous[path]:
                    self.restore = True
            if watch is not None:
                for path in self.discover(folder):
                    match = MANAGED.fullmatch(path.name)
                    if match and match[2] != ws:
                        fail("文件夹里有其他工作区的待上传文件，请检查目标工作区。")
                    if match and match[1] == "待确认" and path not in self.previous:
                        fail("发现来源不明的待确认块，请先在原 Mac 核对回执。")
            with db:
                # Rebuild the visible tail from the committed queue after a crash.
                db.execute("INSERT INTO exports VALUES(?,?,?)", (str(folder),"",""))
            try:
                if self.restore:
                    fail("上次的待上传文件已移动或被修改，已暂停并恢复队列副本。请核对目录。")
                yield
            finally:
                self.finish()
        finally:
            os.close(fd)

    def finish(self):
        db, directory = self.db, self.folder
        state = pending(db)
        frozen = db.execute("SELECT n FROM frozen").fetchone()
        count = state["pending"]
        unconfirmed = frozen[0] if frozen else 0
        if not self.dirty and not self.restore and state == self.before and self.previous:
            self.output = list(self.previous)
        else:
            tail = (count-unconfirmed) % SIZE
            # Whole blocks stay in the private queue, including a request that
            # lost its reply. A frozen manual tail must never mix with new rows.
            if tail:
                rows = db.execute("SELECT line FROM pending ORDER BY seq LIMIT ? OFFSET ?",(tail,count-tail))
                self.output.append(export_rows(directory,self.ws,"待上传",rows,tail))
            elif 0 < unconfirmed < SIZE:
                rows = db.execute("SELECT line FROM pending ORDER BY seq LIMIT ?",(unconfirmed,))
                self.output.append(export_rows(directory,self.ws,"待确认",rows,unconfirmed))
        with db:
            db.execute("DELETE FROM exports")
            db.executemany("INSERT INTO exports VALUES(?,?,?)",
                           ((str(directory),p.name,stamp(p)) for p in self.output))
            if count and not self.output:
                # Keep the directory binding even if only whole blocks remain.
                db.execute("INSERT INTO exports VALUES(?,?,?)",(str(directory),"",""))
        # Only a superseded, registered queue export with matching identity can
        # be retired. Sources are never moved.
        for path, mark in self.previous.items():
            if path in self.output or path.parent != directory or not MANAGED.fullmatch(path.name):
                continue
            tmp = directory/(".ai4s-retired-"+uuid.uuid4().hex)
            try:
                if stamp(path,directory) != mark:
                    continue
                os.rename(path,tmp)
                if json.loads(stamp(tmp,directory))[:4] == json.loads(mark)[:4]:
                    tmp.unlink()
                else:
                    if not os.path.lexists(path):
                        os.rename(tmp,path)
                    self.warning = "旧余块已变化，保留原文件供核对。"
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                self.warning = "旧余块未能整理，请检查目录。原始论文文件未移动。"
        self.refresh_tags()

    def summary(self):
        return dict(files=[str(p) for p in self.output], warning=self.warning)
