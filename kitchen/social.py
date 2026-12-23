#!/usr/bin/env python3
"""社交化交互内核（inside-out social core）。

CRO「inside-out」把社交化从关系内核一路带到外显触点，而不是只改页面文案：

1. **关系时间感**：`ready_greeting()` 根据本地时段给出早上好/下午好/晚上好/夜深了；
2. **对话温度**：`is_social_ack()` / `ack_reply()` 识别「谢谢 / 辛苦了」并回一句人话，
   不再把感谢当成「没听出食材」或「没听懂」；
3. **状态感知的修复**：`cook_unknown_reply()` 在没听清时告诉用户当前第几步、怎么继续，
   而不是甩一句固定报错；
4. **内部记忆外显**：`last_cooked_dish()` / `continuity_line()` 从既有审计日志
   （`audit.jsonl` 的 cook/done 记录）提取上次做的菜，回到烹饪页时自然提起；
5. **体面的失败**：`voice_error_message()` 等把 Python 异常类名留在日志里，
   用户只看到「刚才没听清 + 怎么恢复」。

本模块纯函数、无硬件依赖；不改安全状态机，不编造未发生的记忆。
"""
from __future__ import annotations

import re
import time
from datetime import datetime

BASE_GREETING = "我在呢，说「今天吃什么」或「开始巡检」"

_PUNCT_RE = re.compile(r"[\s，。！？!?、,.~～…]+")
_SOCIAL_CORE = (
    r"(?:谢谢(?:你|您)?|多谢(?:你|您)?|谢了|感谢(?:你|您)?|辛苦了?|麻烦你了|"
    r"你真棒|真棒|你真厉害|真厉害|做得好|真贴心|真聪明)"
)
_SOCIAL_RE = re.compile(
    rf"^(?:嗯|好|好的|那个|真是|真|太|非常|很)*{_SOCIAL_CORE}"
    rf"(?:呀|啊|哦|呢|啦|了|哈|的|你们)?"
    rf"(?:{_SOCIAL_CORE}(?:呀|啊|哦|呢|啦|了|哈|的)?)*$"
)


def _clean(text: str) -> str:
    return _PUNCT_RE.sub("", str(text or ""))


def is_social_ack(text: str) -> bool:
    """纯感谢/夸奖（整句只含社交词）返回 True；带其它诉求的句子绝不误判。"""
    t = _clean(text)
    return bool(t and _SOCIAL_RE.match(t))


def ack_reply(phase: str = "idle") -> str:
    """对感谢/夸奖的回应；按会话阶段给人话，不改变任何业务状态。"""
    phase = str(phase or "idle").strip().lower()
    if phase == "done":
        return "不客气，能帮你把这顿饭做好我就放心啦。想吃下一顿，随时叫我。"
    if phase == "cooking":
        return "不客气，我就在旁边陪着你。说「下一步」，或者问「做到哪了」都行。"
    if phase == "choosing":
        return "不客气，慢慢挑。说「第一个」或菜名，我就开始教你做。"
    return "不客气，能帮上忙就好。想做饭或者看看灶台，随时叫我。"


def ready_greeting(now: float | None = None) -> str:
    """语音就绪问候：先按本地时间打招呼，再给两个高频口令。"""
    ts = time.time() if now is None else now
    try:
        hour = datetime.fromtimestamp(float(ts)).hour
    except (TypeError, ValueError, OverflowError, OSError):
        hour = datetime.now().hour
    if 5 <= hour < 11:
        lead = "早上好"
    elif 11 <= hour < 17:
        lead = "下午好"
    elif 17 <= hour < 23:
        lead = "晚上好"
    else:
        lead = "夜深了"
    return f"{lead}，{BASE_GREETING}"


def completion_voice(dish: str) -> str:
    """做菜完成态：事实句 + 辛苦啦 + 下一顿再来的回访钩子。"""
    name = str(dish or "").strip() or "这道菜"
    return (f"{name}做好了，趁热吃。"
            "今天也辛苦啦，慢慢享用；明天想吃什么，再来叫我。")


