#!/usr/bin/env python3
"""dev 全 mimic CLI：统一套用环境变量、守卫检查、拉起三模型并跑测试。

通过 `./misc_service/dev.sh mimic ...` 调用（仅 KITCHEN_ENV=dev）：
  mimic env [--shell|--json]        输出全 mimic 环境变量（含清掉云端凭据）
  mimic check [--services]          审计 dev profile / 模型 / 虚拟设备 / 服务
  mimic test [pytest ...]           分阶段串行拉 vlm→voice→omni 跑全 mimic 用例；
                                    24GB Mac 不同时驻留三个大模型
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import dev_mimic  # noqa: E402

DEFAULT_PYTEST = "/opt/homebrew/opt/python@3.12/bin/python3.12"
FULL_SERVICES = ("vlm", "voice", "omni")


def _require_dev() -> bool:
    raw = (os.environ.get("KITCHEN_ENV") or "dev").strip().lower()
    if raw in ("", "dev"):
        return True
    print(f"mimic 仅支持 KITCHEN_ENV=dev（当前={os.environ.get('KITCHEN_ENV')}）；"
          "qa/prod 走板端/官方 MAP 链路，不使用 Mac 本机 mimic", file=sys.stderr)
    return False


def cmd_env(args) -> int:
    if not _require_dev():
        return 2
    env = dev_mimic.apply_env()
    if args.json:
        print(json.dumps({
            "env": dict(env),
            "cleared": list(dev_mimic._CLOUD_KEYS),
            "services": list(FULL_SERVICES),
            "capture_dir": env.get("KITCHEN_VOICE_OUTPUT_CAPTURE_DIR"),
        }, ensure_ascii=False, indent=2))
        return 0
    if args.shell:
        print("unset " + " ".join(dev_mimic._CLOUD_KEYS))
        for k in sorted(dev_mimic.mimic_env().keys()):
            if k in env:
                print(f"export {k}={shlex.quote(str(env[k]))}")
        return 0
    for k in sorted(dev_mimic.mimic_env().keys()):
        if k in env:
            print(f"{k}={env[k]}")
    return 0


def cmd_check(args) -> int:
    if not _require_dev():
        return 2
    dev_mimic.apply_env()
    result = dev_mimic.audit(services=bool(args.services))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(dev_mimic.format_audit(result))
    return 0 if result["ok"] else 1


DEFAULT_TEST_FILE = "tests/test_dev_mimic_full.py"
# 默认全 mimic 回归分三段跑：每段只驻留一个本机模型，跑完由 conftest 自动释放。
PHASES = (
    ("vlm", "env_contract or local_vlm or virtual_screen_touch",
     "环境契约 + 夹具帧本机 VLM + 虚拟屏/触控/手机"),
    ("voice", "virtual_mic or voxcpm2",
     "离线 WAV 麦克风真 SenseVoice + VoxCPM2 夹具捕获到虚拟扬声器"
     "（真实合成设 KITCHEN_TEST_LIVE_TTS=1 可选）"),
    ("omni", "local_omni_protocol",
     "本机 MiniCPM-o local WS 协议 + 文件虚拟音频/夹具帧"),
)


def _run_pytest(env: dict[str, str], args: list[str]) -> int:
    cmd = [sys.executable, "-m", "pytest", *args]
    return subprocess.run(cmd, env=env).returncode


def cmd_test(args) -> int:
    if not _require_dev():
        return 2
    dev_mimic.apply_env()
    rest: list[str] = [a for a in list(args.pytest_args or []) if a != "--keep"]
    base_env = dict(os.environ)
    base_env["KITCHEN_ENV"] = "dev"
    base_env["KITCHEN_DEV_MIMIC"] = "full"
    if rest:
        # 单次自定义 pytest：默认 auto（conftest + pytest_plan 按选择智能拉起，
        # 纯单测零服务 / 指定 voice|omni 用例只起对应服务）；显式 KITCHEN_TEST_SERVICES 仍优先。
        svc = os.environ.get("KITCHEN_TEST_SERVICES", "auto")
        base_env["KITCHEN_TEST_SERVICES"] = svc
        base_env.setdefault("KITCHEN_TEST_AUTOSTART", "1")
        print(f"[mimic] services={svc} · 全 mimic 环境已套用（智能按需）", flush=True)
        return _run_pytest(base_env, [*rest, "--no-header", "-p", "no:cacheprovider"])
    rc = 0
    for svc, expr, label in PHASES:
        env = dict(base_env)
        env["KITCHEN_TEST_SERVICES"] = svc
        env["KITCHEN_TEST_AUTOSTART"] = "1"
        env.pop("KITCHEN_TEST_HARDWARE", None)
        print(f"\n[mimic] ── 阶段 {svc}: {label} ──", flush=True)
        phase_rc = _run_pytest(env, [
            DEFAULT_TEST_FILE, "-q", "--no-header", "-p", "no:cacheprovider",
            "-k", expr,
        ])
        if phase_rc != 0:
            rc = phase_rc
            print(f"[mimic] 阶段 {svc} 失败（rc={phase_rc}），停止后续阶段",
                  file=sys.stderr, flush=True)
            break
    return rc


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="kitchen-agent dev 全 mimic 环境（VLM+voice+omni + 虚拟设备）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("env", help="输出全 mimic 环境变量")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--shell", action="store_true")
    p.set_defaults(func=cmd_env)

    p = sub.add_parser("check", help="审计全 mimic 环境")
    p.add_argument("--services", action="store_true",
                   help="同时校验 vlm/voice/omni 三服务运行中")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("test", help="拉齐全 mimic 服务并运行 pytest")
    p.add_argument("pytest_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_test)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())