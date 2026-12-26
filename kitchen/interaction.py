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


_REASON_RE = re.compile(
    r"^(?:那|嗯|请问)?(?:为什么|为啥|咋)(?:推荐|选|是|排|挑|做)?"
    r"(?:这|它|第[0-9零一两二三四五六七八九十]+|"
    r"[0-9一二三四五六七八九十]+号)")


def is_reason_request(text: str) -> bool:
    """识别“为什么推荐 / 为什么是这道”等解释请求；不把长问题一概吞掉。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|请问)+", "", t)
    t = re.sub(r"(?:呀|啊|呢|吧|吗)+$", "", t)
    if t in ("为什么", "为啥"):
        return True
    return bool(_REASON_RE.match(t)) or any(k in t for k in _REASON_KEYS)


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
    r"^(?:(?:那|先|你)?(?:别|不要)(?:再)?"
    r"(?:说(?:话)?|讲|播(?:报)?|念|回答|出声)了?(?:吧|啊|呀|哦|呢|啦)*"
    r"|(?:不用)(?:再)?(?:说(?:话)?|讲|播(?:报)?|念|回答|出声)了?(?:吧|啊|呀|哦|呢|啦)*"
    r"|不(?:再)?(?:说(?:话)?|讲|播(?:报)?|念)了(?:吧|啊|呀|哦|呢|啦)*"
    r"|(?:先)?(?:停一下|停下来|停止播报|停止一下|暂停播报|暂停一下|暂停|停|"
    r"安静一下|安静点|安静|闭嘴|住口|别吵(?:了)?)了?(?:吧|啊|呀|哦|呢|啦)*"
    r")$"
)


def is_stop_request(text: str) -> bool:
    """只识别明确的停止播报口令；不抢做菜指令「先别继续」的语义。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|好)+", "", t)
    return bool(_STOP_RE.match(t))


# ---------------------------------------------------------------- 做菜计时的暂停 / 恢复（第八轮）
# 厨房时序：用户接电话/去拿调料时，本步计时不能继续偷跑，也不能被裸「暂停」
# 抢走停播语义。这里只认显式带「计时/倒计时/定时」的口令：
#   - 「暂停计时 / 先别计时 / 停一下计时」 -> 暂停本步计时（冻结剩余秒数）
#   - 「继续计时 / 恢复计时」 -> 按剩余秒数接着走
# 裸「暂停/暂停一下/暂停播报」仍是停止播报；裸「继续/继续做」仍是下一步/续做；
# 「我回来了」仍是安全唤醒，绝不被劫持成恢复计时。

_TIMER_LEAD = re.compile(
    r"^(?:那你就|那就|那|好的|好|行|可以|嗯|我们|咱们|我要|我想|请你|请|"
    r"帮我|麻烦你|麻烦|直接|要不|还是|现在|暂时|先|我|你|要)+")

_TIMER_PAUSE_PREFIXES = (
    "暂停一下本步计时", "暂停一下当前计时", "暂停一下倒计时",
    "暂停本步计时", "暂停当前计时", "暂停一下计时", "暂停下计时",
    "暂停倒计时", "暂停定时", "暂停计时",
    "停止本步计时", "停止倒计时", "停止计时", "停掉计时", "关掉计时",
    "停一下本步计时", "停一下倒计时", "停一下定时", "停一下计时",
    "把本步计时暂停", "把本步计时停一下", "把当前计时暂停",
    "把计时暂停", "把计时停一下", "把计时关掉", "把倒计时暂停", "把倒计时停一下",
    "计时先暂停", "计时暂停一下", "计时暂停", "计时停一下", "计时停止",
    "倒计时暂停", "倒计时停一下",
    "先不要计时", "先别计时", "不要计时", "不用计时", "别计时",
)
_TIMER_PAUSE_STRUCT = re.compile(
    r"^(?:把|将)?(?:本步|当前|这一步)?的?(?:计时|倒计时|定时器?)"
    r"(?:先|给我)?(?:暂停|停一下|停下来|停止|停掉|关掉|关了)(?:一下|下)?"
    r"(?:吧|啊|呀|哦|呢|啦|嘛)?$")

_TIMER_RESUME_PREFIXES = (
    "继续本步计时", "继续当前计时", "继续倒计时", "继续定时", "继续计时",
    "恢复本步计时", "恢复当前计时", "恢复倒计时", "恢复定时", "恢复计时",
    "接着本步计时", "接着倒计时", "接着走计时", "接着计时",
    "把本步计时继续", "把本步计时恢复", "把计时继续", "把计时恢复",
    "把倒计时继续", "把倒计时恢复",
    "倒计时继续", "倒计时恢复", "计时继续", "计时恢复",
)


def _timer_norm(text: str) -> str:
    t = _clean(text)
    while t:
        new = _TIMER_LEAD.sub("", t)
        if new == t:
            break
        t = new
    return t


def _timer_prefix_hit(t: str, prefixes: tuple[str, ...]) -> bool:
    """前缀命中后要求自然收尾/后续从句，避免「计时暂停菜」这类名词误判。"""
    for k in prefixes:
        if not t.startswith(k):
            continue
        rest = t[len(k):]
        if not rest:
            return True
        if rest.startswith((
                "吧", "啊", "呀", "哦", "呢", "啦", "嘛", "了",
                "谢谢", "谢了", "好吗", "行吗", "可以吗", "一下", "下", "器",
                # 「暂停计时，我去接电话」_clean 去掉逗号后的自然从句开头
                "我", "你", "咱", "先", "要", "去", "等", "帮", "麻烦", "现在")):
            return True
    return False


def is_timer_pause_request(text: str) -> bool:
    """识别「暂停本步计时」等显式口令；不抢裸「暂停」（停止播报）。"""
    t = _timer_norm(text)
    if not t:
        return False
    if _timer_prefix_hit(t, _TIMER_PAUSE_PREFIXES):
        return True
    return bool(_TIMER_PAUSE_STRUCT.match(t))


def is_timer_resume_request(text: str) -> bool:
    """识别「继续/恢复本步计时」；不抢裸「继续」（下一步）与「继续做」（续做）。"""
    t = _timer_norm(text)
    if not t:
        return False
    return _timer_prefix_hit(t, _TIMER_RESUME_PREFIXES)


# ---------------------------------------------------------------- 计时加时 / 再等一会儿（第九轮）
# 厨房时序：闹钟响了用户说「再等2分钟 / 再加1分钟」，或计时中想多炖一会儿。
# 只认带明确时长或「一会儿」的加时说法；时长支持阿拉伯/中文数字、分+秒、
# 两分半、半分钟；一次最多 30 分钟（超过由内核诚实拒绝，不偷偷截断）。

