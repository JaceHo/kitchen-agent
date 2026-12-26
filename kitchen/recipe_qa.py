#!/usr/bin/env python3
"""菜谱上下文问答（P1，确定性、无硬件依赖）。

SOTA 边端语音分层：
- L1 确定性命令/模板优先（本模块 + `cooking.parse_command`）；
- L2 当前菜谱上下文问答（这一步多久 / 整道菜多久 / 怎么做 / 火候 / 用量 / 食材 / 为什么）；
- L3 生成式问答只在显式「问AI / 教学模式」时走现有 MiniCPM-o 会话，
  绝不由环境噪声自动触发。

本模块只读菜谱字典和当前步骤状态，不编造菜谱没写的克数/原理；
答不上来时返回 None，由上层决定是否提示「问AI」。
"""
from __future__ import annotations

import math
import re

from . import social

_PUNCT_RE = re.compile(r"[\s，。！？!?、,.~～…]+")

_RECIPE_TIME_RE = re.compile(
    r"^(?:做|弄)?(?:这(?:道)?菜|这个菜|整个菜|整道菜|这顿|全部|总共|一共|整餐)"
    r"(?:大概|大约|差不多)?还?"
    r"(?:要|需要|得)?(?:做|煮|炒|弄|花)?"
    r"(?:多久|多长时间|多少分钟|几分钟)"
    r"(?:才能)?(?:做好|做完|完成)?$")
_STEP_TIME_RE = re.compile(
    r"^(?:(?:这|当前|现在|目前)一?步|本步|现在)?"
    r"(?:大概|大约|差不多)?还?"
    r"(?:要|需要|得)?"
    r"(?:做|煮|炒|炖|蒸|烤|煎|炸|焖|等|花)?"
    r"(?:多久|多长时间|多少分钟|几分钟)"
    r"(?:才能)?(?:做好|做完|完成)?$")

_DUR_TEXT_RE = re.compile(
    r"(\d+(?:\.\d+)?|[半一二两三四五六七八九十]+)\s*(?:个)?"
    r"(?:小时|分钟|分|秒钟|秒)")
