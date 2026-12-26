"""Start a standalone scheduler from a macOS/Linux terminal. No supervising LLM."""
import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path

from common import CONFIG, ROOT, YEAR, dump, require, save
from run import INFO, LOCAL, LOCK, acquire, codex_executable
from sync import Repo



def metadata():
    return json.loads(INFO.read_bytes()) if INFO.exists() else {}


def command(device, workers, batches, workspace, retry, owner):
    limit = ["--until-empty"] if batches is None else ["--blocks", str(batches)]
    if retry:
        limit.append("--retry-errors")
    if owner:
        limit.extend(["--owner-pid", str(owner)])
    return [sys.executable, "-u", str(ROOT / "scripts" / "run.py"),
            "--device", device, "--workspace", workspace, "--workers", str(workers), *limit, "--execute"]


def start(device, workers, batches=None, workspace=YEAR, retry=False, owner=None):
    require(batches is None or batches > 0, "块数应大于零")
    require(workers > 0, "并发数应大于零")
    LOCAL.mkdir(mode=0o700, exist_ok=True)
    with LOCK.open("a+b") as lock:
        require(acquire(lock), "本目录已有调度器，未重复启动")
        device = device or metadata().get("device") or "node-" + uuid.uuid4().hex[:8]
        require(re.fullmatch("[A-Za-z0-9_-]{1,32}", device), "请使用简短的匿名设备代号")
        codex_executable()
        Repo(workspace)  # Check local Git setup before detaching. No remote write.
        (LOCAL / ("STOP-" + device)).unlink(missing_ok=True)
        label = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        log = LOCAL / ("scheduler-" + label + ".log")
        # The child inherits the lock, but no terminal or parent output pipes.
        # Exiting releases the lock, even if the process was killed unexpectedly.
        with log.open("xb") as stream:
            child = subprocess.Popen(command(device, workers, batches, workspace, retry, owner), cwd=ROOT,
                                     stdin=subprocess.DEVNULL, stdout=stream,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     env=dict(os.environ, AI4S_SCHEDULER_FD=str(lock.fileno())),
                                     pass_fds=(lock.fileno(),))
        save(INFO, dump(dict(device=device, workers=workers, batches=batches, pid=child.pid, log=log.name,
                             workspace=workspace, retry=retry, owner=owner)))
        how = "持续领取" if batches is None else f"最多领取 {batches} 块"
        print(f"已启动独立调度进程 {child.pid}，工作区 {workspace}，设备 {device}，并发 {workers}，{how}。")
        print(f"日志 {log}")


def status(stop=False):
    if not LOCK.exists():
        print("本机未启动后台调度器。")
        return
    with LOCK.open("rb") as lock:
        running = not acquire(lock)
        info = metadata()
        if not info:
            print("本机暂无运行记录。")
            return
        flag = LOCAL / ("STOP-" + info["device"])
        if stop and running:
            flag.touch()
        phase = ("正在收尾" if flag.exists() else "运行中") if running else "已停止"
        state = LOCAL / "run-state.json"
        if running and not flag.exists() and state.exists():
            current = json.loads(state.read_bytes())
            if current.get("pid") == info["pid"] and current["phase"] == "waiting":
                phase = "等待同步"
            if current.get("pid") == info["pid"] and current["phase"] == "maintenance":
                phase = "整理本机缓存"
        print(f"{phase}　设备 {info['device']}　并发 {info['workers']}")
        if running and flag.exists():
            print("不再补领，等待已领取任务结束。")
        if not info.get("log"):
            return
        path = LOCAL / Path(info["log"]).name
        if path.exists():
            print("日志", path)
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - 8192))
                print("\n".join(f.read().decode(errors="replace").splitlines()[-6:]))


def main():
    p = argparse.ArgumentParser(description="本机后台调度。仅 start 会领取并标注，默认只看状态")
    p.add_argument("action", nargs="?", default="status", choices=("start", "status", "stop"))
    p.add_argument("--device", help="不填则生成并沿用本机匿名代号")
    p.add_argument("--workers", type=int, default=CONFIG["default_workers"])
    p.add_argument("--workspace", default=YEAR)
    p.add_argument("--owner-pid", type=int, help=argparse.SUPPRESS)
    p.add_argument("--retry-errors", action="store_true", help="允许处理启动时已有的异常块")
    limits = p.add_mutually_exclusive_group()
    limits.add_argument("--blocks", dest="batches", type=int, metavar="N",
                        help="本机本次最多领取的总块数，省略时持续领取")
    limits.add_argument("--batches", type=int, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.action == "start":
        start(args.device, args.workers, args.batches, args.workspace, args.retry_errors, args.owner_pid)
    else:
        status(args.action == "stop")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"后台调度失败。{exc}")