_TIMER_EXTEND_MAX_SEC = 30 * 60
_TIMER_EXTEND_LEAD = re.compile(
    r"^(?:那你就|那就|那|好的|好|行|可以|嗯|我们|咱们|帮我|麻烦你|麻烦|"
    r"请你|请|直接|要不|还是|现在|先|我|要|再帮我)+")
_TIMER_EXTEND_TAIL = re.compile(
    r"(?:吧|啊|呀|哦|呢|啦|嘛|了|谢谢|谢了|好吗|行吗|可以吗)+$")
_TIMER_CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_TIMER_EXTEND_RES = (
    re.compile(r"^再等(.+)$"),
    re.compile(r"^等(.+)$"),
    re.compile(r"^(?:再)?(?:多等|多)(.+)$"),
    re.compile(r"^(?:再)?(?:加|多加|增加|延长|多)(.+)$"),
    re.compile(r"^再(?:煮|炖|焖|烤|蒸|热|炒|煎|熬|煨|泡)(.+)$"),
    re.compile(r"^(?:把|将)?(?:本步|当前)?(?:的)?计时(?:器)?"
               r"(?:再)?(?:加|增加|延长|多)(.+)$"),
    re.compile(r"^(?:再)?加时(.+)$"),
)


def _cn_small_int(s: str) -> int | None:
    if not s:
        return None
    if s == "十":
        return 10
    if "十" in s:
        left, right = s.split("十", 1)
        tens = 1 if not left else _TIMER_CN_DIGITS.get(left)
        ones = 0 if not right else _TIMER_CN_DIGITS.get(right)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(s) == 1:
        return _TIMER_CN_DIGITS.get(s)
    return None


def _parse_extend_duration(raw: str) -> int | None:
    """把「2分钟 / 两分半 / 1分30秒 / 30秒 / 半分钟」解析成秒；非法返回 None。"""
    tok = _clean(raw)
    if not tok:
        return None
    # 半分钟 / 半小时
    if tok in ("半分钟", "半分"):
        return 30
    if tok in ("半小时", "半个钟头", "半个钟"):
        return 1800
    # 数字 + 单位（阿拉伯或中文）
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)(分钟|分|秒钟|秒|小时)$", tok)
    if m:
        val = float(m.group(1))
        unit = m.group(2)
        if unit == "小时":
            val *= 3600
        elif unit in ("分钟", "分"):
            val *= 60
        return int(round(val))
    m = re.match(r"^([零一二两三四五六七八九十]+)(分钟|分|秒钟|秒)$", tok)
    if m:
        n = _cn_small_int(m.group(1))
        if n is None:
            return None
        return n * 60 if m.group(2) in ("分钟", "分") else n
    # 「两分半 / 一分半钟 / 2分半」
    m = re.match(r"^([零一二两三四五六七八九十]+)分半(?:钟)?$", tok)
    if m:
        n = _cn_small_int(m.group(1))
        return None if n is None else n * 60 + 30
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)分半(?:钟)?$", tok)
    if m:
        return int(round(float(m.group(1)) * 60 + 30))
    # 「1分30秒 / 两分钟二十秒」
    m = re.match(r"^(.+?)(?:分钟|分)(.+?)秒(?:钟)?$", tok)
    if m:
        a_raw, b_raw = m.group(1), m.group(2)
        if re.match(r"^[0-9]+(?:\.[0-9]+)?$", a_raw):
            a = float(a_raw)
        else:
            a = _cn_small_int(a_raw)
        if re.match(r"^[0-9]+$", b_raw):
            b = int(b_raw)
        else:
            b = _cn_small_int(b_raw)
        if a is None or b is None:
            return None
        return int(round(float(a) * 60 + b))
    return None


def _parse_extend_duration_clause(frag: str) -> int | None:
    """时长后带自然从句（「再等2分钟我去接个电话」）时截取开头的时长。"""
    if not frag:
        return None
    for end in range(len(frag), 0, -1):
        sec = _parse_extend_duration(frag[:end])
        if sec is None:
            continue
        rest = frag[end:]
        if (not rest or rest[0] in "，,。.！!吧啊呀哦呢啦嘛了"
                or rest.startswith(("我", "你", "帮", "麻烦", "先", "去",
                                    "等", "看", "接", "收", "谢谢",
                                    "现在", "要", "得"))):
            return sec
    return None


def parse_timer_extend_request(text: str) -> dict | None:
    """识别计时加时/再等一会儿；返回 {"kind":"extend","sec":N} 或 {"kind":"vague"}。"""
    t = _clean(text)
    if not t:
        return None
    t = _TIMER_EXTEND_TAIL.sub("", t)
    while t:
        new = _TIMER_EXTEND_LEAD.sub("", t)
        if new == t:
            break
        t = new
    if not t:
        return None
    # 模糊时长：只澄清不猜默认值
    if (t in ("再等", "等会儿", "等一会", "再等等", "加时", "延时", "延长时间",
              "再延时", "延长一点", "延长点", "再延长一点", "再延长点",
              "延长计时", "延长一下计时", "延长本步计时",
              "再多一点", "再加点时间", "再加一点时间")
            or re.match(r"^(?:再)?(?:多等|等)(?:一)?(?:会儿?|下)$", t)
            or re.match(r"^再(?:多)?(?:煮|炖|焖|烤|蒸|热|炒|煎|熬|煨|泡)"
                        r"(?:一)?(?:会儿?|会)$", t)):
        return {"kind": "vague"}
    for pat in _TIMER_EXTEND_RES:
        m = pat.match(t)
        if not m:
            continue
        sec = _parse_extend_duration(m.group(1))
        if sec is None:
            sec = _parse_extend_duration_clause(m.group(1))
        if sec is None or sec <= 0:
            continue
        return {"kind": "extend", "sec": sec,
                "too_long": sec > _TIMER_EXTEND_MAX_SEC}
    return None


def is_timer_extend_request(text: str) -> bool:
    return parse_timer_extend_request(text) is not None


# ---------------------------------------------------------------- 自然口语：进度 / 独立提醒 / 取消（第十轮）
# 烹饪模式默认不用点「问AI / 语音菜单」：进度与计时类口语本地确定性直达；
# 独立提醒（「2分钟后叫我」）与步骤计时并存，可单独取消，指标显示在计时 chip。

_TIMER_SET_LEAD = re.compile(
    r"^(?:那你就|那就|那|好的|好|行|可以|嗯|我们|咱们|帮我|帮忙|麻烦你|麻烦|"
    r"请你|请|给我|直接|要不|还是|现在|先|你|我|要|想|来|定个时|设个定时|"
    r"定个|设个|定一个|设一个|来一个|来个|开个|设置|开始|倒计时|定时|计时|定|设|过)+")
