"""pytest 入口的 dev 本机模型 + 全 mimic 智能自动启停。

- 仅 dev（KITCHEN_ENV 为空或 dev）生效；qa/prod 不触碰本机模型。
- **dev 普通 pytest 默认就是全 mimic**：`pytest_configure` 在收集前套用
  `kitchen.dev_mimic.mimic_env()`（本机 VLM/ASR/TTS/omni + 虚拟麦克风/扬声器/
  相机/手机 + 清掉云端凭据），结束时恢复。显式退出：`KITCHEN_DEV_MIMIC=0/off`。
- **服务智能按需（auto）**：
  * collection 前：只有选中整目录/含 `:8081` LIVE 探测的文件才预拉 vlm；
  * 用例级：`test_dev_mimic_full.py` 按用例名只拉所需服务（virtual_mic→voice、
    local_vlm→vlm、local_omni→omni），voice/omni 用完即释放，不三模型同驻；
  * 纯单测（如 test_local_voice_dev.py）不拉任何本机服务。
- 显式覆盖：`KITCHEN_TEST_SERVICES="vlm"` / `"vlm voice omni"` 时整场预拉并保持；
  `KITCHEN_TEST_SERVICES=auto` 或未设置走智能按需。
- 关闭自动启停：`KITCHEN_TEST_AUTOSTART=0` 或 `KITCHEN_DEV_AUTOSTART=0`。
- `pytest_unconfigure`（以及 atexit）只停止本次由 pytest 自动拉起的服务；
  运行前已在运行的服务只复用不接管。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_LEASE = None
_MIMIC_BACKUP = None
_AUTO_MODE = False
_PRESTART: set[str] = set()
_TEST_LEASES: list = []

_TRUTHY = ("1", "true", "yes", "on", "full")


def _mimic_wanted() -> bool:
    """dev pytest 默认全 mimic；显式 0/false/off/no 才退出（qa/prod 不进来）。"""
    from kitchen import dev_mimic
    raw = os.environ.get("KITCHEN_DEV_MIMIC")
    if raw is None or not str(raw).strip():
        return True
    return dev_mimic.full_enabled()


def _explicit_test_services() -> str:
    return str(os.environ.get("KITCHEN_TEST_SERVICES")
               or os.environ.get("KITCHEN_DEV_TEST_SERVICES") or "").strip()


def _live_tts_enabled() -> bool:
    return str(os.environ.get("KITCHEN_TEST_LIVE_TTS") or "").strip().lower() in _TRUTHY


def _apply_full_mimic_env() -> None:
    """套用全 mimic env（本机模型 + 虚拟设备 + 清云端凭据）。"""
    global _MIMIC_BACKUP
    if _MIMIC_BACKUP is not None:
        return
    from kitchen import dev_mimic
    keys = set(dev_mimic.mimic_env().keys()) | set(dev_mimic._CLOUD_KEYS)
    keys.add("KITCHEN_ENV")
    _MIMIC_BACKUP = {k: os.environ.get(k) for k in sorted(keys)}
    dev_mimic.apply_env()


def _restore_mimic_env() -> None:
    global _MIMIC_BACKUP
    backup, _MIMIC_BACKUP = _MIMIC_BACKUP, None
    if not backup:
        return
    for k, old in backup.items():
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old


def _release_test_leases() -> None:
    leases, _TEST_LEASES[:] = list(_TEST_LEASES), []
    for lease in reversed(leases):
        try:
            lease.close()
        except Exception as e:  # noqa: BLE001
            print(f"[dev-auto] 释放用例服务异常：{type(e).__name__}: {e}",
                  file=sys.stderr)


def pytest_configure(config):  # noqa: ARG001
    global _LEASE, _AUTO_MODE, _PRESTART
    _AUTO_MODE = False
    _PRESTART = set()
    _release_test_leases()
    raw = (os.environ.get("KITCHEN_ENV") or "").strip().lower()
    if raw not in ("", "dev"):
        return
    from kitchen import dev_mimic
    mimic = _mimic_wanted()
    try:
        if mimic:
            _apply_full_mimic_env()
    except Exception as e:  # noqa: BLE001
        print(f"[dev-mimic] 套用全 mimic env 失败：{type(e).__name__}: {e}",
              file=sys.stderr)
        mimic = False
    if (os.environ.get("KITCHEN_DEV_AUTOSTART") or "1").strip() == "0":
        return
    if (os.environ.get("KITCHEN_TEST_AUTOSTART") or "1").strip() == "0":
        return
    try:
        from misc_service import lifecycle, pytest_plan
        explicit = _explicit_test_services()
        auto = mimic and (not explicit or explicit.strip().lower() == "auto")
        if auto:
            _AUTO_MODE = True
            keyword = str(getattr(config.option, "keyword", "") or "")
            plan = pytest_plan.prestart_services(
                args=list(getattr(config, "args", None) or []),
                keyword=keyword, mimic=True, explicit="auto")
            _PRESTART = set(plan)
            if plan:
                print(f"[dev-auto] 全 mimic 智能计划：collection 前预拉 {', '.join(plan)}"
                      f"（用例级 voice/omni 按需再起、用完即释放）", flush=True)
                _LEASE = lifecycle.acquire(
                    plan, default=tuple(plan), best_effort=True,
                    source="pytest-auto")
            else:
                print("[dev-auto] 全 mimic 智能计划：本次选择无需预拉服务"
                      "（纯单测零服务；mimic 用例按用例名按需拉起）", flush=True)
        else:
            names = explicit if (explicit and explicit.lower() != "auto") else "vlm"
            _LEASE = lifecycle.acquire(
                names, default=("vlm",), best_effort=True, source="pytest")
    except Exception as e:  # noqa: BLE001 — 模型缺失时让 LIVE 用例照旧 skip，不拦普通单测
        print(f"[dev-auto] pytest 自动拉起本机服务跳过：{type(e).__name__}: {e}",
              file=sys.stderr)
        _LEASE = None


def pytest_runtest_setup(item):
    if not _AUTO_MODE:
        return
    if (os.environ.get("KITCHEN_DEV_AUTOSTART") or "1").strip() == "0":
        return
    if (os.environ.get("KITCHEN_TEST_AUTOSTART") or "1").strip() == "0":
        return
    try:
        from misc_service import lifecycle, pytest_plan
        path = getattr(item, "path", None)
        fname = path.name if path is not None else Path(str(getattr(item, "fspath", ""))).name
        wanted = pytest_plan.item_services(
            fname, getattr(item, "name", ""), live_tts=_live_tts_enabled())
        for svc in wanted:
            if svc in _PRESTART:
                continue
            try:
                if lifecycle.service_running(svc):
                    continue  # 外部已在运行：只复用不接管
                print(f"[dev-auto] 用例 {item.name} 需要 {svc} → 按需拉起（用完即释放）",
                      flush=True)
                lease = lifecycle.acquire(
                    [svc], default=(svc,), best_effort=True,
                    source=f"pytest:{item.name}")
                _TEST_LEASES.append(lease)
            except Exception as e:  # noqa: BLE001
                print(f"[dev-auto] 用例 {item.name} 拉起 {svc} 跳过："
                      f"{type(e).__name__}: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[dev-auto] 用例级服务计划异常：{type(e).__name__}: {e}",
              file=sys.stderr)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):  # noqa: ARG001
    yield
    if _AUTO_MODE:
        _release_test_leases()


def pytest_unconfigure(config):  # noqa: ARG001
    global _LEASE, _AUTO_MODE
    _AUTO_MODE = False
    _release_test_leases()
    lease, _LEASE = _LEASE, None
    if lease is not None:
        try:
            lease.close()
        except Exception as e:  # noqa: BLE001
            print(f"[dev-auto] pytest 释放本机服务异常：{type(e).__name__}: {e}",
                  file=sys.stderr)
    _restore_mimic_env()
