#!/usr/bin/env python3
"""灶灵 ZaoLing 日志修复工具：清理 JSONL 中 NUL 空洞/坏行并重链（先备份）。

用法：
  python3 scripts/repair_logs.py --data-dir data            # 只检查（默认 dry-run）
  python3 scripts/repair_logs.py --data-dir data --apply    # 备份 + 原子修复
  python3 scripts/repair_logs.py --data-dir /maixapp/zaoling/data --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import log_health  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="修复灶灵 JSONL 日志（NUL 空洞 / 坏行 / 哈希链）")
    ap.add_argument("--data-dir", default=str(ROOT / "data"),
                    help="数据目录（默认仓库 data/；板端 /maixapp/zaoling/data）")
    ap.add_argument("--apply", action="store_true",
                    help="真正写入（默认仅检查并打印将修复的文件）")
    args = ap.parse_args(argv)
    report = log_health.repair_data_logs(Path(args.data_dir), apply=bool(args.apply))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not args.apply and any(f.get("needs_repair") for f in report.get("files", [])):
        print("（dry-run：加 --apply 执行备份+修复）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())