_CANCEL_TIMER_RE = re.compile(
    r"^(?:请|帮我|麻烦|把|将)?"
    r"(?:(?:刚才|刚刚|那个|这个|本步|当前|2分钟|两分钟)?的?"
    r"(?:计时|定时|定时器|倒计时|闹钟|提醒)"
    r"(?:先|给我)?(?:取消|关掉|关了|撤掉|撤销|不要了|停掉)"
    r"|取消(?:刚才|刚刚|那个|这个|本步|当前)?的?"
    r"(?:计时|定时|定时器|倒计时|闹钟|提醒)"
    r"|(?:取消|停止)(?:刚才|刚刚)?的?(?:提醒|叫我|叫醒)"
    r")"
    r"(?:吧|啊|呀|哦|呢|啦|嘛|了|谢谢|谢了)*$"
)
_CANCEL_ALARM_PHRASES = (
    "不用叫我", "不用叫我了", "不用提醒了", "不用提醒我", "不用提醒我了",
    "不用再提醒了", "不用再提醒我", "不用再叫我", "不用再叫我了",
    "不用提醒", "不用叫我",
    "别提醒了", "别提醒我了", "别提醒我", "别提醒", "别再提醒了", "别再提醒我",
    "别叫我了", "别叫我", "别再叫我了", "别再叫我", "不要提醒了",
    "不要提醒我", "不要再提醒了", "不要再提醒我", "不要叫我了", "不要再叫我了",
    "不要提醒", "不要叫我", "提醒取消", "把提醒取消", "把闹钟取消",
)


def is_timer_cancel_request(text: str) -> bool:
    """识别「取消计时/取消提醒/不用叫我」；裸「取消」留给 CookSession 按上下文判。"""
    t = _clean(text)
    if not t:
        return False
    t = _TIMER_EXTEND_TAIL.sub("", t)
    if t in _CANCEL_ALARM_PHRASES:
        return True
    # 「停止计时」历史上是 pause_timer，不能被取消语义抢走。
    if "停止计时" in t or "停止倒计时" in t:
        return False
    return bool(_CANCEL_TIMER_RE.match(t))


_TIMER_SET_AFTER_RE = re.compile(
    r"^(?:过|再过)?(.+?)(?:之后|以后|后)?(?:提醒|叫|喊|通知)(?:一下|下)?我(?:一下|下)?$")
_TIMER_SET_CALL_FIRST_RE = re.compile(
    r"^(?:提醒|叫|喊|通知)(?:一下|下)?我(.+?)(?:之后|以后|后)?$")
_TIMER_SET_DURATION_NOUN_RE = re.compile(
    r"^(.+?)(?:的)?(?:倒计时|计时|定时器?|闹钟|提醒)$")
_TIMER_SET_CUE_FIRST_RE = re.compile(
    r"^(?:定个时|设个定时|倒计时|定时|计时|定个|设个|定一个|设一个|来一个|来个|"
    r"定|设)(.+)$")
_TIMER_VAGUE_SET = (
    "等会儿叫我", "等会叫我", "等一会儿叫我", "过一会儿叫我", "过会儿叫我",
    "待会儿叫我", "待会叫我", "一会儿叫我", "晚点叫我", "回头叫我",
    "等会儿提醒我", "等会提醒我", "过一会儿提醒我", "待会儿提醒我",
    "一会儿提醒我", "晚点提醒我", "回头提醒我",
    "定个闹钟", "定个提醒", "定个定时", "设个闹钟", "设个提醒", "设个定时",
    "定个计时", "设个计时", "定个倒计时", "设个倒计时", "帮我定个闹钟",
    "帮我定个提醒", "定个时", "定个timer", "设个timer",
)


def parse_timer_set_request(text: str) -> dict | None:
    """识别「2分钟后叫我 / 提醒我两分钟后 / 定个2分钟计时」。

    返回 {"kind":"set","sec":N,"too_long":bool} 或 {"kind":"vague"}（只澄清不猜时长）。
    不匹配「再等2分钟」（加时由 parse_timer_extend_request 管）。
    """
    t = _clean(text)
    if not t:
        return None
    t = _TIMER_EXTEND_TAIL.sub("", t)
    had_cue = bool(re.match(
        r"^(?:定时|计时|倒计时|定个|设个|定一个|设一个|来一个|来个|定|设|提醒我|"
        r"叫我|喊我|通知我)", t))
    while t:
        new = _TIMER_SET_LEAD.sub("", t)
        if new == t:
            break
        t = new
    if not t:
        return None
    if t in _TIMER_VAGUE_SET or re.match(
            r"^(?:等|过|待)?(?:一)?会儿?(?:再)?(?:叫|提醒|喊)(?:一下|下)?我"
            r"(?:一下|下)?$", t):
        return {"kind": "vague"}
    has_cue = any(k in t for k in ("叫", "提醒", "喊", "通知",
                                   "计时", "定时", "倒计时", "闹钟", "timer"))
    if not has_cue and not had_cue:
        return None
    # 排除的是疑问/否定说法，避免把「2分钟到了吗」当设提醒
    if any(k in t for k in ("几点", "了吗", "到了吗", "还要多久", "还剩")):
        return None
    if had_cue and not has_cue:
        sec = _parse_extend_duration(t)
        if sec is None:
            sec = _parse_extend_duration_clause(t)
        if sec is not None and sec > 0:
            return {"kind": "set", "sec": sec,
                    "too_long": sec > _TIMER_EXTEND_MAX_SEC}
        return None
    candidates: list[str] = []
    for pat in (_TIMER_SET_AFTER_RE, _TIMER_SET_CALL_FIRST_RE,
                _TIMER_SET_DURATION_NOUN_RE, _TIMER_SET_CUE_FIRST_RE):
        m = pat.match(t)
        if m:
            candidates.append(m.group(1))
    for frag in candidates:
        sec = _parse_extend_duration(frag)
        if sec is None:
            sec = _parse_extend_duration_clause(frag)
        if sec is not None and sec > 0:
            return {"kind": "set", "sec": sec,
                    "too_long": sec > _TIMER_EXTEND_MAX_SEC}
    return None


_PROGRESS_VERBS = (
    "炒", "做", "煮", "煎", "炖", "烤", "蒸", "烧", "熬", "焖", "弄",
    "烹饪", "处理",
)
_PROGRESS_KEYS = (
    "进度", "到哪", "做到哪", "什么情况", "怎么样了", "咋样了", "啥样了",
    "如何了", "怎么样", "咋样", "如何", "啥样",
)
_PROGRESS_STRIP_LEAD = re.compile(
    r"^(?:我想知道|我想看看|我想看|看看|快说说|说说|告诉我|那|现在|目前|当前|"
    r"这会儿|眼下|这(?:道)?菜|菜|饭)+")
