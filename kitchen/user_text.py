#!/usr/bin/env python3
"""用户可见文案脱敏：内部诊断/解析错误永不直接上屏或进语音。

内部事件、审计、日志继续保留原始 `JSON 损坏 / 解析失败 / 判定失败转人工`
以便排障；板端屏幕、告警条、语音播报与管理台摘要统一经过这里转成自然中文。
"""
from __future__ import annotations

import re

_TECH_RE = re.compile(
    r"(?:\bjson\b|json\s*损坏|解析失败|解析错误|格式错误|traceback|exception|"
    r"判定失败|采集\s*/\s*判定失败|转人工|事件链|httperror|urlerror|"
    r"timeouterror|runtimeerror|typeerror|keyerror|valueerror|连接失败|"
    r"请求失败|响应结构异常|判定存疑)",
    re.IGNORECASE,
)

SUMMARY_FALLBACK = "画面暂时看不清，稍后会再确认。"
DETAIL_FALLBACK = "暂时看不清，稍后自动再确认"
ALERT_FALLBACK = "暂时没看清画面，请留意现场，稍后会再确认。"


def looks_technical(text: str) -> bool:
    """是否含内部错误/解析术语（不应直接给用户看）。"""
    return bool(_TECH_RE.search(str(text or "")))


def friendly_patrol_summary(text, *, fallback: str = SUMMARY_FALLBACK) -> str:
    """巡检报告摘要的用户态版本；正常文案原样保留。"""
    t = str(text or "").strip()
    if not t:
        return ""
    if looks_technical(t):
        return fallback
    return t


def friendly_patrol_detail(text, *, fallback: str = DETAIL_FALLBACK) -> str:
    """单个点位详情摘要的用户态版本。"""
    t = str(text or "").strip()
    if not t:
        return ""
    if looks_technical(t):
        return fallback
    return t


def friendly_patrol_alert(text, *, fallback: str = ALERT_FALLBACK) -> str:
    """告警条/语音告警的用户态版本：技术错误映射自然中文，正常告警原样保留。"""
    t = str(text or "").strip()
    if not t or looks_technical(t):
        return fallback
    return t


def friendly_spoken_alert(hazard, confidence: str = "") -> str:
    """TTS 告警文案：未知/失败/解析错误一律自然中文，不念内部状态。"""
    h = str(hazard or "").strip()
    c = str(confidence or "").strip()
    if c in ("未知", "unknown") or not h or looks_technical(h):
        return "巡检异常：画面暂时看不清，请人工确认。"
    return f"巡检提醒：{h}。"
