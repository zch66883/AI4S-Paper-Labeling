"""Check the handoff for a release and refresh the real README in memory only."""
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from monitor import BEGIN, END, board, totals


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def check_handoff(text, version):
    expected = f'### v{version["version"]}（构建 {version["build"]}）'
    _, separator, history = text.partition("\n## 发布记录\n")
    latest = re.split(r"\n#{2,3} ", history.strip(), maxsplit=1)[0]
    require(separator and latest.splitlines()[:1] == [expected],
            f"请先更新 AGENTS.md 的发布记录，首条应为 {expected}")
    for field in ("变更", "兼容", "验证"):
        require(re.search(rf"^- {field}\s+\S", latest, re.MULTILINE),
                f"AGENTS.md 最新发布记录缺少「{field}」说明")


def check_dashboard(readme):
    require(readme.count(BEGIN) == readme.count(END) == 1 and readme.index(BEGIN) < readme.index(END),
            "README.md 应保留唯一且顺序正确的看板标记")
    head, tail = readme.split(BEGIN)[0], readme.split(END)[1]
    require("\n## " not in head, "请将进度放在 README 正文之前")
    require("(AGENTS.md)" in tail, "README 缺少交接文档入口")

    def state(name, count, status):
        data = dict(year=name, updated=None, tasks={"001": dict(count=count, status=status)})
        data["totals"] = totals(data)
        return data

    # Identical block numbers in two workspaces. The shorter block must be
    # weighted by paper count, not treated as half the total paper count.
    a, b = state("2026", 300, "done"), state("测试 2027", 100, "running")
    files = board(a, readme.encode(), [b])
    first = files["README.md"].decode()
    require(first.startswith(head + BEGIN) and first.endswith(END + tail), "刷新进度改变了正文")
    area = first.split(BEGIN)[1].split(END)[0]
    require("75.00%" in area and "300 / 400 篇" in area, "总进度的篇数或比例错误")
    require(area.count("<summary>工作区 ") == 2 and area.count("<details>") == 2,
            "两个工作区应分别可展开")
    for ws in (a, b):
        name = ws["year"]
        path = f"monitor/workspaces/{name}/progress.svg"
        require(f"工作区 {name}" in area and path in files and quote(path) in area,
                f"缺少 {name} 的分区进度图或链接")
    b["tasks"]["001"]["status"] = "done"
    second = board(b, files["README.md"], [a])["README.md"].decode()
    require("100.00%" in second and "400 / 400 篇" in second, "切换工作区后未刷新总进度")
    require(second.startswith(head + BEGIN) and second.endswith(END + tail),
            "第二次刷新改变了 README 正文")
    require(board(a, second.encode(), [b])["README.md"] == second.encode(), "相同状态重复刷新产生差异")


if __name__ == "__main__":
    version = json.loads((ROOT / "desktop/version.json").read_bytes())
    check_handoff((ROOT / "AGENTS.md").read_text(encoding="utf-8"), version)
    print("PASS  交接文档的版本、构建号与发布记录")
    check_dashboard((ROOT / "README.md").read_text(encoding="utf-8"))
    print("PASS  分区展开、按篇加权、切换工作区与重复刷新保留正文")