_PROGRESS_STRIP_TAIL = re.compile(r"(?:了|啦|呀|啊|呢|吗|吧)+$")


def is_cooking_progress_query(text: str) -> bool:
    """识别「现在炒的咋样了 / 做到哪了 / 进度怎么样」等进度查询。"""
    t = _clean(text)
    if not t:
        return False
    t = _PROGRESS_STRIP_TAIL.sub("", t)
    if not t:
        return False
    if not any(k in t for k in _PROGRESS_KEYS):
        return False
    # 只有「怎么样了/咋样」不够，必须带做菜动词或明确进度词，避免把
    # 「火候怎么样」这类菜谱问答抢成进度查询。
    if any(v in t for v in _PROGRESS_VERBS):
        return True
    if any(k in t for k in ("进度", "到哪", "做到哪", "什么情况")):
        return True
    return bool(re.match(
        r"^(?:现在|目前|当前|这会儿|眼下)?(?:咋样|怎么样|如何|啥样|什么情况)$", t))


# ---------------------------------------------------------------- 澄清 / 纠正 / 回退（第四轮）
# 对标 SOTA 语音 Agent 的对话修复能力：用户问选项细节不等于下单；说“上一步”是可控回退；
# 推荐后说“改食材”能回到核对页，而不是掉进“没听出食材”的未知分支。

_POOL_EDIT_KEYS = (
    "改食材", "改一下食材", "改以下食材", "改下食材",
    "换食材", "重选食材", "重新选食材", "重新盘点",
    "返回食材", "回到食材", "回食材页", "回到食材页", "返回选食材", "回到选食材",
    "食材不对", "不对重新选", "重新核对食材", "重新核对", "核对食材",
    "食材要改", "食材需要改", "调整食材", "调整一下食材", "重新识别食材",
)


def is_pool_edit_request(text: str) -> bool:
    """识别“改食材 / 回到食材核对”的显式回退请求；不抢“换一道/换一个”换菜语义。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|好|我要|我想|帮我|麻烦|请)+", "", t)
    return any(k in t for k in _POOL_EDIT_KEYS)


_UNDO_RE = re.compile(
    r"^(?:(?:帮我|麻烦|请)?"
    r"(?:撤销(?:上一步|刚才那步|刚才)?"
    r"|(?:退回|退回到|回到|返回到?|返回)(?:上一步|前一步)"
    r"|退一步|往回退(?:一步)?|上一步|刚才那步不算|说错了(?:重来)?(?:上一步)?)"
    r")(?:吧|啊|呀|哦|呢)*$"
)


def is_undo_request(text: str) -> bool:
    """识别做菜时“回退上一步”的控制口令；问句“上一步是什么”不算回退。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|好|快|我要|我想|要|想|帮我|麻烦|请)+", "", t)
    if is_prev_step_question(t):
        return False
    return bool(_UNDO_RE.match(t))


_PREV_STEP_Q_RES = (
    re.compile(r"^(?:那|嗯|请问)?(?:上一步|前一步|刚才那一步|刚才一步)"
               r"(?:是|做的|做了|讲的是?)?(?:什么|啥|哪一步)(?:来着)?$"),
    re.compile(r"^(?:那|嗯|请问)?(?:上一步|前一步)(?:内容)?(?:是什么|是啥|做了啥|做了什么)(?:来着)?$"),
)


