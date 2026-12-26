"""Explicitly expire abandoned leases through the API, without running a model."""
import argparse
import sys

from common import YEAR
from dbclient import Database


def main():
    p = argparse.ArgumentParser(description="在服务器上回收已过期的任务")
    p.add_argument("--workspace", default=YEAR)
    p.add_argument("--expire", action="store_true", required=True)
    p.add_argument("--apply", action="store_true", required=True)
    args = p.parse_args()
    service = Database(args.workspace)
    service.snapshot()
    print(service.heartbeat()["expired"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
