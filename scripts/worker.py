"""Start a standalone scheduler from a macOS/Linux terminal. No supervising LLM."""
import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import CONFIG, ROOT, YEAR, dump, require, save
from run import INFO, LOCAL, LOCK, acquire, check_login, codex_executable, flush_pending
from resilience import archived_results, check_storage
from dbclient import Database
from tunnel import ensure_tunnel


BEIJING = timezone(timedelta(hours=8), "北京时间")


def metadata():
    return json.loads(INFO.read_bytes()) if INFO.exists() else {}


def command(device, workers, batches, workspace, owner, current_only=False, deadline=None,
            errors_first=False, stop_on_refresh=False, follow=False):
    limit = ["--current-only"] if current_only else (
        ["--until-empty"] if batches is None else ["--blocks", str(batches)])
    if deadline is not None:
        limit = ["--deadline", str(deadline)]
    if errors_first:
        limit.append("--errors-first")
    if stop_on_refresh:
        limit.append("--stop-on-refresh")
    if follow:
        limit.append("--follow")
    if owner:
        limit.extend(["--owner-pid", str(owner)])
    return [sys.executable, "-E", "-s", "-B", "-u", str(ROOT / "scripts" / "run.py"),
            "--device", device, "--workspace", workspace, "--workers", str(workers), *limit, "--execute"]


def start(device, workers, batches=None, workspace=YEAR, owner=None, current_only=False,
          deadline=None, errors_first=False, stop_on_refresh=False, follow=False):
    require(not follow or batches is None, "指定块数模式不能同时等待新数据")
    require(deadline is None or (batches is None and not current_only), "定时领取不能同时指定其他模式")
    require(deadline is None or time.time() < deadline <= 253402214400, "请设置有效且尚未到达的截止时间。")
    require(not current_only or batches is None, '当前工作区模式不能同时指定块数')
    require(batches is None or batches > 0, "块数应大于零")
    require(workers > 0, "并发数应大于零")
    LOCAL.mkdir(mode=0o700, exist_ok=True)
    with LOCK.open("a+b") as lock:
        require(acquire(lock), "本目录已有调度器，未重复启动")
        check_storage(LOCAL)
        ensure_tunnel()
        service = Database(workspace, device)
        device = service.device
        check_login(codex_executable())
        service.snapshot(timeout=8)
        require(deadline is None or deadline > time.time(), "连接期间已到截止时间，未启动领取。")
        (LOCAL / ("STOP-" + device)).unlink(missing_ok=True)
        label = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        log = LOCAL / ("scheduler-" + label + ".log")
        # The child inherits the lock, but no terminal or parent output pipes.
        # Exiting releases the lock, even if the process was killed unexpectedly.
        with log.open("xb") as stream:
            args = command(device, workers, batches, workspace, owner, current_only, deadline,
                           errors_first, stop_on_refresh, follow)
            child = subprocess.Popen(args, cwd=ROOT,
                                     stdin=subprocess.DEVNULL, stdout=stream,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     env=dict(os.environ, AI4S_SCHEDULER_FD=str(lock.fileno())),
                                     pass_fds=(lock.fileno(),))
        save(INFO, dump(dict(device=device, workers=workers, batches=batches, pid=child.pid, log=log.name,
                             workspace=workspace, owner=owner, currentOnly=current_only, deadline=deadline,
                             errorsFirst=errors_first, stopOnRefresh=stop_on_refresh, follow=follow)))
        how = "仅当前工作区" if current_only else (
            "持续跨区领取" if batches is None else f"跨区合计最多领取 {batches} 块")
        if deadline is not None:
            how = "跨工作区领取至北京时间 " + datetime.fromtimestamp(deadline, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        if errors_first:
            how += "，各工作区内先处理异常块"
        if follow:
            how += "，空闲时等待新数据"
        if stop_on_refresh:
            how += "，周额度增加时停领"
        print(f"已启动独立调度进程 {child.pid}，工作区 {workspace}，设备 {device}，并发 {workers}，{how}。")
        print(f"日志 {log}")


def recover():
    """Deliver only previously validated reports, without login, a new claim or a model."""
    if not LOCAL.is_dir():
        return
    with LOCK.open("a+b") as lock:
        if acquire(lock):
            if any((LOCAL / "outbox").glob("*.json")):
                ensure_tunnel()
            flush_pending()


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
        due = info.get("deadline") is not None and time.time() >= info["deadline"]
        closing = flag.exists() or due
        phase = ("正在收尾" if closing else "运行中") if running else "已停止"
        state = LOCAL / "run-state.json"
        if running and not closing and state.exists():
            current = json.loads(state.read_bytes())
            if current.get("pid") == info["pid"]:
                phase = {"waiting":"等待服务器重连", "offline":"离线，等待网络恢复",
                         "cooldown":"暂停领取", "probe":"单 Agent 试领", "delivering":"核对待提交结果",
                         "quota_check":"正在核对周额度", "revisit":"等待任务交回", "listening":"等待新数据",
                         "model_wait":"等待模型服务恢复"}.get(current["phase"], phase)
                if current.get("processingErrors") and current["phase"] == "running":
                    phase = "正在处理异常块"
        print(f"{phase}　设备 {info['device']}　并发 {info['workers']}")
        if running and closing:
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
    p = argparse.ArgumentParser(description="本机后台调度。仅 start 会领取并标注，recover 只核对上次待提交结果，默认只看状态")
    p.add_argument("action", nargs="?", default="status", choices=("start", "status", "stop", "recover", "archived"))
    p.add_argument("--claim", help="归档的原领取号，仅用于 archived 离线导出")
    p.add_argument("--output", type=Path, help="保存归档标注结果的全新 JSONL 路径")
    p.add_argument("--device", help="默认使用工作区授权的设备代号")
    p.add_argument("--workers", type=int, default=CONFIG["default_workers"])
    p.add_argument("--workspace", default=YEAR, help="起始工作区，自动接续后续工作区")
    p.add_argument("--owner-pid", type=int, help=argparse.SUPPRESS)
    p.add_argument("--errors-first", action="store_true", help="在每个工作区内先处理本轮开始时已有的异常块")
    p.add_argument("--follow", action="store_true", help="空闲时等待新数据，直到停止或到达截止时间")
    p.add_argument("--stop-on-refresh", action="store_true", help="每次新领取前比较周剩余额度，增加时停领并收尾")
    limits = p.add_mutually_exclusive_group()
    limits.add_argument("--deadline", type=int, help="截止时刻的 Unix 秒数，到点停止跨区补领")
    limits.add_argument("--current-only", action="store_true", help="只处理当前工作区")
    limits.add_argument("--blocks", dest="batches", type=int, metavar="N",
                        help="本机本次最多领取的总块数，省略时持续领取")
    limits.add_argument("--batches", type=int, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.action == "archived":
        return archived_results(LOCAL, args.claim, args.output)
    if args.claim is not None or args.output is not None:
        p.error("--claim 与 --output 只用于 archived")
    if args.action == "start":
        start(args.device, args.workers, args.batches, args.workspace, args.owner_pid,
              args.current_only, args.deadline, args.errors_first, args.stop_on_refresh, args.follow)
    elif args.action == "recover":
        recover()
    else:
        status(args.action == "stop")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"后台调度失败。{exc}")
