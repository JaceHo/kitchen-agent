#!/usr/bin/env python3
"""用户可见文案脱敏：内部诊断/解析错误永不直接上屏、进语音或管理台提示。

内部事件、审计、日志继续保留原始 `JSON 损坏 / 解析失败 / 判定失败转人工 /
RuntimeError / HTTP 404` 等诊断信息以便排障；板端屏幕、状态栏、告警条、语音、
手机补图页与管理台用户可见摘要统一经过这里转成自然中文。
"""
from __future__ import annotations

import re

_TECH_RE = re.compile(
    r"(?:\bjson\b|json\s*损坏|解析失败|解析错误|格式错误|traceback|exception|"
    r"\berror\b|\b[a-z_][a-z0-9_]*(?:error|exception)\b|"
    r"判定失败|采集\s*/\s*判定失败|转人工|事件链|判定存疑|"
    r"httperror|urlerror|timeouterror|runtimeerror|typeerror|keyerror|"
    r"valueerror|invalidstatus|errno|no such file|permission denied|"
    r"connection refused|connection reset|timed out|timeout|camerabusy|"
    r"抓帧失败|播放失败|响应结构异常|连接失败|请求失败|"
    r"\bhttp\s*\d{3}\b|缺\s*websockets|expecting value|"
    r"unterminated string|line\s+\d+\s+column\s+\d+)",
    re.IGNORECASE,
)

SUMMARY_FALLBACK = "画面暂时看不清，稍后会再确认。"
DETAIL_FALLBACK = "暂时看不清，稍后自动再确认"
ALERT_FALLBACK = "暂时没看清画面，请留意现场，稍后会再确认。"
STATUS_FALLBACK = "刚才的操作没成功，请稍后再试。"
NOTICE_FALLBACK = "刚才的操作没成功，请稍后再试。"
RECIPE_FALLBACK = "这一步暂时没成功，请再试一次。"
LIVE_FALLBACK = "画面暂时不可用，稍后再看。"
OMNI_FALLBACK = "实时问答暂时不可用，请稍后再试。"
SPOKEN_FALLBACK = "刚才有点问题，请稍后再试。"


def looks_technical(text: str) -> bool:
    """是否含内部错误/解析术语（不应直接给用户看）。"""
    return bool(_TECH_RE.search(str(text or "")))


def _friendly(text, fallback: str) -> str:
    t = str(text or "").strip()
    if not t:
        return ""
    return fallback if looks_technical(t) else t


def friendly_patrol_summary(text, *, fallback: str = SUMMARY_FALLBACK) -> str:
    """巡检报告摘要的用户态版本；正常文案原样保留。"""
    return _friendly(text, fallback)


def friendly_patrol_detail(text, *, fallback: str = DETAIL_FALLBACK) -> str:
    """单个点位详情摘要的用户态版本。"""
    return _friendly(text, fallback)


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


def friendly_status(text, *, fallback: str = STATUS_FALLBACK) -> str:
    """状态栏/顶栏文案：技术异常转自然中文，正常业务文案原样保留。"""
    return _friendly(text, fallback)


def friendly_notice(text, *, fallback: str = NOTICE_FALLBACK) -> str:
    """短暂提示条文案。"""
    return _friendly(text, fallback)


def friendly_recipe_text(text, *, fallback: str = RECIPE_FALLBACK) -> str:
    """烹饪页提示/推荐说明文案。"""
    return _friendly(text, fallback)


def friendly_live_error(text) -> str:
    """实时画面失败提示：保留正常占位文案，脱敏抓帧/异常诊断。"""
    t = str(text or "").strip()
    if not t:
        return ""
    return LIVE_FALLBACK if looks_technical(t) else t


def friendly_omni_status(text, *, fallback: str = OMNI_FALLBACK) -> str:
    """实时问答状态：配对状态可保留；任何内部错误串统一成可恢复中文。"""
    t = str(text or "").strip()
    if not t:
        return ""
    low = t.lower()
    if low.startswith("实时问答失败"):
        return "实时问答失败，请稍后再试"
    if low.startswith("实时问答不可用"):
        return "实时问答不可用，请稍后再试"
    if not looks_technical(t) and not ("omni" in low and ("异常" in t or "失败" in t)):
        return t
    return fallback


def friendly_spoken_text(text, *, fallback: str = SPOKEN_FALLBACK) -> str:
    """任意 TTS 出口最后一道守门：含内部错误串时不念给用户。"""
    return _friendly(text, fallback)