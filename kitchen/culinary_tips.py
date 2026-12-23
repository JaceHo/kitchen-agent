#!/usr/bin/env python3
"""步骤上下文小知识（L1.5）：菜谱没写、但家常做法有共识的厨房常识。

定位在 `recipe_qa.answer_recipe_question`（只读菜谱真值）之后、
未知修复/生成式问AI之前：当前步骤一问一答，不编造菜谱克数/原理，
只回答通用、低风险、可复述的家常常识（如排骨焯水用冷水下锅）。

语音识别在厨房噪声里常把问句截短（「排骨焯水用什」「排骨焯水的水」），
所以匹配必须按“当前步骤 + 关键词”判断，而不是要求完整疑问句。

规则分两层：
1) 与当前步骤强相关的动态规则（焯水用水、炖汤加水、蒸蛋用水）；
2) 可检索的小知识库 `culinary_tips.json`（30 条，按触发器 + 步骤词打分），
   覆盖火候、煎鱼、腌肉、豆角安全、米饭水比等高频厨房常识。
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

_PUNCT_RE = re.compile(r"[\s，。！？!?、,.~～…]+")
_DURATION_RE = re.compile(r"多久|多长时间|多少分钟|几分钟|几秒")
_MEAT_RE = re.compile(r"排骨|肉|骨头|鸡|鸭|猪|牛|羊|肘|蹄|内脏|肠|肚")
_VEG_RE = re.compile(
    r"青菜|菠菜|西兰花|菜花|豆角|芹菜|春笋|笋|菜心|生菜|土豆|藕|木耳|"
    r"荷兰豆|四季豆|秋葵|蘑菇|香菇")
_STEP_BLANCH_RE = re.compile(r"焯水|飞水")
_WATER_ASK_RE = re.compile(
    r"什么水|啥水|哪种水|哪样水|哪个水|冷水|热水|温水|开水|凉水|"
    r"用水|放水|加水|的水|水用|水呢|这个水|水量|"
    r"用什|用啥|放什|加什|用哪|怎么用|咋用|是不是.*水|还是.*水")
_ADD_ASK_RE = re.compile(r"放什么|加什么|放啥|加啥|放姜|加姜|放料酒|加料酒")
_KB_PATH = Path(__file__).with_name("culinary_tips.json")


def _norm(text: str) -> str:
    return _PUNCT_RE.sub("", str(text or ""))


def _step_at(recipe, idx: int, done: bool = False) -> str:
    if not isinstance(recipe, dict):
        return ""
    steps = recipe.get("steps")
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, (list, tuple)):
        return ""
    steps = [str(x or "").strip() for x in steps if str(x or "").strip()]
    if not steps:
        return ""
    try:
        i = int(idx)
    except (TypeError, ValueError, OverflowError):
        i = 0
    if done:
        return steps[-1]
    if i <= 0:
        return steps[0]
    return steps[min(i, len(steps)) - 1]


def _dish_name(recipe) -> str:
    if isinstance(recipe, dict):
        return str(recipe.get("name") or "").strip()
    return ""


def _ask_water(q: str) -> bool:
    return bool(q) and bool(_WATER_ASK_RE.search(q))


def _step_overlap(q: str, step: str, dish: str = "") -> bool:
    """问句是否在说当前步骤/当前菜（容忍 ASR 截短，不要求整句匹配）。"""
    for term in re.findall(r"[\u4e00-\u9fff]{2,}", step):
        if term in q:
            return True
        if len(term) >= 2 and any(ch in q for ch in term if ch in "水火油盐"):
            return True
    return False


@lru_cache(maxsize=1)
def _compiled_kb() -> tuple:
    """加载 JSON 知识库并预编译触发正则；文件缺失/损坏时静默退化为空库。"""
    try:
        raw = json.loads(_KB_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 常识库不可用不能拖垮语音链路
        return ()
    out = []
    for item in raw.get("entries") or []:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("id") or "").strip()
        answer = str(item.get("answer") or "").strip()
        triggers = item.get("triggers") or []
        step_terms = tuple(str(x) for x in (item.get("step_terms") or [])
                           if str(x))
        if not eid or not answer or not isinstance(triggers, list):
            continue
        try:
            pats = tuple(re.compile(str(p)) for p in triggers)
        except re.error:
            continue
        if pats:
            out.append((eid, pats, step_terms, answer))
    return tuple(out)


def kb_size() -> int:
    return len(_compiled_kb())


def _lookup_kb(q: str, step: str, dish: str = "") -> dict | None:
    """按触发词 + 当前步骤词做轻量检索打分，返回最高分知识条目。"""
    if not q:
        return None
    hay_step = str(step or "")
    hay_dish = str(dish or "")
    best = None
    best_score = -999
    for eid, pats, step_terms, answer in _compiled_kb():
        hits = sum(1 for pat in pats if pat.search(q))
        if not hits:
            continue
        score = hits * 2
        if step_terms:
            if any(t in hay_step for t in step_terms):
                score += 3
            elif any(t in q for t in step_terms):
                score += 2
            elif any(t in hay_dish for t in step_terms):
                score += 1
        if score > best_score:
            best_score = score
            best = (eid, answer)
    if not best:
        return None
    eid, answer = best
    return {"kind": "step_tip", "topic": eid, "source": "kb",
            "voice": answer, "screen": answer}


def is_step_duration_question(text: str, recipe, idx: int = 0,
                              done: bool = False) -> bool:
    """「排骨焯水要多久 / 焯水多久 / 这个要几分钟」→ 当前步时长意图。

    只返回布尔；具体措辞仍由 `recipe_qa` 的 step_time 模板回答。
    """
    q = _norm(text)
    if not q or not _DURATION_RE.search(q):
        return False
    if any(k in q for k in ("整道菜", "整个菜", "这道菜", "一顿", "全部", "总共",
                            "一共")):
        return False
    if any(k in q for k in ("这步", "这一步", "当前", "现在", "这个",
                            "这需要", "这得", "这要", "需要做多久",
                            "需要多做多久", "要做多久", "做多久")):
        return True
    step = _step_at(recipe, idx, done)
    return bool(step) and _step_overlap(q, step, _dish_name(recipe))


def answer_step_tip(text: str, recipe, idx: int = 0, done: bool = False) -> dict | None:
    """当前步骤的口语常识问答；不适用返回 None，不猜、不编造。"""
    q = _norm(text)
    if not q:
        return None
    # 时长/计时问题交给 recipe_qa / cooking 的计时链路，不能在这里抢答
    if _DURATION_RE.search(q):
        return None
    step = _step_at(recipe, idx, done)
    if not step:
        return None
    dish = _dish_name(recipe)
    asks_water = _ask_water(q)
    add_ask = bool(_ADD_ASK_RE.search(q))

    # 1) 焯水用水：肉类冷水下锅（逼血沫），蔬菜水开下锅（保色口感）
    if asks_water and not add_ask and (
            _STEP_BLANCH_RE.search(step) or _STEP_BLANCH_RE.search(q)):
        water_cue = asks_water or ("水" in q) or any(
            k in q for k in ("用什", "用啥", "怎用", "咋用"))
        if water_cue:
            has_meat = bool(_MEAT_RE.search(step + q + dish))
            has_veg = bool(_VEG_RE.search(step + q + dish)) and not has_meat
            if has_meat:
                who = "排骨" if "排骨" in (step + dish) else "肉"
                msg = (
                    f"用冷水下锅。菜谱这一步只写「{step}」，没写水温；"
                    f"冷水慢慢加热才能把{who}里的血沫逼出来。水量没过{who}，"
                    "放两片姜和一点料酒，煮开撇去浮沫后再煮1到2分钟，捞出用温水冲净。")
                return {"kind": "step_tip", "topic": "blanch_water_cold",
                        "source": "dynamic", "voice": msg, "screen": msg}
            if has_veg:
                msg = (
                    f"蔬菜一般水大开再下锅。菜谱这一步只写「{step}」，没写水温；"
                    "水开加一点盐和几滴油，焯30秒到1分钟捞出，颜色和口感更好。")
                return {"kind": "step_tip", "topic": "blanch_water_boil",
                        "source": "dynamic", "voice": msg, "screen": msg}
            msg = (
                f"菜谱这一步只写「{step}」，没写水温。家常做法："
                "肉类焯水冷水下锅，蔬菜焯水水开下锅。"
                "你这一步是肉还是菜，我可以再帮你细说。")
            return {"kind": "step_tip", "topic": "blanch_water_generic",
                    "source": "dynamic", "voice": msg, "screen": msg}

    # 2) 炖/煲汤加水：一次加够热水，别中途加冷水
    if re.search(r"炖|煲|焖|煮汤", step) and asks_water and not add_ask and "水" in q:
        msg = (
            f"菜谱这一步只写「{step}」，没写加什么水。炖汤最好一次加够"
            "热水或开水，没过食材；中途要加也加热水，汤味更稳。")
        return {"kind": "step_tip", "topic": "stew_water",
                "source": "dynamic", "voice": msg, "screen": msg}

    # 3) 蒸蛋/鸡蛋羹用水：温水 + 蛋水比
    if re.search(r"蒸蛋|鸡蛋羹|水蒸蛋|蛋羹", dish + step) and asks_water and not add_ask:
        msg = (
            "蒸蛋一般用温水：蛋液和温水大约1比1.5，搅匀过筛，"
            "盖上盘子小火蒸，表面更嫩。")
        return {"kind": "step_tip", "topic": "steamed_egg_water",
                "source": "dynamic", "voice": msg, "screen": msg}

    # 4) 可检索常识库（步骤/菜名上下文打分）
    return _lookup_kb(q, step, dish)