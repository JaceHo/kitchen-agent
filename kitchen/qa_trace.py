#!/usr/bin/env python3
"""QA 模式全链路运行时追踪（结构化 JSONL，供真板 QA 声学测试实时对账）。

只写「运行事实」：UI 屏幕切换、ASR 文本、分支流、TTS 入队/开始/结束与耗时。
不是审计哈希链（审计仍走 audit.jsonl）；文件为 ``<log_dir>/qa_trace.jsonl``。

开关：
- ``KITCHEN_QA_TRACE=1`` 强制开启；``=0`` 强制关闭；
- 未显式设置时仅 ``KITCHEN_ENV=qa`` / ``prod`` 开启（dev 默认不写，避免拖慢测试）。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from . import log_health, settings

_CURRENT: "QATrace | None" = None
_LOCK = threading.Lock()


def enabled(profile: str | None = None) -> bool:
    raw = os.environ.get("KITCHEN_QA_TRACE")
    if raw is not None:
        return str(raw).strip().lower() not in ("0", "off", "false", "no", "")
    try:
        return (profile or settings.profile()) in ("qa", "prod")
    except Exception:  # noqa: BLE001 — 配置不可用时宁可不写
        return False


class QATrace:
    """线程安全的 qa_trace.jsonl 写口；seq 单调递增。"""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._seq = 0
        self._lock = threading.Lock()
        self._t0 = time.time()

    def emit(self, kind: str, **fields: Any) -> None:
        with self._lock:
            self._seq += 1
            seq = self._seq
        now = time.time()
        rec: dict[str, Any] = {
            "ts": round(now, 3),
            "mono": round(time.monotonic(), 3),
            "seq": seq,
            "kind": kind,
        }
        rec.update(fields)
        try:
            log_health.append_jsonl(self.path, rec, chain=False, fsync=True)
        except Exception:  # noqa: BLE001 — 追踪失败绝不阻断交互主链
            pass


def for_log(log_path: str | Path | None) -> QATrace | None:
    """按 events 日志同目录建立 qa_trace 写口；未开启/null 路径返回 None。"""
    if not enabled() or not log_path:
        return None
    return QATrace(Path(log_path).with_name("qa_trace.jsonl"))


def set_current(tracer: QATrace | None) -> None:
    global _CURRENT
    with _LOCK:
        _CURRENT = tracer


def current() -> QATrace | None:
    return _CURRENT


def emit(kind: str, **fields: Any) -> None:
    """向当前 run_ui_loop 的 tracer 写一条；没有 tracer 时无操作。"""
    tr = _CURRENT
    if tr is not None:
        tr.emit(kind, **fields)


def mirror_ui_event(event: str, props: dict[str, Any]) -> None:
    """把已有 ui_events 语义事件镜像到 qa_trace（统一时间线）。"""
    tr = _CURRENT
    if tr is None:
        return
    safe = {str(k): v for k, v in props.items()
            if isinstance(v, (str, int, float, bool, type(None), list, dict))}
    tr.emit("ui.event", event=str(event), **safe)
