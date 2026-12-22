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


# ---------------------------------------------------------------- 澄清 / 纠正 / 回退（第四轮）
# 对标 SOTA 语音 Agent 的对话修复能力：用户问选项细节不等于下单；说“上一步”是可控回退；
# 推荐后说“改食材”能回到核对页，而不是掉进“没听出食材”的未知分支。

_POOL_EDIT_KEYS = (
    "改食材", "改一下食材", "换食材", "重选食材", "重新选食材", "重新盘点",
    "返回食材", "回到食材", "返回选食材", "回到选食材", "食材不对",
    "不对重新选", "重新核对食材", "核对食材",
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
_OPTION_RE = re.compile(r"(第)?([0-9]+|[零一两二三四五六七八九十]+)(?:个|道|样|份|号)")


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
        has_di, token = m.group(1), m.group(2)
        # “两个/三个”没有“第”时是数量不是序号：只有阿拉伯数字才当序号（如 2个）。
        if not has_di and not token.isdigit():
            continue
        n = _cn_to_index_num(token)
        if not isinstance(n, int) or not (1 <= n <= 99):
            continue
        idx = n - 1
        if idx not in out:
            out.append(idx)
    return out


_OPTION_Q_MARKERS = (
    "是什么", "是啥", "怎么样", "怎样", "如何", "好吃吗", "难吗", "难不难",
    "多久", "几分钟", "多少步", "几步", "缺什么", "缺啥", "用什么", "要什么",
    "什么菜", "介绍", "说说", "讲讲", "能做吗", "行吗", "适合", "简单吗",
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
