#!/usr/bin/env python3
"""SOTA-aligned interaction core（inside-out，2026-12-22 第三轮）。

对标 2026 语音 Agent 的四个基线交互能力，从内核统一提供，再向外接到
CookSession / VoiceFlow / 板端 UI：

1. **多轮记忆与复述**：`DialogueLedger` 统一记录设备最近说过的话（做菜步骤、
   计时提醒、模式切换、巡检播报、实时问答），用户问「刚才说什么了」时如实复述，
   而不是把提问当成 unknown 或重新推进一步；
2. **可解释推荐**：`explain_recommendation()` 从确定性推荐字段（used / missing /
   mins）生成理由，用户问「为什么推荐这个」时透明解释；
3. **用户控制（停止排队播报）**：`is_stop_request()` 识别「别说了 / 停一下」，
   让外显层停止后续 TTS 并给屏上视觉反馈（真正声学打断仍需 AEC/板端验证，
   本模块不假装实现）；
4. **统一输出记忆**：`recap_reply()` / `wrap_spoken_sink()` 让复述不覆盖原话，
   避免「刚才说什么」复述出复述本身。

纯 Python、线程安全、无硬件依赖；不改安全状态机，不编造未说过的内容。
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque


def _clean(text: str) -> str:
    return re.sub(r"[\s，。！？!?、,.~～…]+", "", str(text or ""))


# ---------------------------------------------------------------- 对话记忆 / 复述

class DialogueLedger:
    """线程安全的最近话术账本：所有播报出口共享同一‘刚说过什么’记忆。"""

    def __init__(self, max_items: int = 20):
        try:
            n = int(max_items)
        except (TypeError, ValueError, OverflowError):
            n = 20
        self._items: deque = deque(maxlen=max(1, n))
        self._lock = threading.Lock()

    def remember(self, text: str, *, source: str = "tts", mode: str = "",
                 ts: float | None = None) -> dict | None:
        msg = str(text or "").strip()
        if not msg:
            return None
        try:
            stamp = time.time() if ts is None else float(ts)
        except (TypeError, ValueError, OverflowError):
            stamp = time.time()
        rec = {"text": msg[:600], "source": str(source or ""),
               "mode": str(mode or ""), "ts": stamp}
        with self._lock:
            self._items.append(rec)
        return dict(rec)

    def last(self, source: str | None = None) -> dict | None:
        with self._lock:
            for rec in reversed(self._items):
                if source is None or rec.get("source") == source:
                    return dict(rec)
        return None

    def recent(self, n: int = 5) -> list[dict]:
        try:
            k = max(0, int(n))
        except (TypeError, ValueError, OverflowError):
            k = 5
        if not k:
            return []
        with self._lock:
            return [dict(x) for x in list(self._items)[-k:]]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_RECAP_PATTERNS = (
    re.compile(r"^(?:你|您|它)?(?:刚才|刚刚)(?:说|讲|回答|播报)了?(?:的)?"
               r"(?:什么|啥|哪句|什么来着)?(?:来着)?(?:了|呢|呀|啊|吧)*$"),
    re.compile(r"^(?:你|您)?(?:刚才|刚刚)(?:那|这)?句(?:话)?"
               r"(?:是什么|是啥|再说一遍|再说一下)?$"),
    re.compile(r"^(?:再说一遍|重复一下|再说一下|再讲一遍)"
               r"(?:你|您)?(?:刚才|刚刚)(?:说|讲)的(?:那句|话)?$"),
)


def is_recap_request(text: str) -> bool:
    """只匹配「复述刚才那句」，不抢「再说一遍/没听清」= 重复当前步骤的旧语义。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|请问)+", "", t)
    return any(p.match(t) for p in _RECAP_PATTERNS)


