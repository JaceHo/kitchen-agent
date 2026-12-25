#!/usr/bin/env python3
"""清理板端 data/*.jsonl 里重复/无意义的巡检与界面事件记录。

默认 dry-run 只打印将删除多少行；`--apply` 才改写并先备份为
`*.clean-<ts>.bak`，链式文件（events/audit）自动重算 prev_hash/hash。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kitchen import log_health  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.environ.get(
        "ZAOLING_DATA_DIR", "/maixapp/zaoling/data"))
    ap.add_argument("--apply", action="store_true", help="写盘（默认 dry-run）")
    ap.add_argument("--no-backup", action="store_true", help="不保留 .bak 备份")
    ap.add_argument("--no-ui", action="store_true", help="不清理 ui_events.jsonl")
    args = ap.parse_args()
    report = log_health.compact_data_logs(
        args.data_dir, apply=args.apply, backup=not args.no_backup,
        include_ui=not args.no_ui)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if any(f.get("error") for f in report.get("files", [])):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