def cook_unknown_reply(dish: str, idx: int, total: int, done: bool,
                       attempt: int = 1, step: str = "") -> str:
    """做菜中没听懂：分级修复（第1次给状态+二选一，第2次收窄选项，第3次停止猜测）。

    保留「没听懂」诚实口径与当前进度/出口；环境噪声由上层（ambient 静默）拦截，
    只有显式手动/唤醒会话才走到这里。
    """
    name = str(dish or "").strip() or "这道菜"
    try:
        i = int(idx)
    except (TypeError, ValueError, OverflowError):
        i = 0
    try:
        n = int(total)
    except (TypeError, ValueError, OverflowError):
        n = 0
    try:
        tier = max(1, int(attempt))
    except (TypeError, ValueError, OverflowError):
        tier = 1
    if done:
        if tier <= 1:
            return (f"我在呢，刚才没听懂——{name}已经做好啦，慢慢享用。"
                    "想再听一遍最后一步说「重复」，想问别的说「问AI」。")
        if tier == 2:
            return (f"还是没听懂——{name}已经做好啦。"
                    "说「重复」听最后一步，或说「问AI」。")
        return (f"我先不猜了——{name}已经做好，屏幕上有最后一步；"
                "需要时说「重复」或「问AI」。")
    if i >= 1 and n >= 1:
        step_txt = str(step or "").strip()
        step_hint = f"，当前是「{step_txt[:18]}」" if step_txt else ""
        if tier <= 1:
            return (f"我在呢，刚才没听懂——现在第{i}步，共{n}步{step_hint}。"
                    "你是问「这一步多久」、这一步怎么做，还是让我「下一步」？"
                    "也可以直接说「问AI」。")
        if tier == 2:
            return (f"还是没听懂——还在第{i}步，共{n}步。"
                    "直接说「下一步」或「重复」；想问这一步怎么做或多久就直接问，"
                    "想自由问就说「问AI」。")
        return (f"我先不猜了——还在第{i}步，共{n}步；看屏幕，"
                "或者说「下一步」「重复」「问AI」。")
    if tier <= 1:
        return "我在呢，刚才没听懂——说「下一步」开始，或者问我「做到哪了」。"
    if tier == 2:
        return "还是没听懂——还没开始做。说「下一步」开始，或说「问AI」。"
    return "我先不猜了——还没开始做；看屏幕，或者说「下一步」「问AI」。"


def _dish_from_entry(entry: dict) -> str:
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    dish = str(meta.get("dish") or "").strip()
    if dish:
        return dish
    title = str(entry.get("title") or "").strip()
    if "做好了" in title and "·" in title:
        dish = title.split("·", 1)[1].strip()
    return dish


def last_cooked_dish(entries) -> dict | None:
    """从审计记录中找最近一条 kind=cook / action=done 的菜；坏数据静默跳过。"""
    if not isinstance(entries, (list, tuple)):
        return None
    best: dict | None = None
    best_ts = -1.0
    for item in entries:
        if not isinstance(item, dict):
            continue
        if item.get("kind") != "cook" or item.get("action") != "done":
            continue
        dish = _dish_from_entry(item)
        if not dish:
            continue
        try:
            ts = float(item.get("ts") or 0)
        except (TypeError, ValueError, OverflowError):
            ts = 0.0
        if best is None or ts > best_ts:
            best = {"dish": dish[:24], "ts": ts}
            best_ts = ts
    return best


def continuity_line(entries) -> str:
    """内部记忆外显：上次做的菜 → 一句自然的回访开场；无记录不硬编。"""
    last = last_cooked_dish(entries)
    if not last:
        return ""
    dish = last["dish"]
    if len(dish) > 14:
        dish = dish[:13] + "…"
    return f"上次做了「{dish}」· 今天想换一道吗？"


def recipe_landing_status(entries,
                          default: str = "把食材放镜头下，会自动识别；也可手机补图或随口说") -> str:
    hint = continuity_line(entries)
    if not hint:
        return default
    return f"{hint}放食材到镜头下，或直接说还有哪些食材"


def voice_error_message(page: str) -> str:
    """语音识别失败：把异常类名留在事件日志，用户看到的是可恢复的下一步。"""
    if str(page or "") == "recipe":
        return "刚才没听清，语音识别失败——再说一次，或者说「手机补图」"
    return "刚才没听清，语音识别失败——说「巡检 / 烹饪 / 今天吃什么」"


def recommend_error_message() -> str:
    return "推荐失败——别急，食材还在，再点「确认看推荐」试一次，或手机补图"


def upload_request_error_message() -> str:
    return "补图请求没发出去——确认手机和板子在同一局域网，再点一次「手机补图」"


def upload_merge_error_message() -> str:
    return "补拍合并失败——照片还在，再点「收补图」试一次，或直接用「随口说」"