_CN_DIGITS = {"半": 0.5, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 显式入口必须整句匹配：环境噪声里偶然出现「无问AI。」「请问AI…」绝不能拉起生成式。
_AI_LEAD_RE = (r"(?:(?:那|嗯|哦|好|好的|请|麻烦你?|帮我|我想|我要|想|现在|"
               r"那就|咱们?|你|来|就|一下){0,2})")
_AI_CORE_RE = (
    r"(?:"
    r"问(?:一下|一问)?ai(?:吧|啊|呀|模式|问答)?|"
    r"(?:打开|进入|开启|切换到?|启动)(?:问?ai)(?:模式|问答|助手)?|"
    r"(?:打开|进入|开启|切换到?|启动)(?:一下)?教学模式|"
    r"(?:打开|进入|开启|切换到?|启动)?(?:一下)?实时(?:对话|问答)(?:模式)?|"
    r"(?:问ai模式|用问ai|找问ai)|"
    r"ai问答|ai模式|教学模式|教学一下|"
    r"问个问题|有个问题|我有个问题|我(?:想|要)?问(?:个|一个)?问题|"
    r"教我(?:一下|学)?|学点东西|"
    r"(?:用|找)ai(?:问问|问问看|问问题|问|聊)"
    r")")
_AI_REQUEST_RE = re.compile(r"^" + _AI_LEAD_RE + _AI_CORE_RE + r"$")
# 显式「语音模式」口令（任意页面/模式可唤醒 Omni，且不得被「模式」后缀误判为菜谱模式）。
_VOICE_MODE_RE = re.compile(
    r"^(?:(?:请|麻烦你?|帮我|我想|我要|想|现在|那就|咱们?|你))?"
    r"(?:(?:打开|进入|开启|切换到?|切换|启动|回到|来|用)(?:一下)?)?"
    r"语[音因英阴](?:模[式试事是型]|问答|对话|助手)(?:模式)?(?:一下)?"
    r"(?:吧|啊|呀|哦|呢|嘛)?$"
)

# 手动/唤醒后的开放式问题：交给问AI（携带当前菜谱上下文）。
# 只匹配明确的疑问表达，避免把「还有西红柿吗」这类口述食材误判成开放问题。
_OPEN_Q_RE = re.compile(
    r"(?:为什么|为啥|怎么样|怎样|如何|有什么|"
    r"怎么(?:判断|选|挑|保存|搭配|处理|做好|办|吃|用|做(?!这(?:一)?步))|"
    r"能不能|可不可以|区别|原理|窍门|技巧|建议|好吃吗|"
    r"适合.{1,12}吗|会不会|是不是.{1,10}(?:更好|更健康|更省事)|"
    r"你觉得|用什么|放多少|加多少|要多少|多少度|多久|几分钟|"
    r"什么火|哪些|哪种|还能(?:怎么|做什么|做啥|用来做什么))"
)


def _norm(text: str) -> str:
    return _PUNCT_RE.sub("", str(text or ""))


def is_step_scoped_duration(text: str) -> bool:
    """带「这一步/这步/本步」的时长问句始终是 step_time（即使裸「需要多久」保留旧 status）。"""
    t = _norm(text)
    if not t:
        return False
    return bool(re.search(
        r"(?:这(?:一)?步|这步|当前这?步|本步).*(?:多久|多长时间|多少分钟|几分钟)",
        t))


def duration_intent(normalized_text: str) -> str | None:
    """已归一化文本 -> 'recipe_time' | 'step_time' | None。"""
    t = str(normalized_text or "")
    if not t:
        return None
    if _RECIPE_TIME_RE.match(t):
        return "recipe_time"
    if _STEP_TIME_RE.match(t):
        return "step_time"
    return None


def is_explicit_ai_request(text: str) -> bool:
    """显式请求进入问AI/教学模式（不是环境噪声，也不含「开始教学」）。"""
    t = _norm(text).lower()
    if not t:
        return False
    return bool(_AI_REQUEST_RE.search(t) or _VOICE_MODE_RE.match(t.replace(" ", "")))


def is_open_question(text: str) -> bool:
    """手动语音/唤醒后的开放问题：确定性层处理不了时自动升级到问AI。

    仅返回意图候选；调用方必须在确定性命令/上下文问答之后才使用，
    且绝不能对无唤醒的环境噪声自动拉起生成式模型。
    """
    t = _norm(text).lower()
    if not t or is_explicit_ai_request(t):
        return False
    return bool(_OPEN_Q_RE.search(t))


def _fmt_duration(sec) -> str:
    try:
        s = int(sec)
    except (TypeError, ValueError, OverflowError):
        return f"{sec}秒"
    if s < 60:
        return f"{s}秒"
    m, r = divmod(s, 60)
    return f"{m}分钟" if not r else f"{m}分{r}秒"


def _fmt_mins(mins) -> str:
    if isinstance(mins, bool):
        return ""
    try:
        v = float(mins)
    except (TypeError, ValueError, OverflowError):
        return ""
    if not math.isfinite(v) or v <= 0:
        return ""
    if abs(v - round(v)) < 1e-6:
        return f"{int(round(v))}分钟"
    return f"{v:g}分钟"


def _safe_idx(v, total: int) -> int:
    if isinstance(v, bool):
        return 0
    try:
        i = int(v)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(i, total))


def _recipe_fields(recipe) -> tuple[str, list[str], object, list[str]]:
    r = recipe if isinstance(recipe, dict) else {}
    name = str(r.get("name") or "").strip() or "这道菜"
    raw_steps = r.get("steps")
    if isinstance(raw_steps, str):
        raw_steps = [raw_steps] if raw_steps.strip() else []
    elif isinstance(raw_steps, (list, tuple)):
        raw_steps = list(raw_steps)
    else:
        raw_steps = []
    steps = [str(x or "").strip() for x in raw_steps]
    needs = _ingredient_list(r)
    return name, steps, r.get("mins"), needs


def _ingredient_list(recipe: dict) -> list[str]:
    """合并 needs + extra_needs，去重保序；坏数据不崩。"""
    out: list[str] = []
    for key in ("needs", "extra_needs"):
        raw = recipe.get(key) if isinstance(recipe, dict) else None
        if not isinstance(raw, (list, tuple)):
            continue
        for item in raw:
            name = str(item or "").strip()
            if name and name not in out:
                out.append(name)
    return out


def _clauses(steps: list[str]) -> list[str]:
    out: list[str] = []
    for step in steps:
        for c in re.split(r"[，,。；;、\n]+", step):
            c = c.strip()
            if c:
                out.append(c)
    return out


def _find_clause(steps: list[str], predicate) -> str:
    for clause in _clauses(steps):
        if predicate(clause):
            return clause
    return ""


