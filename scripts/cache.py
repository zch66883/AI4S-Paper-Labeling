"""A shared, filtered metadata store. Only idle clients may run foreground GC."""
import fcntl
import os
import tempfile
import time
from pathlib import Path

from common import require

PACK_LIMIT = 64
INTERVAL = 24 * 3600


class Metadata:
    def __init__(self, root, algo, url):
        self.local = root / ".local"
        self.path = self.local / "metadata-v1.git"
        self.algo = algo
        self.guard = None
        self.env = dict(GIT_DIR=str(self.path), GIT_CONFIG_COUNT="3",
                        GIT_CONFIG_KEY_0="remote.origin.url", GIT_CONFIG_VALUE_0=url,
                        GIT_CONFIG_KEY_1="remote.origin.promisor", GIT_CONFIG_VALUE_1="true",
                        GIT_CONFIG_KEY_2="remote.origin.partialclonefilter", GIT_CONFIG_VALUE_2="blob:none")

    def open(self, git):
        self.local.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.local / "metadata.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.guard = os.fdopen(fd, "r+b")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            if not self.path.exists():
                # Publish a complete bare repository even on concurrent first use.
                with tempfile.TemporaryDirectory(dir=self.local) as td:
                    tmp = Path(td) / "store"
                    git("init", "--bare", "--quiet", "--object-format="+self.algo, str(tmp))
                    try:
                        tmp.rename(self.path)
                    except OSError:
                        if not self.path.is_dir():
                            raise
            require(not self.path.is_symlink() and (self.path/"HEAD").is_file()
                    and not (self.path/"objects/info/alternates").exists(),
                    "本机元数据缓存目录异常")
        except BaseException:
            self.close()
            raise

    def due(self):
        stamp = self.path / "maintenance-time"
        start = stamp if stamp.exists() else self.path / "HEAD"
        return (time.time() - start.stat().st_mtime >= INTERVAL or
                sum(1 for _ in (self.path/"objects/pack").glob("*.pack")) >= PACK_LIMIT)

    def idle(self, git, tip):
        """Caller has no in-flight blocks or Git transactions. Other readers win."""
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A failed lock conversion may have dropped our shared lock.
            fcntl.flock(self.guard, fcntl.LOCK_SH)
            return False
        try:
            # Keep a negotiation tip across sessions without sharing fetch targets.
            if tip:
                git("update-ref", "refs/cache/last", tip)
            if self.due():
                git("gc", "--quiet", env={"GIT_NO_LAZY_FETCH": "1"})
                (self.path/"maintenance-time").touch()
            return True
        finally:
            fcntl.flock(self.guard, fcntl.LOCK_SH)

    def close(self):
        if self.guard:
            self.guard.close()
            self.guard = None
