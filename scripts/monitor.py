"""Read progress from the service. Local import helpers never write to a remote."""
import argparse
import json
from common import YEAR, dump, identity, marker, require, result_path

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


def main():
    from dbclient import listing
    p = argparse.ArgumentParser(description="只读查询标注服务器")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--remote", action="store_true", help="查询指定工作区（默认）")
    g.add_argument("--workspaces", action="store_true", help="列出服务器工作区")
    p.add_argument("--workspace", default=YEAR)
    a = p.parse_args()
    rows = listing()
    if a.workspaces:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        row = next((r for r in rows if r["name"] == a.workspace), None)
        require(row, "未找到指定的数据库工作区")
        print(json.dumps(row, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        import sys
        sys.exit(str(exc))
