"""File-only same-clone regression. Never use an installed model or a production remote."""
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from offline import ENV, PYTHON, ROOT, fixture, invoke, partial

sys.path.insert(0, str(ROOT / "scripts"))
import sync


def test_errors(wd):
    log = wd / ".local/sync.jsonl"
    conflict = b"error: cannot lock ref 'refs/remotes/origin/main': is at aabbccdd but expected 12345678"
    private = b"https://user:secret@host.invalid/repo /Users/private/file article-title"

    def reply(stderr=b""):
        return subprocess.CompletedProcess([], int(bool(stderr)), b"", stderr)

    def exercise(cmd, errors, **kwargs):
        replies = [reply(e + b"\n" + private) for e in errors] + [reply()]
        with patch("sync.subprocess.run", side_effect=replies) as proc, patch("sync.time.sleep") as sleep:
            result = sync.git(cmd, check=False, **kwargs)
        return result.returncode, proc.call_count, [c.args[0] for c in sleep.call_args_list]

    with patch.object(sync, "ROOT", wd):
        rc, calls, delays = exercise("fetch", [conflict] * 5)
        assert (rc, calls, len(delays)) == (0, 6, 5)
        assert all(.4 * 2**n <= d <= .6 * 2**n for n, d in enumerate(delays))
        events = [json.loads(line) for line in log.read_text().splitlines()]
        assert [e["event"] for e in events] == ["retry"] * 5 + ["recovered"]
        assert [e["attempt"] for e in events] == [1, 2, 3, 4, 5, 6]
        assert events[0]["category"] == "ref_conflict" and events[-1]["code"] == 0
        with patch("sync.subprocess.run", return_value=reply(conflict + b"\n" + private)) as proc, patch("sync.time.sleep"):
            try:
                sync.git("fetch")
            except RuntimeError as exc:
                assert "本地 Git 引用冲突" in str(exc) and "secret" not in str(exc)
            else:
                raise AssertionError("Persistent reference conflict was silently accepted")
            assert proc.call_count == 6
        assert json.loads(log.read_text().splitlines()[-1])["event"] == "failed"
        with patch("sync.time.monotonic", return_value=1.0):
            assert exercise("fetch", [conflict], until=1.1) == (1, 1, [])
        mismatch = (b"fatal: You are attempting to fetch deadbeef, which is in the commit graph file "
                    b"but not in the object database.\nfatal: could not fetch 123 from promisor remote")
        for cmd in ("fetch", "cat-file"):
            assert exercise(cmd, [mismatch] * 5)[:2] == (0, 6)
            assert exercise(cmd, [mismatch] * 6)[:2] == (1, 6)
            assert exercise(cmd, [b"permission denied " + mismatch])[:2] == (1, 1)
            with patch("sync.time.monotonic", return_value=1.0):
                assert exercise(cmd, [mismatch], until=1.2) == (1, 1, [])
        assert exercise("push", [mismatch])[:2] == (1, 1)
        assert exercise("cat-file", [b"fatal: corrupt loose object"])[:2] == (1, 1)
        assert b'object_race' in log.read_bytes() and b'deadbeef' not in log.read_bytes()
        for error in (b"permission denied\n" + conflict, b"authentication failed", b"error: 403",
                      b"error: cannot lock ref 'refs/remotes/origin/main': reference broken",
                      b"fatal: bad object", b"fatal: Unable to create 'index.lock': File exists."):
            assert exercise("fetch", [error]) == (1, 1, [])
        for cmd in ("push", "update-ref", "cat-file"):
            assert exercise(cmd, [conflict]) == (1, 1, [])
        assert exercise("fetch", [conflict, b"connection reset", conflict])[:2] == (0, 4)
        assert not any(v in log.read_bytes() for v in (b"secret", b"/Users/", b"article-title", b"aabbccdd"))
        assert not (log.stat().st_mode & 0o077)
        with patch("sync.os.open", side_effect=OSError("log not writable")):
            assert exercise("fetch", [conflict])[:2] == (0, 2)
    print("PASS  引用重试次数、退避、截止时间、凭据脱敏、日志写入失败和禁止重复推送", flush=True)


