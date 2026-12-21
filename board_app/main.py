#!/usr/bin/env python3
"""KitchenAgent 松果CAM 应用入口（/maixapp/apps/kitchen_agent/main.py）。

由系统 launcher 启动：切到已部署仓库 /maixapp/kitchen-agent，
加载 /root/.config/kitchen-agent/map.env（个人 MAP Key，600 权限），
以 qa profile 常驻巡检（默认每 20s 一轮）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(os.environ.get("KITCHEN_REPO", "/maixapp/kitchen-agent"))
ENV_FILE = Path(os.environ.get("KITCHEN_MAP_ENV", "/root/.config/kitchen-agent/map.env"))


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k:
            os.environ.setdefault(k, v)


def main() -> int:
    _load_env(ENV_FILE)
    os.environ["KITCHEN_ENV"] = "qa"
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    os.chdir(REPO)
    scripts = str(REPO / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import board_run  # noqa: E402
    args = [
        "--ui",
        "--rounds", os.environ.get("KITCHEN_ROUNDS", "0"),
        "--interval", os.environ.get("KITCHEN_INTERVAL", "20"),
        "--state-file", str(REPO / "data" / "board_state.json"),
        "--json-out", str(REPO / "data" / "board_last_report.json"),
    ]
    if os.environ.get("KITCHEN_TARGETS"):
        args += ["--targets", os.environ["KITCHEN_TARGETS"]]
    # 手机补图收件箱：默认启用（map.env 可覆盖）；板上 photo_inbox 服务写同一目录
    args += ["--photo-inbox",
             os.environ.get("KITCHEN_PHOTO_INBOX", str(REPO / "data" / "photo_inbox"))]
    # 菜谱页实时台面预览：默认 0.25s（≈4fps），单例相机常驻 read() 覆盖写固定路径；
    # 只刷新预览画面，不触发识别（识别仍走「拍一下盘点」）。env 可覆盖。
    args += ["--live-interval", os.environ.get("KITCHEN_LIVE_INTERVAL", "0.25")]
    if os.environ.get("KITCHEN_NO_VOICE_INPUT") == "1":
        args.append("--no-voice-input")
    if os.environ.get("KITCHEN_NO_LOCAL_CV") == "1":
        args.append("--no-local-cv")
    if os.environ.get("KITCHEN_NO_OMNI") == "1":
        args.append("--no-omni")
    if os.environ.get("KITCHEN_NO_PUSH") == "1":
        args.append("--no-push")
    return board_run.main(args)


if __name__ == "__main__":
    raise SystemExit(main())