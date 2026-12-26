"""Local preparation only. Split raw records without filtering or rewriting fields."""
import argparse
import hashlib
import tempfile
from pathlib import Path
from itertools import islice

from common import ROOT, YEAR, SIZE, dump, manifest, records, require, save, sha, workspace


def index(folder, name):
    blocks = sorted(folder.glob("*.jsonl"), key=lambda p: int(p.stem))
    require(blocks, "没有分块")
    h = hashlib.sha256()
    entries = {}
    total = 0
    for i, path in enumerate(blocks, 1):
        require(path.name == f"{i:03d}.jsonl", "分块文件须从 001.jsonl 连续编号")
        data = path.read_bytes()
        count = len(data.splitlines())
        require(0 < count <= SIZE and (count == SIZE or i == len(blocks)), f"请按每块 {SIZE} 行分块")
        entries[path.stem] = dict(count=count, first=total+1, stride=1, bytes=len(data), sha256=sha(data))
        h.update(data)
        total += count
    target = folder / "manifest.json"
    require(not target.exists(), "清单已存在，不覆盖")
    save(target, dump(dict(year=name, count=total, size=SIZE, layout="sequential",
                           source_sha256=h.hexdigest(), batches=entries), True))


def split(source, name=YEAR):
    folder = ROOT / "data" / workspace(name)
    require(not folder.exists(), f"{folder} 已存在，请换用新工作区")
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp, source.open("rb") as f:
        stage = Path(tmp) / name
        stage.mkdir()
        i = 1
        while True:
            block = list(islice(f, SIZE))
            if not block:
                break
            (stage / f"{i:03d}.jsonl").write_bytes(b"".join(block))
            i += 1
        index(stage, name)
        stage.rename(folder)


def verify(source=None, name=YEAR):
    m = manifest(name)
    original = [None] * m["count"]
    for b, entry in m["batches"].items():
        for i, line in enumerate(records(b, m)):
            row = entry["first"] + i * entry["stride"] - 1
            require(0 <= row < len(original) and original[row] is None, "分块行号不符")
            original[row] = line
    h = hashlib.sha256()
    for line in original:
        require(line is not None, "分块遗漏记录")
        h.update(line)
    require(h.hexdigest() == m["source_sha256"], "分块校验值不符")
    if source:
        with Path(source).open("rb") as f:
            for line in original:
                require(line == f.readline(), "源文件内容不一致")
            require(not f.read(1), "源文件存在额外记录")
    return dict(blocks=len(m["batches"]), papers=m["count"], sha256=h.hexdigest())


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="本地按行分块，不筛选、不改写数据")
    p.add_argument("--workspace", default=YEAR)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--create", type=Path, metavar="SOURCE")
    g.add_argument("--index", action="store_true", help="为已有的顺序分块生成清单")
    g.add_argument("--verify", action="store_true")
    p.add_argument("--source", type=Path)
    a = p.parse_args()
    if a.create:
        split(a.create, a.workspace)
    if a.index:
        index(ROOT / "data" / workspace(a.workspace), a.workspace)
    print(dump(verify(a.create or a.source, a.workspace)).decode().strip())