def recap_reply(record) -> str:
    """把最近一条话术包装成可播报的复述；没有记录就诚实说还没说过话。"""
    text = ""
    if isinstance(record, dict):
        text = str(record.get("text") or "").strip()
    elif isinstance(record, str):
        text = record.strip()
    if not text:
        return "我刚才还没说话呢。你想听哪一句，我可以再说一遍。"
    if len(text) > 160:
        text = text[:159].rstrip() + "…"
    return f"刚才我说的是：「{text}」"


def wrap_spoken_sink(fn, ledger: DialogueLedger | None, *, source: str = "patrol_alert",
                     mode: str = "patrol"):
    """给直接走 voice_callout 的播报（巡检告警等）套一层账本记录。"""
    if not callable(fn) or ledger is None:
        return fn

    def wrapped(msg, *args, **kwargs):
        result = fn(msg, *args, **kwargs)
        if result is not False:
            try:
                ledger.remember(str(msg), source=source, mode=mode)
            except Exception:  # noqa: BLE001 — 账本失败不能影响播报
                pass
        return result

    return wrapped


# ---------------------------------------------------------------- 可解释推荐

_REASON_KEYS = ("为什么推荐", "为啥推荐", "为什么是这", "为啥是这",
                "为什么是它", "为啥是它", "为什么选", "为啥选",
                "为什么做这", "为啥做这", "推荐理由", "理由是什么",
                "怎么选的", "怎么挑的", "为什么这道", "为啥这道")


def is_reason_request(text: str) -> bool:
    """识别“为什么推荐 / 为什么是这道”等解释请求；不把长问题一概吞掉。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|请问)+", "", t)
    t = re.sub(r"(?:呀|啊|呢|吧|吗)+$", "", t)
    if t in ("为什么", "为啥"):
        return True
    return any(k in t for k in _REASON_KEYS)


def explain_recommendation(dish, ingredients=None) -> str:
    """用确定性字段解释推荐理由，不让模型自由发挥。"""
    if not isinstance(dish, dict) or not str(dish.get("name") or "").strip():
        return "这几道是按你确认的食材挑的；想知道哪一道，说「为什么推荐第一个」就行。"
    name = str(dish.get("name")).strip()
    raw_used = dish.get("used") or []
    if isinstance(raw_used, str):
        raw_used = [raw_used]
    used = [str(x).strip() for x in raw_used if str(x).strip()] if isinstance(
        raw_used, (list, tuple)) else []
    raw_missing = dish.get("missing") or []
    if isinstance(raw_missing, str):
        raw_missing = [raw_missing]
    missing = [str(x).strip() for x in raw_missing if str(x).strip()] if isinstance(
        raw_missing, (list, tuple)) else []
    parts = [f"推荐「{name}」"]
    if used:
        parts.append(f"用上了{'、'.join(used[:4])}")
    elif isinstance(ingredients, (list, tuple)) and any(
            str(x).strip() for x in ingredients):
        parts.append("是从你确认的食材里挑的")
    if missing:
        parts.append(f"还差{'、'.join(missing[:4])}，先买齐更好做")
    else:
        parts.append("食材齐全")
    mins = dish.get("mins")
    try:
        m = int(float(mins))
    except (TypeError, ValueError, OverflowError):
        m = 0
    if 0 < m < 24 * 60:
        parts.append(f"约{m}分钟")
    return "，".join(parts) + "。"


# ---------------------------------------------------------------- 用户控制：停止播报

_STOP_RE = re.compile(
    r"^(?:(?:那|先|你)?(?:别|不要)(?:再)?(?:说|讲|播|念|回答)了?(?:吧|啊|呀|哦|呢)*"
    r"|(?:先)?(?:停一下|停止播报|暂停播报|暂停一下|安静一下|安静)(?:吧|啊|呀|哦|呢)*)$"
)


def is_stop_request(text: str) -> bool:
    """只识别明确的停止播报口令；不抢做菜指令「先别继续」的语义。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|好)+", "", t)
    return bool(_STOP_RE.match(t))