def advance(origin):
    """Move the temporary bare remote without changing its workspace contents."""
    oid = invoke(origin, "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit-tree", "main^{tree}", "-p", "main", "-m", "other device").strip()
    invoke(origin, "git", "update-ref", "refs/heads/main", oid)
    return oid


def test_clone(client, origin):
    # Only the two fetch paths share a clone. Each invocation runs a real Git process.
    tracking = invoke(client, "git", "rev-parse", "origin/main")
    with patch.object(sync, "ROOT", client), sync.Remote() as panel, sync.Repo("2026") as worker:
        barrier = Barrier(2)

        def read(remote):
            barrier.wait(timeout=10)
            return remote.fetch()

        with ThreadPoolExecutor(2) as pool:
            for i in range(100):
                tip = advance(origin)
                assert list(pool.map(read, (panel, worker))) == [tip, tip], i
        assert invoke(client, "git", "rev-parse", "origin/main") == tracking
        assert not (client / ".local/sync.jsonl").exists(), "parallel fetch unexpectedly retried"
        assert panel.listing()[0]["blocks"] == 16
        assert worker.snapshot()[0] == tip
        print("PASS  同一部分克隆内远端前移 100 轮，两路并发拉取均成功，origin/main 未移动", flush=True)

        # Hold a real Git transaction open against the worker's private ref for one attempt.
        tip = advance(origin)
        with subprocess.Popen(["git", "update-ref", "--stdin"], cwd=client, env={**ENV,**worker.env},
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as holder:
            current = worker.git("rev-parse", worker.ref).stdout.decode().strip()
            holder.stdin.write(f"start\nverify {worker.ref} {current}\nprepare\n")
            holder.stdin.flush()
            assert holder.stdout.readline().strip() == "start: ok"
            assert holder.stdout.readline().strip() == "prepare: ok"

            def release(_delay):
                holder.communicate("abort\n", timeout=10)
                assert holder.returncode == 0

            try:
                with patch("sync.time.sleep", side_effect=release) as pause:
                    assert worker.fetch() == tip
                    assert pause.call_count == 1
            finally:
                if holder.poll() is None:
                    holder.communicate("abort\n", timeout=10)
        rows = [json.loads(x) for x in (client / ".local/sync.jsonl").read_text().splitlines()]
        assert [r["event"] for r in rows] == ["retry", "recovered"]
        assert rows[0]["detail"] == "private_ref"
        print("PASS  真实 Git 临时引用锁竞争，持锁方释放后拉取成功", flush=True)
    assert not invoke(client, "git", "--git-dir=.local/metadata-v1.git", "for-each-ref", "refs/ai4s/")


def test_scheduler(client, origin):
    done = 0
    for workers in (1, 3, 4, 8):
        with ThreadPoolExecutor(2) as pool:
            run = pool.submit(invoke, client, PYTHON, "scripts/run.py", "--execute", "--device", "test",
                              "--workers", str(workers), "--blocks", str(workers))
            while not run.done():
                listing = json.loads(invoke(client, PYTHON, "scripts/monitor.py", "--workspaces"))
                assert not listing[0].get("issue") and not listing[0]["errors"]
            run.result()
        done += workers
        ledger = json.loads(invoke(origin, "git", "show", "main:monitor/progress.json"))
        assert ledger["attempts"] == done == ledger["totals"]["done"]["batches"]
        assert not ledger["totals"]["error"]["batches"] and not ledger["totals"]["running"]["batches"]
        assert len(list((client / ".local").glob("started-*"))) == done
        print(f"PASS  并行 {workers} 个模拟会话并刷新看板，累计 {done} 块，未重复标注", flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请勿使用 python -O 运行测试")
    with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, ENV, clear=True):
        wd = Path(td).resolve()
        test_errors(wd)
        _, origin = fixture(wd, 8000)
        client = wd / "client"
        partial(origin, client)
        test_clone(client, origin)
        test_scheduler(client, origin)
