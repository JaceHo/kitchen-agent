#!/usr/bin/env python3
"""语音顶层编排：一句话切进「今晚吃什么」并接着对话。

补齐现状缺口（2026-12-20）：板层 MiniCPM-o 全双工把语音转成文本后，此前
只有两处消费者 —— `board.py` 的三个安全唤醒词、`cooking.parse_command` 的
会话内指令（下一步/重复/换第几步）。「今天吃什么」这类**进入技能二**的话
没人接，落到 unknown，用户以为喊了没反应。

本模块是纯文本的顶层编排层（无硬件依赖，dev/板共用）：
- `classify_intent()`：把 ASR 文本分成 cook_start / cook_cmd / exit / safety / unknown；
- `VoiceFlow`：cook_start → 盘点推荐 → 选菜 → `CookSession` 分步对话，串成一个会话。

防退化边界：
- 安全唤醒（我出门了/我回来了/我在这里）本模块**只识别、不接管**，原样交回
  主流程走 `state.update_state`；绝不在这里改安全状态机；
- unknown / empty 如实回话，不猜；
- 语音是设备端主交互（§0.1），本模块不接手机补位面；
- 盘点食材由调用方注入 `available`（dev 可 stub，板上接相机识别），
  本模块不做视觉、不碰安全处置。
"""
from __future__ import annotations

import re

from . import board, cooking

# 进入技能二的口语（ normalize 后精确匹配 + 原文子串兜底）
_COOK_START = {
    "吃什么", "吃啥",     "做什么吃", "做啥吃", "做啥", "做什么", "做点吃的", "来点吃的",
    "有啥吃的", "有什么吃的", "想吃什么", "想做菜", "我要做菜",
    "做菜", "做饭", "推荐菜", "推荐个菜", "今晚做啥", "今天做啥",
    "看看吃什么", "吃点什么", "弄点吃的",
}
_COOK_HINT = ("吃什么", "吃啥", "做菜", "做饭", "推荐菜", "推荐个菜",
              "做点吃的", "来点吃的", "弄点吃的", "想吃什么", "做啥", "做什么")
_EXACT_EXIT = {"退出", "不做了", "取消", "算了", "结束", "不吃了"}

_TAIL = re.compile(r"(?:吧|啊|呀|呢|吗|嘛|哦|谢谢|谢了|就好|先|一下)+$")
_LEAD = re.compile(
    r"^(?:那个|嗯|我想|我要|帮我|麻烦|咱们|我们|就|先|今晚|今天|现在|来|去|请问)")
_NEG = re.compile(r"^(?:先?别|不要|不用|不想|不|停止|取消)")
_ORDINAL = re.compile(r"^(?:第)?([0-9零一两二三四五六七八九十]+)(?:个|道|个菜)?$")
_CHANGE = ("换一道", "换一个", "换别的", "另一个", "别的", "下一道", "下一个")
# 选菜阶段的否定句：「不要酸辣土豆丝」「别做第一个」「我不吃…」必须先于
# 菜名子串匹配判断，否则名字在否定句里反而命中、直接把被拒的菜端上来。
_CHOOSE_NEG = re.compile(
    r"^(?:我|我们|咱们)?(?:先?别|不要|不用|不想|不|停止|取消)(?:再|去)?(?:做|吃|选|要)?")


def _normalize(text: str) -> str:
    """去标点 → 剥句尾语气词 → 循环剥句首垫词。与 cooking.parse_command 同口径。"""
    t = re.sub(r"[\s，。！？!?、]", "", str(text or ""))
    t = _TAIL.sub("", t)
    while True:
        new = _LEAD.sub("", t)
        if new == t:
            break
        t = new
    return t


def _is_negated_start(t: str) -> bool:
    """「先别做菜 / 今天不吃什么」不能被当成 cook_start。"""
    m = _NEG.match(t)
    return bool(m) and any(k in t[m.end():] for k in ("吃", "做", "菜", "饭", "推荐"))


def _clean_names(raw) -> list[str]:
    """单条字符串按一条处理；列表/元组/集合保留非空字符串并去重。"""
    if isinstance(raw, str):
        raw = [raw]
    elif isinstance(raw, (list, tuple, set)):
        raw = list(raw)
    else:
        return []
    out: list[str] = []
    for x in raw:
        if isinstance(x, str):
            s = x.strip()
            if s and s not in out:
                out.append(s)
    return out


def _safe_nonneg_int(raw) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, n)


def _safe_top_k(raw) -> int:
    if isinstance(raw, bool):
        return 2
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 2
    return max(1, n)


