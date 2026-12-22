#!/usr/bin/env python3
"""启动「灶灵 ZaoLing」统一家庭站（单文件 HTML + Python 标准库 HTTP 服务）。

一个端口同时提供管理台 `/` 与手机补拍 `/capture`，共用同一套 `--token` 鉴权，
不再另起 8765 补拍端口；补拍收件箱位于 data/photo_inbox/。

用法：
  python3 scripts/console.py                    # 本机 127.0.0.1:8770
  python3 scripts/console.py --lan              # 手机可访问（0.0.0.0:8770）
  python3 scripts/console.py --lan --token xxx  # 共享局域网：整站统一令牌
  python3 scripts/console.py --data-dir /maixapp/zaoling/data --lan

只读本机 data/ 下既有真源（audit.jsonl / diet_log.jsonl / ui_events.jsonl 等），
不新增数据库，不修改审计链。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import console  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="灶灵 ZaoLing 统一家庭站：管理台 + 手机补拍（局域网可访问）")
    p.add_argument("--host", default=None, help="绑定地址（默认 127.0.0.1；--lan 时 0.0.0.0）")
    p.add_argument("--lan", action="store_true", help="允许局域网/手机访问（绑定 0.0.0.0）")
    p.add_argument("--port", type=int, default=int(os.environ.get("KITCHEN_CONSOLE_PORT", "8770")),
                   help="端口（默认 8770，可用 KITCHEN_CONSOLE_PORT 覆盖）")
    p.add_argument("--data-dir", default=os.environ.get("KITCHEN_DATA_DIR", str(ROOT / "data")),
                   help="数据目录（默认仓库 data/；板端为 /maixapp/zaoling/data）")
    p.add_argument("--recipes", default=str(ROOT / "kitchen" / "recipes.json"),
                   help="菜谱真值库路径")
    p.add_argument("--token", default=os.environ.get("KITCHEN_CONSOLE_TOKEN", ""),
                   help="整站访问令牌（可选；设置后管理台/手机补拍统一带 ?token=...）")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    host = args.host or ("0.0.0.0" if args.lan else "127.0.0.1")
    try:
        srv = console.make_server(host, args.port, data_dir=args.data_dir,
                                  recipes_path=args.recipes, token=args.token)
    except OSError as e:
        print(f"启动失败：端口 {args.port} 无法绑定（{e}）。可换 --port 或检查占用。",
              file=sys.stderr)
        return 2
    port = srv.server_address[1]
    token_q = f"?token={args.token}" if args.token else ""
    print("灶灵 ZaoLing 统一家庭站已启动（Ctrl+C 停止）")
    print(f"  本机管理台: http://127.0.0.1:{port}/{token_q}")
    print(f"  本机手机补拍: http://127.0.0.1:{port}/capture{token_q}")
    if host in ("0.0.0.0", "::"):
        ip = console.lan_ip()
        print(f"  局域网/手机统一入口: http://{ip}:{port}/{token_q}")
        print(f"  手机补拍直达（同一端口）: http://{ip}:{port}/capture{token_q}")
    else:
        print("  提示：加 --lan 绑定 0.0.0.0 可供手机局域网访问")
    print(f"  数据目录: {Path(args.data_dir).resolve()}")
    if args.token:
        print("  访问令牌已启用（管理台与手机补拍共用同一令牌，页面会自动携带）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止管理台…")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())