def _step_duration_answer(dish: str, steps: list[str], mins, idx: int,
                          done: bool, timer_view: dict | None) -> str:
    total = len(steps)
    mins_txt = _fmt_mins(mins)
    if done:
        tail = f"整道菜大约{mins_txt}。" if mins_txt else "已经全部做完。"
        return f"{dish}已经做好啦；{tail}想重听最后一步说「重复」。"
    if idx <= 0:
        lead = f"还没开始做呢——「{dish}」"
        if mins_txt:
            lead += f"整道菜大约{mins_txt}。"
        else:
            lead += "菜谱没写整道菜总时长。"
        return lead + "说「下一步」开始，我按步骤报时。"
    step = steps[idx - 1] if 1 <= idx <= total else ""
    tv = timer_view if isinstance(timer_view, dict) else None
    if tv and tv.get("state"):
        try:
            sec = float(tv.get("sec"))
        except (TypeError, ValueError, OverflowError):
            sec = 0.0
        if math.isfinite(sec) and sec > 0:
            dur = _fmt_duration(sec)
            state = str(tv.get("state") or "")
            try:
                remain = float(tv.get("remaining"))
            except (TypeError, ValueError, OverflowError):
                remain = 0.0
            if state == "running" and math.isfinite(remain) and remain > 0:
                left = _fmt_duration(max(1, int(math.ceil(remain))))
                return (f"第{idx}步计划用时是{dur}，现在还剩约{left}。"
                        "到点我会叫你。")
            if state == "paused":
                if math.isfinite(remain) and remain > 0:
                    left = _fmt_duration(max(1, int(math.ceil(remain))))
                    return (f"第{idx}步计划用时是{dur}，计时已暂停，"
                            f"还剩约{left}。说「继续计时」恢复。")
                return (f"第{idx}步计划用时是{dur}，计时已暂停，"
                        "暂停时已经到点了；说「继续计时」我马上提醒。")
            if state == "idle":
                return f"第{idx}步计划用时是{dur}，计时还没开始，到点我会叫你。"
            if state == "due":
                return f"第{idx}步计划用时是{dur}，计时已经到了，先处理这一步。"
            if state == "fired":
                return f"第{idx}步计划用时是{dur}，计时已经响过了。"
    m = _DUR_TEXT_RE.search(step)
    if m:
        return f"第{idx}步大概要{m.group(0)}（菜谱步骤：{step}）。"
    tail = f"整道菜大约{mins_txt}。" if mins_txt else ""
    return (f"第{idx}步菜谱没写单独时长；{tail}"
            "做完这一步说「下一步」即可。").replace("；。", "。")


