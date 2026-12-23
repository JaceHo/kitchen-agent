#!/usr/bin/env python3
"""灶灵 ZaoLing 松果CAM 应用入口（/maixapp/apps/kitchen_agent/main.py）。

由系统 launcher 启动：切到已部署仓库 /maixapp/zaoling，
加载 /root/.config/zaoling/map.env（个人 MAP Key，600 权限），
以 qa profile 常驻巡检（默认每 20s 一轮）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(os.environ.get("KITCHEN_REPO", "/maixapp/zaoling"))
ENV_FILE = Path(os.environ.get("KITCHEN_MAP_ENV", "/root/.config/zaoling/map.env"))
HANDOFF_PARAM_PREFIX = "omni_handoff:"
DEFAULT_APPS_DIR = "/maixapp/apps"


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


def handoff_target(start_param: str | None = None) -> str:
    """识别 P0 凭据桥接 start_param（omni_handoff:<官方 app id>）。"""
    if start_param is None:
        try:
            from maix import app as maix_app  # type: ignore
            start_param = maix_app.get_start_param()
        except Exception:  # noqa: BLE001 — dev 宿主没有 maix
            return ""
    if not isinstance(start_param, str):
        return ""
    param = start_param.strip()
    if not param.startswith(HANDOFF_PARAM_PREFIX):
        return ""
    target = param[len(HANDOFF_PARAM_PREFIX):].strip()
    if not target or "/" in target or "\\" in target or ".." in target:
        return ""
    return target


def _run_official_handoff(target: str) -> int:
    """在同一进程注入 MODELBEST_API_KEY 后运行官方 main.py（官方代码不改）。"""
    apps_dir = Path(os.environ.get("KITCHEN_OMNI_APPS_DIR", DEFAULT_APPS_DIR))
    main_py = apps_dir / target / "main.py"
    if not main_py.is_file():
        print(f"[kitchen] omni handoff target missing: {main_py}", file=sys.stderr)
        return 2
    key = os.environ.get("MAP_API_KEY", "").strip()
    if key and not os.environ.get("MODELBEST_API_KEY"):
        os.environ["MODELBEST_API_KEY"] = key
    import runpy  # noqa: PLC0415
    sys.argv = [str(main_py)]
    parent = str(main_py.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    try:
        runpy.run_path(str(main_py), run_name="__main__")
    except SystemExit as e:  # 官方 main 正常退出/出错都以 SystemExit 结束
        code = e.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(str(code), file=sys.stderr)
        return 1
    return 0


def main() -> int:
    _load_env(ENV_FILE)
    os.environ["KITCHEN_ENV"] = "qa"
    # 板端 MAP 正常 p50≈1.3s；上游挂起时旧的 120s×2 次×3 目标最坏会阻塞巡检 ~12min。
    # 收紧到 15s / 0 重试（可在 map.env 覆盖），单轮失败上界 ~45s，仍按 unknown 转人工。
    os.environ.setdefault("KITCHEN_VLM_TIMEOUT", "15")
    os.environ.setdefault("KITCHEN_VLM_RETRIES", "0")
    target = handoff_target()
    if target:
        return _run_official_handoff(target)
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
    # 烹饪页实时台面预览：默认 0.25s（≈4fps），单例相机常驻 read() 覆盖写固定路径；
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