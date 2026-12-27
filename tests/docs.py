"""Require the current release handoff, user workflow, and a static, data-free README."""
import json
from pathlib import Path
import re
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]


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
    body = text.partition("\n## 发布记录\n")[0]
    for filename in ("subbatches", "database", "queue_rules", "recovery", "workset", "automatic_access", "live_upload", "local_demo", "enrollment","folder_import","import_desktop",
                     "board", "cache_lifecycle", "sync_concurrency", "desktop", "offline", "update","continuity","real_timing","deadline","bundle"):
        require(f"tests/{filename}.py" in body and (ROOT/f"tests/{filename}.py").is_file(),
                "发布测试缺少 "+filename)
    require("--retry-errors" not in body and "monitor/progress.svg" not in body,
            "交接手册含过时的重试或看板操作")


def check_reader(text):
    begin, end = "<!-- dashboard:start -->", "<!-- dashboard:end -->"
    require(text.count(begin)==text.count(end)==1 and text.index(begin)<text.index(end), "软件入口标记有误")
    area = text.split(begin)[1].split(end)[0]
    require("releases/latest/download/AI4S-Paper-Labeling-macOS.zip" in area, "缺少用户下载入口")
    for word in ("已连接", "未连接", "复制本机公钥", "导入接入文件", "持续领取", "当前工作区", "指定块数", "定时领取", "截止时间", "论文导入", "开始监控", "手动上传尾块", "停止监控",
                 "首次", "第二次", "默认跳过", "勾选「异常」", "等待新数据", "复选框", "开始标注", "自动更新", "进度看板", "(AGENTS.md)"):
        require(word in text, "缺少用户说明 "+word)
    for old in ("git clone", "gh auth", "monitor/progress", "--retry-errors", "重试异常块开关", "圆形 ▶", "接续顺序", "git push"):
        require(old not in text, "用户指南含过时步骤 "+old)


def check_links(path):
    text=path.read_text()
    links = re.findall(r"\]\(([^)]+)\)",text) + re.findall(r'<img src="([^"]+)"',text)
    for link in links:
        if link.startswith(("https://","http://","#")):
            continue
        target = (path.parent / unquote(link.split("#")[0])).resolve()
        require(target.exists() and ROOT in target.parents, f"链接错误 {link}")
    for word in ("/Users/", "BEGIN OPENSSH PRIVATE KEY", "BEGIN RSA PRIVATE KEY"):
        require(word not in text, "发现个人路径或私钥内容")


if __name__ == "__main__":
    version = json.loads((ROOT/"desktop/version.json").read_bytes())
    check_handoff((ROOT/"AGENTS.md").read_text(),version)
    check_reader((ROOT/"README.md").read_text())
    for path in ("AGENTS.md","README.md","uploader/README.md","server/交接与切换.md","rules/输出格式.md"):
        check_links(ROOT/path)
    print("PASS  发布手册、构建号、客户端接入流程、下载入口、图片和文档链接")
