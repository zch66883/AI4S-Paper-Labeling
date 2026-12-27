"""Visible inbox, owned by the foreground Mac import. Never remove a changing source."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from relay import SIZE, fail, pending, source_files, stamp

MANAGED = re.compile(r"^(待上传|待确认)-(.+)-([0-9]+)篇-([0-9a-f]{12})\.json$")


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
        self.consumed = {}
        self.previous = {}
        self.output = []
        self.archive = None
        self.warning = ""
        self.restore = False

    def skip(self, path):
        return path in self.previous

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
            self.previous = {folder/name: mark for _,name,mark in old if name}
            self.before = pending(db)
            self.dirty = any(not name for _,name,_ in old)
            for path in self.previous:
                if not path.is_file() or stamp(path) != self.previous[path]:
                    self.restore = True
            if watch is not None:
                for path in source_files(folder):
                    match = MANAGED.fullmatch(path.name)
                    if match and match[2] != ws:
                        fail("文件夹里有其他工作区的待上传文件，请检查目标工作区。")
                    if match and match[1] == "待确认" and path not in self.previous:
                        fail("发现来源不明的待确认块，请先在原 Mac 核对回执。")
            with db:
                # This marker survives process termination. Reconstruct from the
                # committed queue before moving any input on a later pass.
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
            for kind, n, offset in (("待确认", unconfirmed, 0),
                                    ("待上传", count-unconfirmed-tail, unconfirmed),
                                    ("待上传", tail, count-tail)):
                if n:
                    rows = db.execute("SELECT line FROM pending ORDER BY seq LIMIT ? OFFSET ?", (n,offset))
                    self.output.append(export_rows(directory, self.ws, kind, rows, n))
        for path, mark in self.previous.items():
            if path not in self.output and path.exists() and not path.is_symlink() and stamp(path) == mark:
                self.consumed[path] = mark
        with db:
            db.execute("DELETE FROM exports")
            db.executemany("INSERT INTO exports VALUES(?,?,?)",
                           ((str(directory),p.name,stamp(p)) for p in self.output))
        # The new files and their directory entries are durable before any
        # original moves. The Mac UI trashes only this operation's staging folder.
        for src, mark in self.consumed.items():
            moved = False
            try:
                if src.is_symlink() or stamp(src) != mark:
                    self.warning = "文件在上传时发生变化，已保留新版本。"
                    continue
                if self.archive is None:
                    self.archive = directory/(".ai4s-processed-"+uuid.uuid4().hex)
                    self.archive.mkdir(mode=0o700)
                dst = self.archive/src.name
                if os.path.lexists(dst):
                    self.warning = "原文件名称冲突，已保留。"
                    continue
                os.rename(src, dst)
                moved = True
                # A crawler could have replaced the path between stat and rename.
                # ctime may change on rename. Recheck inode, device, size and mtime.
                if dst.is_symlink() or json.loads(stamp(dst))[:4] != json.loads(mark)[:4]:
                    replacement = src if not os.path.lexists(src) else directory/(
                        "恢复-"+uuid.uuid4().hex+src.suffix)
                    os.rename(dst, replacement)
                    moved = False
                    self.warning = "文件在整理时发生变化，已恢复到原目录。"
            except (OSError, ValueError):
                if moved:
                    self.warning = "原件在整理时发生变化，已保留暂存目录。"
                    self.archive = None
                    break
                self.warning = "部分原件无法移出，已确认的数据下次会跳过。"
        if self.archive:
            sync_dir(self.archive)
            sync_dir(directory)

    def summary(self):
        return dict(files=[str(p) for p in self.output], archive=str(self.archive) if self.archive else "",
                    warning=self.warning)