def classify_intent(text: str) -> str:
    """把一句 ASR 文本分成 cook_start / cook_cmd / exit / safety / unknown / empty。"""
    raw = re.sub(r"[\s，。！？!?]", "", str(text or ""))
    if not raw:
        return "empty"
    # 安全唤醒优先，用原文判断（"我"会被 _LEAD 剥掉，交给 normalize 会漏）
    if any(w in raw for w in board.DEFAULT_WAKE_WORDS):
        return "safety"
    t = _normalize(text)
    if not t:
        return "empty"
    if t in _EXACT_EXIT or any(k in t for k in ("退出", "不做了", "取消做菜")):
        return "exit"
    if _is_negated_start(t):
        return "unknown"
    probe = raw + "|" + t
    if t in _COOK_START or any(k in probe for k in _COOK_HINT):
        return "cook_start"
    # 换推荐口语要先于 parse_command 拦截，否则「换一道」会被读成 switch 第1步
    if any(k in t for k in _CHANGE):
        return "choose"
    act, _ = cooking.parse_command(text)
    if act in ("next", "repeat", "switch", "status", "negated"):
        return "cook_cmd"
    return "unknown"


class VoiceFlow:
    """idle → choosing → cooking 的语音会话编排。

    `handle(text)` 每次吃一句 ASR 文本，返回统一 dict：
    `{intent, phase, voice, ...}`；`voice` 就是该轮该说的话（sink 已发一遍）。
    """

    PHASES = ("idle", "choosing", "cooking")

    def __init__(self, *, sinks=None, recipes=None, available=None, top_k: int = 2,
                 inventory_fn=None):
        self.sinks = sinks if sinks is not None else cooking.console_sinks()
        self.recipes = recipes
        self.available = _clean_names(available)
        self.top_k = _safe_top_k(top_k)
        # 选项 2：现场盘点注入点。调用时抓一帧→inventory_from_photos，返回
        # {"ingredients":[...]} 或纯列表；失败/空回退静态 available。
        # 不注入则退化为选项 1（用注入的食材），既有行为零改动。
        self.inventory_fn = inventory_fn
        self.phase = "idle"
        self.dishes: list[dict] = []
        self.cook = None
        self._offer_idx = 0
        self._last_inventory: dict = {"live": False, "sources": 0, "failed": 0}

    def _collect(self) -> tuple[list[str], dict]:
        """现场盘点优先，失败回退静态食材；如实返回来路，不伪造。"""
        base = {"live": False, "sources": 0, "failed": 0}
        if self.inventory_fn is None:
            return list(self.available), base
        try:
            res = self.inventory_fn()
        except Exception as e:  # noqa: BLE001 — 抓帧/识别失败不能卡死对话
            return list(self.available), {**base, "failed": 1,
                                          "error": type(e).__name__}
        raw_items = res.get("ingredients", []) if isinstance(res, dict) else res
        got = _clean_names(raw_items)
        meta = {**base, "live": True}
        if isinstance(res, dict):
            meta.update(sources=_safe_nonneg_int(res.get("sources", 0)),
                        failed=_safe_nonneg_int(res.get("failed", 0)))
        if not got:
            # 现场没认出 → 回退静态食材，但如实标注 live=True/空
            meta["empty_fallback"] = True
            return list(self.available), meta
        return got, meta

    def _emit(self, voice: str, screen: str = "") -> None:
        for key, msg in (("voice", voice), ("screen", screen or voice)):
            try:
                self.sinks[key](msg)
            except Exception:  # noqa: BLE001 — 外设挂了不中断编排
                pass

    def _result(self, intent: str, voice: str, **extra) -> dict:
        return {"intent": intent, "phase": self.phase, "voice": voice, **extra}

    def _start(self) -> dict:
        ingredients, inv = self._collect()
        self._last_inventory = inv
        res = cooking.recommend_or_tell(ingredients, top_k=self.top_k,
                                        recipes=self.recipes)
        dishes = list(res.get("dishes") or [])
        self.cook = None
        if not dishes:
            self.phase = "idle"
            self.dishes = []
            msg = res.get("message") or "还没认出食材，先拍一下台面。"
            self._emit(msg)
            return self._result("cook_start", msg, dishes=[], inventory=inv)
        self.dishes = dishes
        self._offer_idx = 0
        self.phase = "choosing"
        names = "、".join(cooking.dish_name(d) for d in dishes[:self.top_k])
        seen = ("刚拍的台面" if inv["live"] and not inv.get("empty_fallback")
                else "现有食材")
        msg = (f"看到 {len(ingredients)} 样食材（{seen}），可以做{names}。"
               "做哪道？说「第一个」或直接报菜名。")
        self._emit(msg)
        return self._result("cook_start", msg, dishes=dishes, inventory=inv)

    def _ordinal(self, t: str) -> int | None:
        m = _ORDINAL.match(t)
        if not m:
            return None
        digit = m.group(1)
        n = cooking._cn_to_int(digit) if digit.isdigit() else cooking._cn_to_int(digit)
        return (n - 1) if isinstance(n, int) and n > 0 else None

    def _choose(self, text: str, now: float | None = None) -> dict:
        t = _normalize(text)
        neg = _CHOOSE_NEG.match(t)
        if neg:
            rest = t[neg.end():]
            rejected = None
            ridx = self._ordinal(rest)
            if ridx is not None and 0 <= ridx < len(self.dishes):
                rejected = cooking.dish_name(self.dishes[ridx])
            elif rest:
                for d in self.dishes:
                    name = cooking.dish_name(d)
                    if name and (name in rest or rest in name):
                        rejected = name
                        break
            if rejected:
                msg = f"好，不做{rejected}——说别的菜名或「换一道」。"
            else:
                msg = "好，先不选——说别的菜名或「换一道」。"
            self._emit(msg)
            return self._result("choose", msg)
        idx = self._ordinal(t)
        if idx is None and t:
            for i, d in enumerate(self.dishes):
                name = cooking.dish_name(d)
                if name and (name in t or t in name):
                    idx = i
                    break
        if idx is not None and 0 <= idx < len(self.dishes):
            dish = self.dishes[idx]
            self.cook = cooking.CookSession(dish, self.sinks)
            # now 必须穿透到 CookSession.start：dev/测试注入的时钟仿真锚点
            # 若在这里丢掉，后续 timer 的 armed_at 会对不上，过点提醒永不触发。
            out = self.cook.start(now=now)
            self.phase = "cooking"
            return {"intent": "choose", "phase": self.phase,
                    "dish": cooking.dish_name(dish), **out}
        if any(k in t for k in _CHANGE):
            self._offer_idx = (self._offer_idx + 1) % len(self.dishes)
            dish = self.dishes[self._offer_idx]
            msg = f"那看看{cooking.dish_name(dish)}，做这道吗？"
            self._emit(msg)
            return self._result("choose", msg, dish=cooking.dish_name(dish))
        msg = "没听清做哪道——说「第一个」或直接报菜名。"
        self._emit(msg)
        return self._result("choose", msg)

    def handle(self, text: str, now: float | None = None) -> dict:
        """吃一句 ASR 文本，返回本轮结果；sinks 已播报 voice。"""
        intent = classify_intent(text)
        if intent == "safety":
            # 交回主流程；不在这里改安全状态机、不动当前会话。
            return {"intent": "safety", "phase": self.phase, "handled": False,
                    "voice": "", "raw": str(text)}
        if intent == "exit":
            self.phase = "idle"
            self.dishes = []
            self.cook = None
            self._offer_idx = 0
            msg = "好，先不做了。想做的时候叫我。"
            self._emit(msg)
            return self._result("exit", msg)
        if intent == "empty":
            if self.phase == "choosing":
                msg = "没听清做哪道——说「第一个」或直接报菜名。"
            else:
                msg = "没听清——说「今天吃什么」开始，或「下一步」接着做。"
            self._emit(msg)
            return self._result("empty", msg)
        if intent == "cook_start":
            return self._start()
        if intent == "choose":
            if self.phase == "choosing":
                return self._choose(text, now=now)
            msg = "还没推荐菜呢——说「今天吃什么」看看。"
            self._emit(msg)
            return self._result("choose", msg)
        if intent == "cook_cmd":
            if self.phase == "cooking" and self.cook is not None:
                out = self.cook.handle(text, now=now)
                if out.get("done"):
                    self.phase = "idle"
                    self.cook = None
                return {"intent": "cook_cmd", "phase": self.phase, **out}
            msg = "还没开始做菜——说「今天吃什么」先挑一道。"
            self._emit(msg)
            return self._result("cook_cmd", msg)
        if self.phase == "choosing":
            return self._choose(text, now=now)
        msg = "没听懂——说「今天吃什么」开始，或「下一步」接着做。"
        self._emit(msg)
        return self._result("unknown", msg)


def make_live_inventory(capture_fn, *, api: str | None = None,
                        model: str | None = None, prepare: bool = True):
    """把板上抓帧函数打包成 `VoiceFlow(inventory_fn=...)` 可用的现场盘点器。

    `capture_fn` 语义与 `board_ui.run_ui_loop` 的 capture_fn 一致：调用一次
    返回一帧图片路径（板层负责相机预热/抓图/close + busy 锁）。本 helper：
      抓一帧 → camera.prepare_frame（可选，旋正压缩+内容哈希缓存）
             → cooking.inventory_from_photos([frame])
             → {"ingredients": [...], "sources": 1, "failed": n}
    抓帧抛异常时向上抛，由 VoiceFlow._collect 回退静态食材并如实播报。

    用法（板上）：
        flow = VoiceFlow(..., inventory_fn=make_live_inventory(capture))
    dev 联调可直接注入返回路径的 lambda，无需真机。
    """
    def _live() -> dict:
        frame = capture_fn()
        if not frame:
            return {"ingredients": [], "sources": 0, "failed": 1}
        path = str(frame)
        if prepare:
            from . import camera
            path = camera.prepare_frame(path)
        return cooking.inventory_from_photos([path], api=api, model=model)

    return _live
