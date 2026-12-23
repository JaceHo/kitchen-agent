#!/usr/bin/env python3
"""做菜对话上下文路由：确定性层没命中时，判断该不该升级 Omni。

输入：ASR 文本 + 当前菜谱/步骤 + 对话窗口状态 + 可选 ASR 置信度。
输出：可解释的 escalate / score / signals，不直接调用模型。

设计原则（边端 hybrid cascade）：
- 不靠枚举完整疑问词「用什么」；ASR 常把问句截短成「用什」「的水」。
- 以当前步骤词重叠 + 截断尾 + 疑问语气 + ASR 置信度（无置信度时用文本质量代理）
  综合打分；环境噪声（英文/韩文/单字/无步骤重叠）必须低分，绝不自动拉起 Omni。
- 只在「烹饪对话窗口 / 手动语音」里允许自动升级；巡检页不启用。
"""
from __future__ import annotations

import re

_CN_RE = re.compile(r"[\u4e00-\u9fff]")
_PUNCT_RE = re.compile(r"[\s，。！？!?、,.~～…:：;；\"'“”‘’()（）]+")
_QUESTION_RE = re.compile(
    r"什么|啥|为什么|为啥|怎么|怎样|咋|如何|多少|多久|几分钟|多少分钟|"
    r"哪种|哪样|哪个|哪些|哪儿|哪里|能不能|可不可以|是不是|有没有|"
    r"用什|用啥|放什|加什|要什|需要什|怎$|咋$|什$|啥$|吗$|嘛$|呢$|"
    r"(?:的|用|放|加)水(?:呢)?$|的水$")
_TRUNC_TAIL_RE = re.compile(
    r"(?:用|放|加|要|需要|应该|可以|怎么|咋)(?:什|啥|哪|多|几|么)?$|"
    r"(?:用什|用啥|放什|加什|要什|什|啥|怎|咋|的水)$")
_NOISE_WORDS_RE = re.compile(r"^(?:[A-Za-z0-9\s\W_]+)$")
# 步骤里值得参与重叠的实词/动作字（避免虚词带来假重叠）
_STEP_STOP = set("的了呢吧吗啊呀哦嗯呃那个这那我要你用把在被和就都也很还又再给时先"
                 "一下步分钟火候开始然后最后")


def _norm(text: str) -> str:
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _step_terms(step: str, dish: str = "") -> set[str]:
    out: set[str] = set()
    for src in (str(step or ""), str(dish or "")):
        for run in re.findall(r"[\u4e00-\u9fff]+", src):
            if len(run) >= 2:
                out.add(run)
                for i in range(len(run) - 1):
                    bg = run[i:i + 2]
                    if not all(ch in _STEP_STOP for ch in bg):
                        out.add(bg)
            for ch in run:
                if ch in "水火油盐糖醋姜蒜葱酒锅蒸煮炒炖煎炸烤焖焯烫热冷开温":
                    out.add(ch)
    return {t for t in out if t and t not in _STEP_STOP}


