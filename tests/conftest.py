"""pytest 入口的 dev 本机模型服务自动启停。

- 仅 dev（KITCHEN_ENV 为空或 dev）生效；qa/prod 不触碰本机模型。
- `pytest_configure` 在收集测试前按需自动拉起服务（默认 vlm，LIVE 用例的
  skipif 在 import 时探测 :8081，必须先于 collection 起来）；
- `pytest_unconfigure`（以及 atexit）只停止本次由 pytest 自动拉起的服务；
  运行前已在运行的服务只复用不接管。
- 覆盖服务：`KITCHEN_TEST_SERVICES="vlm"`（默认）或 `"vlm voice omni"`；
  关闭：`KITCHEN_TEST_AUTOSTART=0` 或 `KITCHEN_DEV_AUTOSTART=0`。
- dev 全 mimic（`KITCHEN_DEV_MIMIC=full` 或 `./misc_service/dev.sh mimic test`）：
  `pytest_configure` 在拉起服务前套用 `kitchen.dev_mimic.mimic_env()`（本机模型 +
  虚拟麦克风/扬声器/相机/手机/omni，清掉云端端点），结束时恢复；24GB Mac 由
  `mimic_ctl` 分 vlm→voice→omni 三阶段串行，voice 服务只预加载 ASR（TTS 按需）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_LEASE = None
_MIMIC_BACKUP = None


def _test_services() -> str:
    # 全 mimic 下也默认只拉轻量 VLM；voice/omni 由 `dev.sh mimic test`
    # 分阶段串行租用，避免 24GB Mac 同时驻留三个模型挤爆 GPU/内存。
    return (os.environ.get("KITCHEN_TEST_SERVICES")
            or os.environ.get("KITCHEN_DEV_TEST_SERVICES")
            or "vlm")


def _apply_full_mimic_env() -> None:
    """KITCHEN_DEV_MIMIC=full：套用本机模型 + 虚拟设备 env（不碰 qa/prod）。"""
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


def pytest_configure(config):  # noqa: ARG001
    global _LEASE
    raw = (os.environ.get("KITCHEN_ENV") or "").strip().lower()
    if raw not in ("", "dev"):
        return
    try:
        from kitchen import dev_mimic
        if dev_mimic.full_enabled():
            _apply_full_mimic_env()
    except Exception as e:  # noqa: BLE001
        print(f"[dev-mimic] 套用全 mimic env 失败：{type(e).__name__}: {e}",
              file=sys.stderr)
    if (os.environ.get("KITCHEN_DEV_AUTOSTART") or "1").strip() == "0":
        return
    if (os.environ.get("KITCHEN_TEST_AUTOSTART") or "1").strip() == "0":
        return
    try:
        from misc_service import lifecycle
        _LEASE = lifecycle.acquire(
            _test_services(), default=("vlm",), best_effort=True,
            source="pytest")
    except Exception as e:  # noqa: BLE001 — 模型缺失时让 LIVE 用例照旧 skip，不拦普通单测
        print(f"[dev-auto] pytest 自动拉起本机服务跳过：{type(e).__name__}: {e}",
              file=sys.stderr)
        _LEASE = None


def pytest_unconfigure(config):  # noqa: ARG001
    global _LEASE
    lease, _LEASE = _LEASE, None
    if lease is not None:
        try:
            lease.close()
        except Exception as e:  # noqa: BLE001
            print(f"[dev-auto] pytest 释放本机服务异常：{type(e).__name__}: {e}",
                  file=sys.stderr)
    _restore_mimic_env()