def is_prev_step_question(text: str) -> bool:
    """“上一步是什么/做了啥”是查询，不触发回退，也不改当前步骤。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|请问)+", "", t)
    return any(p.match(t) for p in _PREV_STEP_Q_RES)


_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_OPTION_RE = re.compile(r"(第)?([0-9]+|[零一两二三四五六七八九十]+)(个|道|样|份|号)")


def _cn_to_index_num(token: str) -> int | None:
    if token.isdigit():
        try:
            return int(token)
        except (TypeError, ValueError, OverflowError):
            return None
    if token == "十":
        return 10
    if len(token) == 1:
        return _CN_NUM.get(token)
    if len(token) == 2 and token[0] == "十":
        return 10 + _CN_NUM.get(token[1], 0)
    if len(token) == 2 and token[1] == "十":
        return _CN_NUM.get(token[0], 0) * 10
    return None


def option_indices(text: str) -> list[int]:
    """从“第一个和第二个哪个快”里稳定抽出 0-based 选项序号（去重保序）。"""
    t = _clean(text)
    if not t:
        return []
    out: list[int] = []
    for m in _OPTION_RE.finditer(t):
        has_di, token, unit = m.group(1), m.group(2), m.group(3)
        # 「两个/三个」没「第」是数量不是序号；「一号/二号」带「号」是序数口语。
        if not has_di and not token.isdigit() and unit != "号":
            continue
        n = _cn_to_index_num(token)
        if not isinstance(n, int) or not (1 <= n <= 99):
            continue
        idx = n - 1
        if idx not in out:
            out.append(idx)
    return out


_OPTION_Q_MARKERS = (
    "是什么", "是啥", "叫什么", "叫啥", "什么名字", "啥名字", "名字", "啥菜",
    "什么菜", "怎么样", "怎样", "如何", "好吃吗", "难吗", "难不难",
    "多久", "几分钟", "多少步", "几步", "缺什么", "缺啥", "用什么", "要什么",
    "介绍", "说说", "讲讲", "怎么做", "咋做", "能做吗", "行吗", "适合", "简单吗",
    "麻烦吗", "快吗",
)
_OPTION_Q_DEICTIC = (
    "这个怎么样", "这道怎么样", "这道菜怎么样", "这个难吗", "这道难吗",
    "这道菜难吗", "这个多久", "这个要多久", "这道要多久", "这道菜要多久",
    "这个缺什么", "这道缺什么", "这道菜缺什么",
    "这个是什么", "这道是什么", "这道菜是什么", "这个叫什么", "这道叫什么",
)


def is_option_inquiry(text: str) -> bool:
    """问某道推荐菜的细节（第二个怎么样/第二道要多久/那个呢），不是选它开做。"""
    t = _clean(text)
    if not t:
        return False
    t = re.sub(r"^(?:那|嗯|请问)+", "", t)
    if is_compare_request(t):
        return False
    if any(k in t for k in _OPTION_Q_DEICTIC):
        return True
    idxs = option_indices(t)
    if not idxs:
        return False
    if any(k in t for k in _OPTION_Q_MARKERS):
        return True
    return t.endswith("呢") or t.endswith("如何")


_COMPARE_KEYS = (
    "哪个快", "哪个更快", "哪个简单", "哪个容易", "哪个省事", "哪个好做",
    "哪个用时短", "哪个时间短", "哪个缺", "哪个好", "有什么区别", "有啥区别",
    "什么区别", "对比", "比较一下", "比较", "差别", "不一样",
)


def is_compare_request(text: str) -> bool:
    """识别“第一个和第二个哪个快/有什么区别”的对比问句。"""
    t = _clean(text)
    if not t:
        return False
    if any(k in t for k in _COMPARE_KEYS):
        return True
    idxs = option_indices(t)
    return len(idxs) >= 2 and any(k in t for k in ("哪个", "哪道", "谁"))


def _dish_profile(dish, ingredients=None) -> dict:
    if not isinstance(dish, dict):
        return {"name": "", "used": [], "missing": [], "mins": 0,
                "steps": 0, "has_ingredients": bool(ingredients)}
    name = str(dish.get("name") or "").strip()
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
    try:
        mins = int(float(dish.get("mins", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        mins = 0
    if not (0 < mins < 24 * 60):
        mins = 0
    raw_steps = dish.get("steps")
    if isinstance(raw_steps, str):
        steps = 1 if raw_steps.strip() else 0
    elif isinstance(raw_steps, (list, tuple)):
        steps = len([x for x in raw_steps if str(x or "").strip()])
    else:
        steps = 0
    return {"name": name, "used": used, "missing": missing,
            "mins": mins, "steps": steps,
            "has_ingredients": bool(ingredients)}


def describe_option(index, dish, ingredients=None) -> str:
    """把某道推荐菜讲清楚（耗时/步数/用上什么/还差什么），不改会话状态。"""
    p = _dish_profile(dish, ingredients)
    try:
        idx = max(0, int(index))
    except (TypeError, ValueError, OverflowError):
        idx = 0
    if not p["name"]:
        return "这道菜的资料还不完整；想知道具体做法，先开始教学看步骤。"
    facts = []
    if p["mins"]:
        facts.append(f"约{p['mins']}分钟")
    if p["steps"]:
        facts.append(f"共{p['steps']}步")
    if p["missing"]:
        facts.append(f"还差{'、'.join(p['missing'][:4])}，先买齐更好做")
    elif p["used"]:
        facts.append(f"用上了{'、'.join(p['used'][:4])}，食材齐全")
    body = f"，{'，'.join(facts)}" if facts else ""
    return f"第{idx + 1}个是「{p['name']}」{body}。"


def compare_options(dishes, indices, ingredients=None) -> str:
    """用确定性字段做两道（最多三道）推荐对比；不评价口味/健康，不编造数据。"""
    items = list(dishes or []) if isinstance(dishes, (list, tuple)) else []
    idxs: list[int] = []
    for raw in (indices or []):
        try:
            i = int(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if 0 <= i < len(items) and i not in idxs:
            idxs.append(i)
    if len(idxs) < 2:
        return "现在就推荐了 1 道菜，没有别的可对比；想知道细节可以问「第二个怎么样」。"
    profiles = [(i, _dish_profile(items[i], ingredients)) for i in idxs[:3]]
    clauses = []
    for i, p in profiles:
        name = p["name"] or "这道菜"
        facts = []
        if p["mins"]:
            facts.append(f"约{p['mins']}分钟")
        if p["missing"]:
            facts.append(f"还差{'、'.join(p['missing'][:2])}")
        elif p["used"]:
            facts.append("食材齐全")
        suffix = f"，{'，'.join(facts)}" if facts else ""
        clauses.append(f"第{i + 1}个「{name}」{suffix}")
    msg = "对比一下：" + "；".join(clauses) + "。"
    with_mins = [(p["mins"], i, p["name"]) for i, p in profiles if p["mins"] > 0]
    if len(with_mins) >= 2:
        low = min(x[0] for x in with_mins)
        fastest = [x for x in with_mins if x[0] == low]
        if len(fastest) == 1 and len({x[0] for x in with_mins}) > 1:
            _m, i, name = fastest[0]
            msg += f"时间上第{i + 1}个「{name or '这道菜'}」更快。"
    missing_counts = [len(p["missing"]) for _i, p in profiles]
    if len(set(missing_counts)) > 1:
        low = min(missing_counts)
        winners = [(i, p) for i, p in profiles if len(p["missing"]) == low]
        if len(winners) == 1:
            i, p = winners[0]
            msg += f"食材上第{i + 1}个「{p['name'] or '这道菜'}」更齐全。"
    return msg


# ---------------------------------------------------------------- 忌口/偏好记忆（第五轮）
# SOTA 语音 Agent 不只回答当前一句，还要记住用户明确说过的长期约束（不吃辣/花生过敏），
# 并在下一次推荐/做菜时自动应用。这里做纯内核：解析 -> 合并/清除/查询 -> 过滤菜谱；
# 外显层（VoiceFlow / 板端 UI）只负责把结果说出来、落事件，不各自发明规则。

_PREF_IGNORE_EXACT = {
    "不做了", "不做菜", "不做饭", "不做菜了", "不做饭了", "不吃了", "算了",
    "取消", "退出", "结束", "停止", "换一道", "换一个", "随便", "都行",
    "不知道", "你看着办", "没有", "不用了",
}
_PREF_STOP_TOKENS = {
    "这个", "那个", "这道", "那道", "它", "它们", "这些", "那些", "什么", "啥",
    "哪些", "东西", "饭", "菜", "菜了", "饭了", "了", "早饭", "午饭", "晚饭",
    "早餐", "午餐", "晚餐", "外卖", "别人", "你", "我",
}
_PREF_OPTION_RE = re.compile(
    r"^(?:第[0-9零一两二三四五六七八九十]+(?:个|道|盘|份|样)?|这个|那个|这道|那道|它|它们)$")
_PREF_AVOID_RE = re.compile(
    r"(?:不要放|不要做|别放|不放|别做|不做|不能吃|吃不了|不想吃|不要吃|别吃|"
    r"不吃|不碰|不喝|忌口|忌|戒掉|戒|避开|不要|别)")
_PREF_SPLIT_RE = re.compile(r"(?:以及|还有|和|跟|及|与|、|/)+")
_PREF_TAG_ALIASES = {
    "辣": "辣", "辣的": "辣", "辣菜": "辣", "辣椒": "辣", "香辣": "辣",
    "麻辣": "辣", "微辣": "辣", "太辣": "辣", "很辣": "辣",
    "甜": "甜", "甜的": "甜", "甜食": "甜", "甜品": "甜", "甜菜": "甜",
    "汤": "汤", "汤类": "汤", "汤菜": "汤",
    "凉菜": "凉菜", "凉拌": "凉菜", "凉拌菜": "凉菜", "凉的": "凉菜",
    "主食": "主食", "主食类": "主食",
}
_PREF_GROUPS = {
    "肉": ("五花肉", "猪里脊", "排骨", "前腿肉", "猪肝", "猪肉末",
           "牛肉", "牛腩", "羊肉", "鸡肉", "鸡胸肉", "鸡翅", "鸡腿"),
    "荤": ("五花肉", "猪里脊", "排骨", "前腿肉", "猪肝", "猪肉末",
           "牛肉", "牛腩", "羊肉", "鸡肉", "鸡胸肉", "鸡翅", "鸡腿"),
    "海鲜": ("鲫鱼", "鲈鱼", "带鱼", "黄花鱼", "巴沙鱼", "龙利鱼",
             "虾", "虾仁", "蛤蜊"),
    "水产": ("鲫鱼", "鲈鱼", "带鱼", "黄花鱼", "巴沙鱼", "龙利鱼",
             "虾", "虾仁", "蛤蜊"),
}


def _pref_clauses(text: str) -> list[str]:
    out = []
    for raw in re.split(r"[，,。；;！!？?：:]", str(text or "")):
        c = re.sub(r"[\s~～…]+", "", raw).lower()
        if c:
            out.append(c)
    return out


def _pref_flat(text: str) -> str:
    return re.sub(r"[\s，,。；;！!？?：:、~～…]+", "", str(text or "")).lower()


_PREF_KEEP_TOKENS = {
    "香菜", "青菜", "白菜", "娃娃菜", "空心菜", "油麦菜", "生菜", "包菜",
    "菠菜", "芹菜", "韭菜", "芥菜", "榨菜", "泡菜", "酸菜", "梅干菜",
}


def _pref_token(raw: str) -> str:
    s = re.sub(r"[\s~～…]+", "", str(raw or "")).lower()
    s = re.sub(
        r"^(?:吃|喝|任何|所有|一切|含|带|有|一点|太|很|特别|超级|比较|那么|这么|再|老是|总是)+",
        "", s)
    if s in _PREF_TAG_ALIASES:       # 「凉菜/甜菜/汤菜」先按标签识别，别被“菜”后缀截断
        return s.strip()
    if s in _PREF_KEEP_TOKENS:       # 香菜/青菜/白菜不是「辣菜」那种标签后缀
        return s.strip()
    s = re.sub(r"(?:的菜|的东西|的食物|的饭|的|菜|类|了)+$", "", s)
    return s.strip()


def _pref_tag(token: str) -> str:
    t = str(token or "").strip().lower()
    if not t:
        return ""
    if t in _PREF_TAG_ALIASES:
        return _PREF_TAG_ALIASES[t]
    if t.endswith("辣") and len(t) <= 4:
        return "辣"
    return ""


def _dedupe(items) -> list[str]:
    out = []
    for x in items:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _parse_preference_set_clause(clause: str, *, known_dishes=(),
                                 normalizer=None, known_ingredients=None):
    """解析单个分句里的「我不吃X / 对X过敏 / 别做X」，返回 set/unsupported 或 None。"""
    c = str(clause or "").strip()
    if not c:
        return None
    for d in (known_dishes or ()):
        name = str(d or "").strip()
        if name and name in c:
            return None              # 「我不吃西红柿炒鸡蛋」是拒选这道菜，不是长期忌口

    raw_parts: list[str] = []
    is_allergy = "过敏" in c
    if is_allergy:
        body = c.split("过敏", 1)[0]
        body = re.sub(r"^(?:我|现在|最近|以前|一直|好像|可能|有点)+", "", body)
        body = re.sub(r"^(?:对|吃)+", "", body)
        if not body:
            return None
        raw_parts = _PREF_SPLIT_RE.split(body)
    else:
        m = _PREF_AVOID_RE.search(c)
        if not m:
            return None
        rest = c[m.end():].strip()
        if not rest:
            return None
        # 「不要/别」单独出现太宽（"先别继续 / 别说了 / 别动"），只有后面明确是
        # 已标注的忌口标签或食材才当偏好；否则原样交回 cook/stop 状态机。
        raw_parts = _PREF_SPLIT_RE.split(rest)
        if m.group(0) in ("不要", "别"):
            for raw in raw_parts:
                tok = _pref_token(raw)
                if not tok:
                    continue
                if (_pref_tag(tok) or tok in _PREF_GROUPS
                        or (known_ingredients is not None
                            and tok in known_ingredients)):
                    continue
                return None

    tags: list[str] = []
    ings: list[str] = []
    unsupported: list[str] = []
    saw_token = False
    for raw in raw_parts:
        part = str(raw or "").strip()
        if not part:
            continue
        if any(str(d or "").strip() and str(d) in part for d in (known_dishes or ())):
            return None
        t = _pref_token(part)
        if not t:
            continue
        saw_token = True
        if _PREF_OPTION_RE.match(t) or re.search(r"第[0-9零一两二三四五六七八九十]+[个道盘份]", t):
            return None
        if t in _PREF_STOP_TOKENS:
            continue
        tag = _pref_tag(t)
        if tag:
            tags.append(tag)
            continue
        if t in _PREF_GROUPS:
            ings.extend(_PREF_GROUPS[t])
            continue
        ing = t
        if normalizer is not None:
            try:
                ing = str(normalizer(t) or t).strip().lower()
            except Exception:  # noqa: BLE001 — 脏 normalizer 不回退成崩溃
                ing = t
        if not ing or ing in _PREF_STOP_TOKENS:
            continue
        if known_ingredients is not None and ing not in known_ingredients:
            unsupported.append(ing)
            continue
        ings.append(ing)

    if not saw_token:
        return None
    tags = _dedupe(tags)
    ings = _dedupe(ings)
    if tags or ings:
        out = {"action": "set", "tags": tags, "ingredients": ings}
        if is_allergy:
            out["allergy"] = True
        if unsupported:
            out["unsupported"] = _dedupe(unsupported)
        return out
    if unsupported:
        return {"action": "unsupported", "terms": _dedupe(unsupported)}
    return None


def parse_preference_statement(text: str, *, known_dishes=(),
                               normalizer=None, known_ingredients=None):
    """识别饮食偏好语句：查询 / 全部或单项取消 / 设置忌口；非偏好返回 None。

    只认确定性模式；否定选项（不吃第一个/别做某道菜）和退出语不误吞。
    """
    flat = _pref_flat(text)
    if not flat or flat in _PREF_IGNORE_EXACT:
        return None

    # 1) 查询当前忌口（"我忌口什么 / 我的忌口 / 你记得我不吃什么"）
    if (re.search(r"(?:我|咱们|我们)(?:现在|目前|平时|最近)?(?:有)?(?:什么|哪些|啥)?忌口", flat)
            or re.search(r"我忌口(?:什么|啥|有哪些)", flat)
            or re.search(r"^(?:我)?(?:现在|平时)?(?:不吃|不能吃)(?:什么|啥|哪些)(?:来着)?$", flat)
            or re.search(r"^(?:你)?记得我.*(?:忌口|不吃)", flat)
            or flat in ("我的忌口", "我的忌口是什么", "我有什么不吃", "我有什么不能吃",
                        "我不吃什么", "我不能吃什么", "我的饮食禁忌",
                        "我的饮食禁忌是什么", "我没有忌口", "我没忌口")):
        return {"action": "query"}

    # 2) 清掉全部忌口（锚定整句，避免「取消忌口虾」被吞成清空全部）
    if re.match(
            r"^(?:我|咱们|我们)?(?:现在|以后|都)?(?:不忌口了?|不用忌口了?|"
            r"取消(?:所有|全部)?忌口|清除(?:所有|全部)?忌口|清空忌口|忘掉忌口|"
            r"把?忌口(?:都|全部)?(?:取消|清掉|清除)了?|什么都能吃|什么都吃|"
            r"不挑食了|没有忌口了)$", flat):
        return {"action": "clear", "all": True, "tags": [], "ingredients": []}

    # 3) 清掉单项（"我可以吃辣了 / 不用避花生了 / 取消忌口虾"）：先于设置匹配，
    #    避免"可以吃辣了"被当成别的否定语句。
    clear_base = re.sub(r"(?:了|吗|吧|啊|呀|呢)+$", "", flat)
    if not any(str(d or "").strip() and str(d) in clear_base
               for d in (known_dishes or ())):
        m = (re.match(r"^(?:我)?(?:现在|以后|最近)?(?:可以|能|又能)吃(.+)$", clear_base)
             or re.match(r"^(.+?)(?:可以|能)吃$", clear_base)
             or re.match(r"^(?:不用|不用再|别再|不需要)(?:避开?|忌口?|忌|戒)(.+)$", clear_base)
             or re.match(r"^(?:取消|清除|删掉|去掉|忘掉)(?:忌口|不吃|忌)(.+)$", clear_base)
             or re.match(r"^把?(?:忌口|不吃|忌)(.+?)(?:取消|清掉|清除|去掉)$", clear_base))
        if m:
            token = _pref_token(m.group(1))
            if token and token not in _PREF_STOP_TOKENS and not _PREF_OPTION_RE.match(token):
                tag = _pref_tag(token)
                if tag:
                    return {"action": "clear", "all": False, "tags": [tag],
                            "ingredients": []}
                ing = token
                if normalizer is not None:
                    try:
                        ing = str(normalizer(token) or token).strip().lower()
                    except Exception:  # noqa: BLE001
                        ing = token
                return {"action": "clear", "all": False, "tags": [],
                        "ingredients": [ing]}

    # 4) 设置忌口：合并同一句里的多个忌口分句（"不吃辣，也不吃花生"）
    tags: list[str] = []
    ings: list[str] = []
    unsupported: list[str] = []
    found = False
    is_allergy = False
    for clause in _pref_clauses(text):
        got = _parse_preference_set_clause(
            clause, known_dishes=known_dishes, normalizer=normalizer,
            known_ingredients=known_ingredients)
        if got is None:
            continue
        if got.get("action") == "set":
            found = True
            tags.extend(got.get("tags") or [])
            ings.extend(got.get("ingredients") or [])
            unsupported.extend(got.get("unsupported") or [])
            is_allergy = is_allergy or bool(got.get("allergy"))
        elif got.get("action") == "unsupported":
            unsupported.extend(got.get("terms") or [])
    tags = _dedupe(tags)
    ings = _dedupe(ings)
    unsupported = _dedupe(unsupported)
    if found:
        out = {"action": "set", "tags": tags, "ingredients": ings}
        if is_allergy:
            out["allergy"] = True
        if unsupported:
            out["unsupported"] = unsupported
        return out
    if unsupported:
        return {"action": "unsupported", "terms": unsupported}
    return None


def _dish_ingredient_haystack(dish, normalizer=None) -> str:
    if not isinstance(dish, dict):
        return ""
    parts = [dish.get("name", "")]
    for key in ("needs", "steps"):
        v = dish.get(key) or []
        if isinstance(v, str):
            v = [v]
        elif not isinstance(v, (list, tuple, set)):
            v = []
        parts.extend(v)
    chunks = []
    for p in parts:
        s = str(p or "").strip().lower()
        if not s:
            continue
        chunks.append(s)
        if normalizer is not None:
            try:
                n = str(normalizer(s) or "").strip().lower()
                if n:
                    chunks.append(n)
            except Exception:  # noqa: BLE001
                pass
    return " ".join(chunks)


def dish_has_ingredient(dish, ingredient: str, normalizer=None) -> bool:
    """菜名/needs/步骤文本里是否出现该食材（保守过滤，不做隐藏调料推断）。"""
    term = str(ingredient or "").strip().lower()
    if not term:
        return False
    hay = _dish_ingredient_haystack(dish, normalizer=normalizer)
    if term in hay:
        return True
    if normalizer is not None:
        try:
            n = str(normalizer(term) or "").strip().lower()
        except Exception:  # noqa: BLE001
            n = term
        if n and n != term and n in hay:
            return True
    return False


class PreferenceMemory:
    """线程安全的会话级忌口记忆：合并、清除、查询，并过滤菜谱/推荐列表。"""

    def __init__(self, *, avoid_tags=(), avoid_ingredients=(), normalizer=None):
        self._lock = threading.RLock()
        self._normalizer = normalizer
        self._tags: list[str] = []
        self._ingredients: list[str] = []
        self.add(avoid_tags=avoid_tags, avoid_ingredients=avoid_ingredients)

    def _norm_tag(self, raw) -> str:
        t = _pref_token(raw)
        return _pref_tag(t) or t

    def _norm_ing(self, raw) -> str:
        t = str(raw or "").strip().lower()
        if not t:
            return ""
        if self._normalizer is not None:
            try:
                t = str(self._normalizer(t) or t).strip().lower()
            except Exception:  # noqa: BLE001
                pass
        return t

    def add(self, *, avoid_tags=(), avoid_ingredients=()):
        with self._lock:
            for raw in (avoid_tags if isinstance(avoid_tags, (list, tuple, set)) else
                        ([avoid_tags] if isinstance(avoid_tags, str) else ())):
                tag = self._norm_tag(raw)
                if tag and tag not in self._tags:
                    self._tags.append(tag)
            for raw in (avoid_ingredients if isinstance(
                    avoid_ingredients, (list, tuple, set)) else
                    ([avoid_ingredients] if isinstance(avoid_ingredients, str) else ())):
                ing = self._norm_ing(raw)
                if ing and ing not in self._ingredients:
                    self._ingredients.append(ing)

    def _note_locked(self) -> str:
        return "、".join(sorted(self._tags) + sorted(self._ingredients))

    def note(self) -> str:
        with self._lock:
            return self._note_locked()

    def filters(self) -> dict:
        with self._lock:
            return {"avoid_tags": tuple(sorted(self._tags)),
                    "avoid_ingredients": tuple(sorted(self._ingredients))}

    def snapshot(self) -> dict:
        with self._lock:
            return {"tags": sorted(self._tags),
                    "ingredients": sorted(self._ingredients)}

    def restore(self, snapshot) -> None:
        """从持久化快照恢复偏好；脏/截断字段忽略，归一后去重，不让坏文件污染记忆。"""
        tags_raw, ings_raw = [], []
        if isinstance(snapshot, dict):
            tags_raw = snapshot.get("tags")
            ings_raw = snapshot.get("ingredients")
        tags: list[str] = []
        ings: list[str] = []
        if isinstance(tags_raw, (list, tuple, set)):
            for raw in list(tags_raw)[:80]:
                if not isinstance(raw, str):
                    continue
                tag = self._norm_tag(raw)
                if tag and tag not in tags:
                    tags.append(tag)
        if isinstance(ings_raw, (list, tuple, set)):
            for raw in list(ings_raw)[:80]:
                if not isinstance(raw, str):
                    continue
                ing = self._norm_ing(raw)
                if ing and ing not in ings:
                    ings.append(ing)
        with self._lock:
            self._tags = tags
            self._ingredients = ings

    def apply(self, text: str, *, known_dishes=(), known_ingredients=None) -> dict | None:
        """吃一句 ASR 文本；非偏好返回 None，否则应用并返回统一结果 dict。"""
        flat = _pref_flat(text)
        if not flat or flat in _PREF_IGNORE_EXACT:
            return None
        parsed = parse_preference_statement(
            text, known_dishes=known_dishes, normalizer=self._normalizer,
            known_ingredients=known_ingredients)
        if parsed is None:
            return None
        action = parsed.get("action", "")
        with self._lock:
            if action == "query":
                note = self._note_locked()
                if note:
                    msg = (f"现在记着会避开：{note}。之后推荐会避开；"
                           "说「不忌口了」可以清掉。")
                else:
                    msg = ("现在没有记下忌口。可以直接说「我不吃辣」或"
                           "「我对花生过敏」。")
                return {"action": "query", "changed": False, "message": msg,
                        "filters": self.filters(), "snapshot": self.snapshot()}
            if action == "unsupported":
                terms = _dedupe(parsed.get("terms") or [])
                term = terms[0] if terms else "这样东西"
                msg = (f"菜谱库没标「{term}」，我先不乱记；可以说不吃辣、"
                       "不吃花生这类具体忌口。")
                return {"action": "unsupported", "changed": False,
                        "message": msg, "terms": terms,
                        "filters": self.filters(), "snapshot": self.snapshot()}
            if action == "set":
                added_tags, added_ings = [], []
                for tag in parsed.get("tags") or []:
                    if tag not in self._tags:
                        self._tags.append(tag)
                        added_tags.append(tag)
                for ing in parsed.get("ingredients") or []:
                    if ing not in self._ingredients:
                        self._ingredients.append(ing)
                        added_ings.append(ing)
                changed = bool(added_tags or added_ings)
                note = self._note_locked()
                if changed:
                    msg = f"好，记下了；之后推荐会避开{note}。"
                else:
                    msg = f"已经记着会避开{note}，不用重复记。"
                unsupported = _dedupe(parsed.get("unsupported") or [])
                if unsupported:
                    msg += f"（「{'、'.join(unsupported)}」菜谱库没标，先没记）"
                allergy = bool(parsed.get("allergy"))
                if allergy:
                    msg += ("（过敏请仍核对配料表/向商家确认，菜谱过滤只能"
                            "避开明显含它的菜，不能替代过敏原核验）")
                return {"action": "set", "changed": changed, "message": msg,
                        "added_tags": added_tags, "added_ingredients": added_ings,
                        "unsupported": unsupported, "allergy": allergy,
                        "filters": self.filters(), "snapshot": self.snapshot()}
            if action == "clear":
                removed_tags, removed_ings = [], []
                if parsed.get("all"):
                    removed_tags = list(self._tags)
                    removed_ings = list(self._ingredients)
                    self._tags.clear()
                    self._ingredients.clear()
                    changed = bool(removed_tags or removed_ings)
                    msg = ("好，忌口清掉了，之后正常推荐。" if changed
                           else "现在本来就没有记下忌口。")
                else:
                    for tag in parsed.get("tags") or []:
                        if tag in self._tags:
                            self._tags.remove(tag)
                            removed_tags.append(tag)
                    for ing in parsed.get("ingredients") or []:
                        if ing in self._ingredients:
                            self._ingredients.remove(ing)
                            removed_ings.append(ing)
                    changed = bool(removed_tags or removed_ings)
                    if changed:
                        msg = f"好，{'、'.join(sorted(removed_tags + removed_ings))}不再避开，之后可以正常推荐。"
                    else:
                        asked = _dedupe((parsed.get("tags") or []) +
                                        (parsed.get("ingredients") or []))
                        msg = (f"之前没记下要避开{'、'.join(asked)}。" if asked
                               else "之前没记下这个忌口。")
                return {"action": "clear", "changed": changed, "message": msg,
                        "removed_tags": removed_tags,
                        "removed_ingredients": removed_ings,
                        "filters": self.filters(), "snapshot": self.snapshot()}
        return None

    def conflicts(self, dish) -> list[str]:
        """当前菜是否碰到已记下的忌口（标签或菜名/needs/步骤里的食材）。"""
        if not isinstance(dish, dict):
            return []
        with self._lock:
            tags = list(self._tags)
            ings = list(self._ingredients)
        dish_tags = dish.get("tags") or []
        if isinstance(dish_tags, str):
            dish_tags = [dish_tags]
        if not isinstance(dish_tags, (list, tuple, set)):
            dish_tags = []
        dset = {str(x or "").strip().lower() for x in dish_tags}
        out = [t for t in tags if t in dset]
        for ing in ings:
            if dish_has_ingredient(dish, ing, normalizer=self._normalizer):
                out.append(ing)
        return _dedupe(out)

    def filter_dishes(self, dishes) -> tuple[list, list]:
        items = list(dishes or []) if isinstance(dishes, (list, tuple)) else []
        kept, removed = [], []
        for d in items:
            if self.conflicts(d):
                removed.append(d)
            else:
                kept.append(d)
        return kept, removed