def _provided_conf(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if v != v:  # NaN
        return None
    if v > 1.0:
        v = v / 100.0 if v <= 100.0 else 1.0
    if v < 0.0:
        v = 0.0
    return round(v, 3)


def _conf_proxy(q: str, raw: str) -> float:
    """SenseVoice 服务端目前只回文本；没有置信度时用文本质量做保守代理。"""
    if not q:
        return 0.0
    if _NOISE_WORDS_RE.match(raw or ""):
        return 0.2
    cn = len(_CN_RE.findall(q))
    if cn == 0:
        return 0.2
    conf = 0.55
    if cn >= 4:
        conf += 0.10
    elif cn <= 2:
        conf = 0.3
    if re.search(r"(?:\b呃|嗯|啊|哦|那个|这个|就是|然后)", q):
        conf -= 0.05
    if re.search(r"(.)\1", q):
        conf -= 0.05
    return round(max(0.1, min(0.9, conf)), 2)


def decide(text: str, *, step: str = "", dish: str = "",
           confidence=None, in_dialog_window: bool = True,
           manual: bool = False, cooking_mode: bool = False,
           threshold: float = 0.55) -> dict:
    """返回升级建议（不负责确定性回答，调用方须先跑 L1/L2/L1.5）。

    cooking_mode=True 时，即使 30s 语音接力窗已过期，只要当前烹饪步骤/菜名
    与问句有明确锚定（step_overlap/dish_mention）且带问句语气，也允许升级——
    用户做菜时手上沾油/离开厨房，不会每次都先按语音或等 30s 窗口。
    无锚定的环境闲聊仍受 directed 门控，保持沉默。
    """
    raw = str(text or "").strip()
    q = _norm(raw)
    if not raw or not q:
        return {"escalate": False, "anchored_escalate": False,
                "score": 0.0, "threshold": float(threshold),
                "reasons": ["empty"], "signals": {}, "question_like": False,
                "noise_like": True}
    directed = bool(manual or in_dialog_window)
    terms = _step_terms(step, dish)
    step_overlap_terms = sorted(t for t in terms if t in q)
    step_overlap = bool(step_overlap_terms)
    dish_terms = _step_terms("", dish)
    dish_mention = bool(dish and any(t in q for t in dish_terms if len(t) >= 2))

    has_qmark = ("?" in raw or "？" in raw)
    question_tone = bool(has_qmark or _QUESTION_RE.search(q))
    truncated_tail = bool(_TRUNC_TAIL_RE.search(q))
    cn_count = len(_CN_RE.findall(q))
    noise_like = (cn_count == 0 or cn_count <= 1 or
                  bool(_NOISE_WORDS_RE.match(raw or "")) or
                  all(ch in _STEP_STOP for ch in q))
    question_like = bool(question_tone or truncated_tail)

    provided = _provided_conf(confidence)
    proxy = _conf_proxy(q, raw)
    conf_used = provided if provided is not None else proxy
    conf_source = "provided" if provided is not None else "proxy"

    score = 0.0
    reasons: list[str] = []
    if not directed:
        reasons.append("not_directed")
    if step_overlap:
        score += 0.25
        reasons.append("step_overlap:" + ",".join(step_overlap_terms[:3]))
    if dish_mention and not step_overlap:
        score += 0.12
        reasons.append("dish_mention")
    if question_tone:
        score += 0.35
        reasons.append("question_tone")
    if truncated_tail:
        score += 0.20
        reasons.append("truncated_tail")
    if conf_used >= 0.60:
        score += 0.15
        reasons.append("asr_conf_high")
    elif conf_used <= 0.30:
        score -= 0.25
        reasons.append("asr_conf_low")
    if cn_count >= 4:
        score += 0.05
    if noise_like:
        score -= 0.45
        reasons.append("noise_like")
    score = round(max(0.0, min(1.0, score)), 3)
    anchored = bool(cooking_mode and not directed and not noise_like
                    and question_like and (step_overlap or dish_mention)
                    and score >= float(threshold))
    if anchored:
        reasons.append("anchored_cooking_question")
    escalate = bool(not noise_like and score >= float(threshold)
                    and (directed or anchored))
    if escalate:
        reasons.append("escalate_to_omni")
    return {
        "escalate": escalate,
        "anchored_escalate": anchored,
        "score": score,
        "threshold": float(threshold),
        "reasons": reasons,
        "question_like": question_like,
        "noise_like": noise_like,
        "step_overlap": step_overlap,
        "truncated_tail": truncated_tail,
        "asr_confidence": conf_used,
        "asr_conf_source": conf_source,
        "signals": {
            "step_overlap_terms": step_overlap_terms[:5],
            "question_tone": question_tone,
            "truncated_tail": truncated_tail,
            "dish_mention": dish_mention,
            "directed": directed,
            "cooking_mode": bool(cooking_mode),
            "anchored": anchored,
            "cn_chars": cn_count,
        },
    }