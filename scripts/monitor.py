"""Read-only status by default. Dashboard and ledger are committed with each change."""
import argparse
import json
from html import escape
from urllib.parse import quote
from datetime import datetime, timedelta, timezone
from string import Template

from common import (ROOT, STATE, YEAR, dump, identity, manifest, marker,
                    require, result_path, save, sha, state_path)

BEGIN = "<!-- dashboard:start -->"
END = "<!-- dashboard:end -->"
CHART = "monitor/progress.svg"
NAMES = {"pending": "待领取", "running": "进行中", "done": "已完成", "error": "异常待处理"}


def initial(m):
    return dict(version=1, year=m["year"], identity=identity(m), updated=None,
                tasks={b: dict(count=i["count"], status="pending")
                       for b, i in m["batches"].items()},
                attempts=0, input_tokens=0, output_tokens=0, missing_usage=0)


def totals(s):
    d = {k: {"batches": 0, "papers": 0} for k in NAMES}
    for r in s["tasks"].values():
        group = d[r["status"]]
        group["batches"] += 1
        group["papers"] += r["count"]
    return d


def inspect(s, m):
    require(s["version"] == 1 and s["identity"] == identity(m) and s["year"] == m["year"],
            "工作集、配置或规则版本不同，已停止")
    require(s["tasks"].keys() == m["batches"].keys(), "分块清单与进度不一致")
    expected = {}
    for b, item in s["tasks"].items():
        require(item["count"] == m["batches"][b]["count"], "进度行数不符")
        if item["status"] == "running":
            expected[marker(m["year"], "locks", b)] = dump(item, True)
        elif item["status"] == "error":
            expected[marker(m["year"], "errors", b)] = dump(item, True)
        elif item["status"] == "done":
            expected[result_path(m["year"], b)] = item["sha256"]
        else:
            require(item["status"] == "pending", f"{b} 非法状态")
    require(s["totals"] == totals(s), "进度统计不符")
    return expected


def render(s):
    tasks, d = s["tasks"], totals(s)
    count = sum(t["count"] for t in tasks.values())
    done = d["done"]["papers"]
    header = f"**{done:,} / {count:,} 篇**　·　{done/count:.2%}　·　共 {len(tasks)} 块"
    lines = [header, "", "| 状态 | 块数 | 篇数 |", "|---|---:|---:|"]
    for k in ("done", "running", "pending", "error"):
        lines.append(f"| {NAMES[k]} | {d[k]['batches']} | {d[k]['papers']:,} |")
    return "\n".join(lines)


def dashboard(s, chart=CHART):
    title = "总体进度" if chart == CHART else "工作区进度"
    groups = s["totals"]
    papers = sum(v["papers"] for v in groups.values())
    done = groups["done"]["papers"]
    blocks = {k: v["batches"] for k, v in groups.items()}
    n = len(s["tasks"])
    percent = f"{done / papers:.2%}"
    updated = "尚未开始"
    if s["updated"] is not None:
        stamp = datetime.fromtimestamp(s["updated"], timezone(timedelta(hours=8)))
        updated = f"更新于 {stamp:%Y-%m-%d %H:%M} 北京时间"
    summary = (f"{title} {percent}，已标注 {done:,} / {papers:,} 篇，"
               f"已完成 {blocks['done']} / {n} 块，进行中 {blocks['running']} 块，"
               f"待领取 {blocks['pending']} 块，异常 {blocks['error']} 块。{updated}")
    template = Template((ROOT / "scripts" / "progress.svg.in").read_text(encoding="utf-8"))
    svg = template.substitute(title=title, summary=summary, updated=updated, percent=percent,
                              labeled=f"{done:,}", papers=f"{papers:,}", total=n, **blocks)
    image = svg.encode()
    # Version the image URL so a reload after a new commit shows the new totals.
    return image, f"![{summary}]({quote(chart)}?v={sha(image)[:12]})"


def board(s, readme, others=()):
    """Recompute all displayed totals at one commit, never from a local cached branch."""
    s["totals"] = totals(s)
    text = readme.decode()
    require(text.count(BEGIN) == text.count(END) == 1 and text.index(BEGIN) < text.index(END),
            "README 看板标记异常")
    head, tail = text.split(BEGIN)[0], text.split(END)[1]
    states = {x["year"]: x for x in others}
    states[s["year"]] = s
    all_tasks = {(name, b): t for name, state in states.items() for b, t in state["tasks"].items()}
    overall = dict(tasks=all_tasks, updated=max((x["updated"] or 0 for x in states.values())) or None)
    overall["totals"] = totals(overall)
    image, markdown = dashboard(overall)
    files = {state_path(s["year"]): dump(s, True), CHART: image}
    sections = [markdown]
    for name, state in sorted(states.items()):
        path = f"monitor/workspaces/{name}/progress.svg"
        files[path], picture = dashboard(state, path)
        done = state["totals"]["done"]
        line = f'工作区 {escape(name)}　·　{done["batches"]:,} / {len(state["tasks"]):,} 块'
        sections.append(f'<details>\n<summary>{line}</summary>\n\n{picture}\n\n</details>')
    files["README.md"] = (head + BEGIN + "\n\n" + "\n\n".join(sections) + "\n\n" + END + tail).encode()
    return files


def main():
    p = argparse.ArgumentParser(description="默认仅读本地快照")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--init", action="store_true", help="为新工作区创建本地进度")
    g.add_argument("--remote", action="store_true", help="只读查询 origin/main")
    g.add_argument("--workspaces", action="store_true", help="从远端 data/ 读取可用工作区")
    p.add_argument("--workspace", default=YEAR)
    a = p.parse_args()
    if a.workspaces:
        from sync import Remote
        with Remote() as remote:
            print(json.dumps(remote.listing(), ensure_ascii=False))
        return
    if a.remote:
        from sync import Repo
        with Repo(a.workspace) as repo:
            _, s = repo.snapshot()
    else:
        m = manifest(a.workspace)
        ledger = ROOT / state_path(a.workspace)
        if a.init:
            require(not ledger.exists(), "已初始化，禁止覆盖")
            for sub in ("results", "monitor/locks", "monitor/errors", "monitor/usage"):
                require(not any((ROOT / sub / a.workspace).glob("*.json*")), "工作区已有任务记录")
            s = initial(m)
            paths = [ROOT / STATE, *(ROOT / "monitor/workspaces").glob("*/progress.json")]
            others = [json.loads(path.read_bytes()) for path in paths if path.is_file()]
            for path, data in board(s, (ROOT / "README.md").read_bytes(), others).items():
                save(ROOT / path, data)
        else:
            s = json.loads(ledger.read_bytes())
            inspect(s, m)
    print(("远端 main" if a.remote else "本地快照") + " · " + a.workspace + "\n" + render(s))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        import sys
        sys.exit(str(exc))
