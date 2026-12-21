"""pytest 入口的 dev 本机模型服务自动启停。

- 仅 dev（KITCHEN_ENV 为空或 dev）生效；qa/prod 不触碰本机模型。
- `pytest_configure` 在收集测试前按需自动拉起服务（默认 vlm，LIVE 用例的
  skipif 在 import 时探测 :8081，必须先于 collection 起来）；
- `pytest_unconfigure`（以及 atexit）只停止本次由 pytest 自动拉起的服务；
  运行前已在运行的服务只复用不接管。
- 覆盖服务：`KITCHEN_TEST_SERVICES="vlm"`（默认）或 `"vlm voice omni"`；
  关闭：`KITCHEN_TEST_AUTOSTART=0` 或 `KITCHEN_DEV_AUTOSTART=0`。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_LEASE = None


def _test_services() -> str:
    return (os.environ.get("KITCHEN_TEST_SERVICES")
            or os.environ.get("KITCHEN_DEV_TEST_SERVICES")
            or "vlm")


def pytest_configure(config):  # noqa: ARG001
    global _LEASE
    raw = (os.environ.get("KITCHEN_ENV") or "").strip().lower()
    if raw not in ("", "dev"):
        return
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