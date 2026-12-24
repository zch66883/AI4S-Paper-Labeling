"""Position-based model JSONL and three-field output, scoped to one block."""
import argparse
import json
import re
from pathlib import Path
from common import ROOT, YEAR, RULE, PROMPT, dump, manifest, records, require

REPAIR_LIMIT = 10
REPAIR = ROOT / "rules" / "补标提示词.md"
EXCLUDE = "排除"


def vocabulary():
    v = {x: None for x in ("AI", "AI4S", "SCI")}
    # F4 is also listed under F6. Its flat label requires AI4S on either path.
    shared = {("自主实验室", "科学智能体")}
    parent = "AI"
    topics, rules = RULE.read_text(encoding="utf-8").split("## 论文标注规则", 1)
    for line in topics.splitlines():
        if line.startswith("### "):
            code, parent = line.split()[1:]
            require(parent not in v, "词表重复或空项")
            v[parent] = "AI4S" if code.startswith("F") else "SCI"
        elif line.startswith(("- ", "**核心学科**")):
            names = line.removeprefix("- ").removeprefix("**核心学科**").strip()
            for term in names.split("、"):
                if (parent, term) in shared and v.get(term) == "AI4S":
                    shared.remove((parent, term))
                    continue
                require(term and term not in v, "词表重复或空项")
                v[term] = parent
    require(not shared and len(v) == 337, "v1.6 固定词或共享标签不符")
    # Use the same six names as the instructions sent to both model calls.
    first_step = rules.split("### 1．", 1)[1].split("### 2．", 1)[0]
    types = re.findall(r"^- \*\*([^*\n]+)\*\*", first_step, re.MULTILINE)
    require(len(types) == len(set(types)) == 6 and EXCLUDE not in types and not set(types).intersection(v),
            "文献类型应为六个互不重复、独立于主题的名称")
    return v, frozenset(types)


VOCAB, ARTICLE_TYPES = vocabulary()


def inputs(batch, m, raw=None):
    # Keep the original ID for output and the complete record for both model calls.
    return [(paper.get("id"), paper) for paper in map(json.loads, records(batch, m, raw))]


def make_input(rows, errors=None):
    indexes = sorted(errors) if errors is not None else range(1, len(rows)+1)
    instructions = [RULE.read_text(encoding="utf-8").strip(),
                    PROMPT.read_text(encoding="utf-8").format(count=len(indexes)).strip()]
    if errors is not None:
        instructions.append(REPAIR.read_text(encoding="utf-8").format(count=len(indexes)).strip())
    body = []
    for i in indexes:
        _, paper = rows[i-1]
        entry = [i, paper]
        if errors is not None:
            entry.append(errors[i])
        body.append(json.dumps(entry, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    return ("\n\n".join(instructions) + "\n" + "\n".join(body) + "\n").encode()


def check(item, key, expected):
    require(isinstance(item, dict) and set(item) == {key, "fixed", "dynamic"}, "字段异常")
    require(type(item[key]) is type(expected) and item[key] == expected, f"{key} 不匹配")
    for values in (item["fixed"], item["dynamic"]):
        require(isinstance(values, list) and all(
            isinstance(t, str) and t and t == t.strip() and t not in ("-", "[]")
            and not any(c in t for c in "|、\r\n") for t in values), "标签格式错误")
        require(len(values) == len(set(values)), "同列标签重复")
    fixed = item["fixed"]
    # An omitted type must never become an accidental exclusion. Only the final
    # file uses two empty arrays, after the model explicitly selected 排除.
    if (key == "index" and fixed == [EXCLUDE]) or (key == "id" and not fixed):
        require(not item["dynamic"], "排除项的 dynamic 必须为空")
    else:
        require(len(ARTICLE_TYPES.intersection(fixed)) == 1, "fixed 须含且仅含一个词表中的文献类型")
        require(key == "index" or fixed[0] in ARTICLE_TYPES, "文献类型须在 fixed 首位")
        require(ARTICLE_TYPES.isdisjoint(item["dynamic"]), "文献类型只能写入 fixed")
        for term in fixed:
            if term in ARTICLE_TYPES:
                continue
            require(term in VOCAB, "含表外固定标签")
            require(not VOCAB[term] or VOCAB[term] in fixed, f"缺少父标签 {VOCAB[term]}")
    dump(item)  # Reject unencodable strings before considering this position valid.


def partition(raw, indexes):
    """Only requested, unambiguous positions can be accepted; count each bad paper once."""
    errors = dict.fromkeys(indexes, "缺失或 JSON 无法解析")
    good, seen = {}, set()
    for line in raw.splitlines():
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        i = obj.get("index") if isinstance(obj, dict) else None
        if type(i) is not int or i not in indexes:
            continue
        if i in seen:
            good.pop(i, None)
            errors[i] = "块内位置重复"
            continue
        seen.add(i)
        try:
            check(obj, "index", i)
        except ValueError as exc:
            errors[i] = str(exc)[:80]
        else:
            good[i] = obj
            errors.pop(i)
    return good, errors


def annotate(rows, call):
    good, errors = partition(call(make_input(rows)), range(1, len(rows)+1))
    require(len(errors) <= REPAIR_LIMIT, f"异常 {len(errors)} 篇，超过 {REPAIR_LIMIT} 篇，整块失败")
    if errors:
        fixed, remaining = partition(call(make_input(rows, errors)), errors)
        require(not remaining, f"补标后仍有 {len(remaining)} 篇异常，整块失败")
        good.update(fixed)
    results = []
    for i, (paper_id, _) in enumerate(rows, 1):
        fixed = good[i]["fixed"]
        labels = [] if fixed == [EXCLUDE] else sorted(fixed, key=lambda t: t not in ARTICLE_TYPES)
        results.append(dict(id=paper_id, fixed=labels, dynamic=good[i]["dynamic"]))
    return results


def encode(items):
    return b"".join(map(dump, items))


def validate(raw, ids):
    lines = raw.splitlines()
    require(len(lines) == len(ids), "结果行数不符")
    for line, paper_id in zip(lines, ids):
        check(json.loads(line), "id", paper_id)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="本地逐行比对结果和输入块")
    p.add_argument("block")
    p.add_argument("file", type=Path)
    p.add_argument("--workspace", default=YEAR)
    args = p.parse_args()
    rows = inputs(args.block, manifest(args.workspace))
    validate(args.file.read_bytes(), [i for i, _ in rows])
    print("通过", len(rows), "行")
