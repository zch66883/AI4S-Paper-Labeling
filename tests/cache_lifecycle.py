"""Ticket-scoped cleanup tests and runtime boundary checks. No external network."""
import ast
import json
from pathlib import Path
import sys
import tempfile
import uuid
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"scripts"),str(ROOT/"desktop")]
from build import SCRIPTS, RULES, UPLOADER, stage_client
from common import dump
import run


def test_local(root):
    root = root / "inflight"
    root.mkdir()
    for case in ("success", "mismatch", "foreign", "link", "recordlink"):
        t = dict(batch="001", claim=uuid.uuid4().hex)
        name = "sandbox"
        d = root/t["claim"]
        d.mkdir()
        record = d/"ticket.json"
        record.write_bytes(dump(dict(workspace=name, **t)))
        answer = d/"answer-1.jsonl"
        answer.write_bytes(b"receipt")
        if case == "mismatch":
            assert not run.cleanup_receipts(t, "another")
            assert answer.is_file()
        if case == "success":
            assert run.cleanup_receipts(t, name) and not d.exists()
        if case == "foreign":
            (d/"unrelated").write_bytes(b"private")
            assert not run.cleanup_receipts(t, name)
            assert (d/"unrelated").read_bytes()==b"private"
        if case == "link":
            d.rename(root/"other")
            d.symlink_to(root/"other")
            assert not run.cleanup_receipts(t, name)
            assert answer.is_file()
        if case == "recordlink":
            record.rename(root/"record")
            record.symlink_to(root/"record")
            assert not run.cleanup_receipts(t, name) and answer.is_file()
    assert not run.cleanup_receipts({"claim":"../outside"}, "sandbox")
    print("PASS  清理本次临时回执，保留其他工作区、陌生文件和软链接目标")


def test_resources(root):
    stage_client(root)
    files = {f.relative_to(root/"client").as_posix() for f in (root/"client").rglob("*") if f.is_file()}
    expected = {"config.json"} | {"scripts/"+s+".py" for s in SCRIPTS} | {"rules/"+s for s in RULES}
    expected |= {"uploader/"+s+".py" for s in UPLOADER}
    assert files == expected
    for rel in files:
        src = (root/"client"/rel).read_bytes()
        assert src == (ROOT/rel).read_bytes()
        if rel.endswith(".py"):
            tree = ast.parse(src)
            # The standalone importer's module name is also a Git verb.
            # Only exempt the literal in its own sys.modules registration.
            module_names = {id(node.slice) for node in ast.walk(tree)
                            if rel == "uploader/push.py" and isinstance(node, ast.Subscript)
                            and isinstance(node.ctx, ast.Store) and ast.unparse(node.value)=="sys.modules"}
            for node in ast.walk(tree):
                if isinstance(node,ast.ImportFrom):
                    assert node.module not in ("sync","cache")
                if isinstance(node,ast.Constant):
                    if id(node) in module_names and node.value == "push":
                        continue
                    assert node.value not in ("git", "git-lfs", "push", "gc", "fetch", "origin/main")
    assert json.loads((root/"client/config.json").read_bytes())["batch_size"] == 500
    print("PASS  安装包仅含声明的运行文件，调度、看板、领取、结算均无 Git 路径")


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp, patch.object(run, "LOCAL", Path(tmp)):
        test_local(Path(tmp))
        test_resources(Path(tmp))
