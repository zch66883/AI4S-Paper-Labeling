"""Read-only program resources and per-user scheduler state are separate."""
import hashlib
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# CLI checkouts remain isolated. The signed application is read-only, including during updates.
BUNDLED = ROOT.name == "client" and ROOT.parent.name == "Resources" and ROOT.parents[1].name == "Contents"
HOME = Path.home() / "Library/Application Support/AI4S-Paper-Labeling" if BUNDLED else ROOT
LOCAL = HOME / ".local"
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
YEAR = CONFIG["year"]  # Default and location of the original ledger.
# The hashed config is shared with historical 500-row workspaces.
LEGACY_SIZE = CONFIG["batch_size"]
SIZE = 300
RULE = ROOT / "rules" / CONFIG["rules"]
PROMPT = ROOT / "rules" / "标注提示词.md"
STATE = "monitor/progress.json"


def require(ok, why):
    if not ok:
        raise ValueError(why)


def workspace(name):
    require(isinstance(name, str) and name.strip() == name and name and
            not name.startswith((".", "-")) and not any(
                c in name for c in "/\\:*?[]") and name.isprintable(), "工作区名称无效")
    return name


def upload_workspace(name):
    """Names accepted from external publishers, including years and named collections."""
    require(len(workspace(name)) <= 64 and name[0].isalnum()
            and all(c.isalnum() or c in "._-" for c in name), "上传工作区名称无效")
    return name


def state_path(name):
    return STATE if name == YEAR else f"monitor/workspaces/{workspace(name)}/progress.json"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def dump(obj, pretty=False):
    return (json.dumps(obj, ensure_ascii=False, allow_nan=False,
                       indent=2 if pretty else None) + "\n").encode()


def save(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
    os.replace(f.name, path)


def manifest(name=YEAR, raw=None):
    path = ROOT / "data" / workspace(name) / "manifest.json"
    if raw is None:
        require(path.is_file(), f"工作区 {name} 缺少 manifest.json")
        raw = path.read_bytes()
    m = json.loads(raw)
    require(m["year"] == name and m["size"] in (SIZE, LEGACY_SIZE), "配置与分块清单不符")
    blocks = m["batches"]
    require(blocks and list(blocks) == [f"{i+1:03d}" for i in range(len(blocks))], "块编号不连续")
    require(all(0 < b["count"] <= m["size"] for b in blocks.values()) and
            sum(i["count"] for i in blocks.values()) == m["count"], "块大小与清单不符")
    m["_digest"] = sha(raw)
    return m


def identity(m):
    h = hashlib.sha256(bytes.fromhex(m["_digest"]))
    for p in [ROOT / "config.json", RULE, PROMPT]:
        h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def records(batch, m, data=None):
    info = m["batches"][batch]
    if data is None:
        data = (ROOT / "data" / m["year"] / (batch + ".jsonl")).read_bytes()
    require(sha(data) == info["sha256"], f"{batch} 数据校验失败")
    lines = data.splitlines(keepends=True)
    require(len(lines) == info["count"], f"{batch} 行数错误")
    return lines


def result_path(name, b):
    return f"results/{workspace(name)}/{b}.jsonl"


def marker(name, kind, b):
    return f"monitor/{kind}/{workspace(name)}/{b}.json"
