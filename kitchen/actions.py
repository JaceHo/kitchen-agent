#!/usr/bin/env python3
"""分级处置骨架。

设计：高置信度 = 立即语音 + 推送；中 = 屏幕 + 人工确认；低 = 仅日志。
demo 里「分级」本身是亮点（对比无脑全量误报）。
板上集成点：把 console/voice/push/linkage 换成 CPM Harness 工具调用
（扬声器、屏幕、外设 IO、网络），接口签名保持不变。
"""
from __future__ import annotations

import math
import sys
from typing import Callable

from .perception import is_placeholder_hazard, repair_hazard_item

HIGH, MID, LOW = 0.75, 0.40, 0.0


def tier_of(score) -> str:
    """分级只看分数；脏值保守归 low（探针 U2：None/字符串/NaN 不崩）。

    本轮补：JSON true/false 与 ±Inf 同样是坏数据——旧实现 float(True)=1.0
    把损坏日志当高置信告警；Inf 也永不可能是合法评分，一律保守归 low。
    """
    if isinstance(score, bool):
        return "low"
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "low"
    if not math.isfinite(s):                     # NaN / +Inf / -Inf
        return "low"
    if s >= HIGH:
        return "high"
    if s >= MID:
        return "mid"
    return "low"


ACTIONS = {
    "high": ["screen_alert", "voice_callout", "push"],
    "mid": ["screen_alert", "manual_confirm"],
    # 未知不是低分可忽略：模型失败/结构损坏时必须上屏并进人工确认，
    # 与 mid 同处置，但单独列键避免污染分数分级表。
    "unknown": ["screen_alert", "manual_confirm"],
    "low": ["log_only"],
}


def spoken_alert_text(event) -> str:
    """给 TTS 的自然中文告警文案：不念 [kitchen] 调试前缀和“(高)”置信后缀。"""
    hazard = str(getattr(event, "hazard", "") or "").strip()
    if is_placeholder_hazard(hazard):
        v = getattr(event, "verdict", None)
        summary = v.get("summary", "") if isinstance(v, dict) else ""
        hazard, _ = repair_hazard_item(hazard, summary=summary)
    hazard = hazard or "发现异常"
    conf = str(getattr(event, "confidence", "") or "").strip()
    if conf in ("未知", "unknown") or "判定失败" in hazard or "转人工" in hazard:
        return f"巡检异常：{hazard}，请人工确认。"
    return f"巡检提醒：{hazard}。"


def run(event, sinks: dict[str, Callable[[str], None]]) -> list[str]:
    """按事件分数选择动作并执行；返回实际执行的动作列表。"""
    conf = str(getattr(event, "confidence", "") or "").strip().lower()
    if conf in ("未知", "unknown"):
        todo = ACTIONS["unknown"]
    else:
        todo = ACTIONS[tier_of(getattr(event, "score", 0.0))]
    done = []
    for name in todo:
        fn = sinks.get(name)
        if fn is None:
            continue
        # 单个外设挂掉（TTS/推送服务抽风）不能中断处置链：跳过并留痕（探针 V1 修）
        message = (spoken_alert_text(event) if name == "voice_callout"
                   else f"[{getattr(event,'position','?')}] "
                        f"{getattr(event,'hazard','')} "
                        f"({getattr(event,'confidence','')})")
        try:
            res = fn(message)
        except Exception as e:
            print(f"[kitchen] 动作 {name} 执行失败：{type(e).__name__}: {e}",
                  file=sys.stderr)
            continue
        # 外部通道显式返回 False（如推送未配置/发送失败）：不能在证据链里
        # 记为「已执行」；None 是传统 sink 的成功回调（console/lambda append）
        if res is False:
            continue
        done.append(name)
    return done


def console_sink(name: str) -> Callable[[str], None]:
    def _say(msg: str) -> None:
        print(f"<{name}> {msg}")
    return _say


DEFAULT_SINKS = {k: console_sink(k) for k in
                 ("screen_alert", "voice_callout", "push", "manual_confirm", "log_only")}