def answer_recipe_question(text: str, recipe, idx: int = 0, done: bool = False,
                           timer_view: dict | None = None, *,
                           intent: str | None = None) -> dict | None:
    """回答当前菜谱上下文问题；不适用返回 None（不猜、不编造）。"""
    q = _norm(text)
    dish, steps, mins, needs = _recipe_fields(recipe)
    total = len(steps)
    try:
        idx = _safe_idx(idx, total)
    except Exception:  # noqa: BLE001
        idx = 0
    done = bool(done)
    kind = intent or duration_intent(q)

    if kind == "recipe_time":
        mins_txt = _fmt_mins(mins)
        if mins_txt:
            if done:
                msg = f"{dish}已经做好啦，整道菜大约{mins_txt}。"
            elif 1 <= idx <= total:
                msg = f"「{dish}」整道菜大约{mins_txt}；现在做到第{idx}步，共{total}步。"
            else:
                msg = f"「{dish}」整道菜大约{mins_txt}。"
        else:
            msg = (f"菜谱里没写「{dish}」的总时长；"
                   "我按步骤带你做，需要计时时到点会提醒。")
        return {"kind": "recipe_time", "voice": msg, "screen": msg}

    if kind == "step_time":
        msg = _step_duration_answer(dish, steps, mins, idx, done, timer_view)
        return {"kind": "step_time", "voice": msg, "screen": msg}

    if not q:
        return None

    # 整道菜步骤概览（不是「下一步做什么」）
    if (any(k in q for k in ("这道菜怎么做", "整道菜怎么做", "整个菜怎么做",
                             "菜谱怎么做", "全部步骤"))
            or q in ("怎么做", "如何做", "具体怎么做")):
        if not steps:
            msg = f"「{dish}」菜谱里没有步骤记录。"
        else:
            shown = "；".join(
                f"{i + 1}.{s[:40]}" for i, s in enumerate(steps[:5]) if s)
            more = "……" if total > 5 else ""
            msg = f"「{dish}」共{total}步：{shown}{more}。说「下一步」我一步步带你做。"
        return {"kind": "overview", "voice": msg, "screen": msg}

    # 当前这一步怎么做/做什么
    if (re.search(r"(?:这(?:一)?步|当前这?步|本步).*(?:怎么|如何|做什么|该做什么)", q)
            or q in ("这一步", "这步", "现在做什么", "我该做什么", "要我做什么")):
        if done:
            last = steps[-1] if steps else ""
            msg = (f"{dish}已经做好啦。最后一步是第{total}步：{last}。"
                   if last else f"{dish}已经做好啦。")
        elif idx <= 0:
            first = steps[0] if steps else ""
            msg = (f"还没开始呢，第1步是：{first}。说「下一步」开始。"
                   if first else "还没开始呢，说「下一步」开始。")
        else:
            step = steps[idx - 1] if idx <= total else ""
            msg = (f"现在第{idx}步：{step}。" if step
                   else f"现在第{idx}步，菜谱没写具体内容。")
        return {"kind": "step_howto", "voice": msg, "screen": msg}

    # 火候判断：只报价谱里写了的，没写就诚实说没有
    heat_q = ((any(k in q for k in ("火候", "大火", "小火", "中火"))
               and any(k in q for k in ("怎么", "如何", "判断", "多大", "多少",
                                        "什么火", "大小")))
              or any(k in q for k in ("开多大火", "火开多大", "大火还是小火",
                                      "小火还是大火", "用什么火")))
    if heat_q:
        cur = [steps[idx - 1]] if 1 <= idx <= total else []
        clause = _find_clause(cur, lambda c: "火" in c)
        if not clause:
            clause = _find_clause(steps, lambda c: "火" in c)
        if clause:
            msg = f"菜谱里写的是：{clause}。"
        else:
            msg = "菜谱没有单独写火候判断；先按步骤里的描述来，拿不准可以说「问AI」。"
        return {"kind": "heat", "voice": msg, "screen": msg}

    # 用量（克数/几勺/放多少）：有精确数字就报，没有就诚实说菜谱没写
    amount_pat = (
        r"(?:放|加|倒|撒|来|用|需要|要)"
        r"(?:多少|几(?:勺|克|个|滴|片|瓣|根|碗|杯|毫升|ml|g))"
        r"|多少(?:盐|油|水|糖|酱油|醋|料酒|淀粉|面粉|奶|葱|姜|蒜)"
        r"|几勺|几克|用量"
    )
    amount_q = (bool(re.search(amount_pat, q))
                or any(k in q for k in ("放多少", "加多少", "倒多少")))
    if amount_q:
        def _has_amount(c: str) -> bool:
            return bool(re.search(
                r"(?:\d|[一二两三四五六七八九十半])\s*(?:克|g|勺|毫升|ml|"
                r"个|滴|片|瓣|根|碗|杯|分钟|分|秒)|少量|少许|适量", c))
        cur = [steps[idx - 1]] if 1 <= idx <= total else []
        clause = _find_clause(cur, _has_amount) or _find_clause(steps, _has_amount)
        if clause:
            msg = f"菜谱这一步写的是：{clause}。"
        elif needs:
            msg = (f"菜谱只列了用料：{'、'.join(needs[:8])}，没写具体克数；"
                   "按步骤里的少量/适量来，拿不准可以说「问AI」。")
        else:
            msg = "菜谱没写具体用量；按口味少量多次加，拿不准可以说「问AI」。"
        return {"kind": "amount", "voice": msg, "screen": msg}

    # 这道菜要什么食材/配料
    ingredients_q = (
        any(k in q for k in ("什么食材", "哪些食材", "要什么食材", "需要什么食材",
                             "食材有哪些", "配料有哪些", "用什么料", "需要什么料",
                             "什么材料", "要哪些材料"))
        or ("食材" in q and any(k in q for k in ("什么", "哪些", "有什么")))
        or q in ("用料", "食材", "配料", "材料"))
    if ingredients_q:
        if needs:
            msg = f"「{dish}」用到：{'、'.join(needs[:12])}。"
        else:
            msg = f"菜谱里没有记录「{dish}」的具体食材。"
        return {"kind": "ingredients", "voice": msg, "screen": msg}

    # 为什么/原理：菜谱通常只写做法不写原理，诚实说明并指向显式问AI
    if any(k in q for k in ("为什么", "为啥", "原理")):
        if 1 <= idx <= total:
            msg = (f"菜谱只写了做法、没写原理；当前第{idx}步是：{steps[idx - 1]}。"
                   "想知道原因可以说「问AI」。")
        elif steps:
            msg = (f"菜谱只写了做法、没写原理；第1步是：{steps[0]}。"
                   "想知道原因可以说「问AI」。")
        else:
            msg = "菜谱里没有写明原理；可以说「问AI」问问看。"
        return {"kind": "why", "voice": msg, "screen": msg}

    return None