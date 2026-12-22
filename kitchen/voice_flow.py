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

from . import board, continuity, cooking, interaction, social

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


# ---------------------------------------------------------------- 「想吃/做点吃的」倾向识别
# 单一真源：模式切页（classify_mode_command）与对话编排（classify_intent）共用，
# 避免同一个「想吃点东西」在 UI 只切页、在 VoiceFlow 却落 unknown。
# 只收「找饭吃 / 决定吃什么 / 想做点吃的」这类明确倾向；否定、吃过了、吃药、
# 非饮食闲聊一律不命中，避免把安全/无关口语误送进菜谱。
_SELF_LEAD = re.compile(r"^(?:那个|嗯|唉|诶|哎|请问|我|我们|咱们)+")
_FOOD_PUNCT = re.compile(r"[\s，。！？!?、,.~～…：:；;]+")
_FOOD_TAIL = re.compile(r"(?:呢|呀|啊|吧|哦|嘛|啦|哈|吗|来着|好)+$")
_FOOD_LEAD = re.compile(
    r"^(?:那个|嗯|唉|诶|哎|请问|给我|帮我|帮忙|看看|咱们|我们|我|现在|今天|今晚|"
    r"明天|明早|明晚|早上|早晨|上午|中午|下午|晚上|夜里|半夜|早饭|早餐|"
    r"午饭|午餐|晚饭|晚餐|夜宵|宵夜|饭点到了|饭点|到饭点了|该吃饭了|快吃饭了|"
    r"到底|有点|肚子有点|肚子好|肚子|快|真|太|好|都|那|随便)+")
_FOOD_NEG_RE = re.compile(
    r"^(?:先?别|不要|不用|不想|不|停止|取消|别)(?:再|去|接着|要)?"
    r"(?:吃|做|弄|来|整|搞|煮|烧|炒|推荐)?")
_FOOD_TENDENCY_RES = (
    # 吃什么 / 吃啥 / 吃点啥 / 吃点什么东西 / 吃点什么好 / 吃什么菜
    re.compile(
        r"^(?:想|要|打算|准备|该|得|能|可以|去)?"
        r"(?:吃|吃点|吃些|吃口|来点|来些)"
        r"(?:什么|啥)(?:东西|好吃的|好|来着|菜|饭)?$"),
    # 吃点东西 / 想吃点东西 / 吃些东西 / 想吃点热的 / 吃点什么
    re.compile(
        r"^(?:想|要|打算|准备|该|得|能|可以|去)?"
        r"(?:吃|吃点|吃些)"
        r"(?:点东西|点吃的|东西|吃的|点什么|点啥|"
        r"点热乎的|点热的|点清淡的|点简单的)$"),
    # 做点什么吃 / 做点啥吃 / 做什么菜 / 做点吃的 / 来点吃的 / 煮点东西
    re.compile(
        r"^(?:想|要|打算|准备|该|得|能|可以)?"
        r"(?:做|弄|来|整|搞|煮|烧|炒)"
        r"(?:点|些|一点|点儿)?(?:什么|啥)(?:吃|菜|饭|东西|吃的)?$"),
    re.compile(
        r"^(?:想|要|打算|准备|该|得|能|可以)?"
        r"(?:做|弄|来|整|搞|煮|烧|炒)"
        r"(?:点|些|一点|点儿)?(?:吃的|东西吃|菜|饭|顿饭|吃)$"),
    # 做菜 / 做饭 / 下厨 / 做点什么菜
    re.compile(
        r"^(?:想|要|打算|准备|该|得)?(?:做菜|做饭|下厨|开火|做顿饭)"
        r"(?:吗|嘛|呢)?$"),
    # 推荐个菜 / 推荐一道菜 / 有什么吃的 / 看看有啥吃的 / 能做什么菜
    re.compile(
        r"^(?:推荐|看看|帮忙看看|帮我看看|给我推荐|推荐一下)"
        r"(?:一下|个|点|些|一道|几道|几个)?(?:菜|吃的|吃什么|吃啥)$"),
    re.compile(
        r"^(?:有|还有|看看)(?:什么|啥|哪些)(?:菜|吃的|好吃的|能吃的)$"),
    re.compile(
        r"^(?:能|可以|会)(?:做|吃)(?:什么|啥)(?:菜|吃的|好吃的)?$"),
    re.compile(r"^(?:做|吃)(?:什么|啥)(?:菜|饭|好吃的)?$"),
)
_FOOD_HUNGRY_RE = re.compile(r"^(?:饿(?:了|啦|呀|啊)?|饿死了)$")


def _food_negated(text: str) -> bool:
    t = _FOOD_PUNCT.sub("", str(text or ""))
    if not t:
        return True
    t2 = _normalize(text)
    for cand in (t, t2):
        core = _SELF_LEAD.sub("", cand)
        if _FOOD_NEG_RE.match(core):
            return True
    return any(k in t for k in (
        "没胃口", "吃不下", "不饿", "吃过了", "吃完了", "吃饱了",
        "刚吃过", "已经吃过", "减肥", "药"))


def is_food_tendency(text: str) -> bool:
    """识别「找饭吃 / 决定吃什么 / 想做点吃的」倾向，与「菜谱模式」同一菜谱入口。

    例：今晚吃什么 / 早餐吃什么 / 吃点什么呢 / 想吃点东西 / 做点什么吃呢 /
    来点吃的 / 推荐个菜 / 有点饿了 → True；「今天不吃什么」「吃过了」「吃点药」
    「今天天气不错」「结束菜谱模式」→ False。
    """
    raw = str(text or "")
    if _FOOD_PUNCT.sub("", raw) == "":
        return False
    if _food_negated(raw):
        return False
    t = _FOOD_PUNCT.sub("", raw)
    while True:
        new = _FOOD_TAIL.sub("", t)
        if new == t:
            break
        t = new
    while True:
        new = _FOOD_LEAD.sub("", t)
        if new == t:
            break
        t = new
    if not t:
        return False
    if _FOOD_HUNGRY_RE.match(t):
        return True
    return any(p.match(t) for p in _FOOD_TENDENCY_RES)


def _mode_negated(t: str) -> bool:
    core = _SELF_LEAD.sub("", str(t or ""))
    return bool(_MODE_NEG_RE.match(core))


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
    core = _SELF_LEAD.sub("", t)
    if _is_negated_start(t) or _is_negated_start(core):
        return "unknown"
    probe = raw + "|" + t
    if (t in _COOK_START or any(k in probe for k in _COOK_HINT)
            or is_food_tendency(text)):
        return "cook_start"
    # 换推荐口语要先于 parse_command 拦截，否则「换一道」会被读成 switch 第1步
    if any(k in t for k in _CHANGE):
        return "choose"
    act, _ = cooking.parse_command(text)
    if act in ("next", "repeat", "switch", "status", "negated",
               "undo", "prev_info", "recap"):
        return "cook_cmd"
    return "unknown"


# ---------------------------------------------------------------- v2a 模式语音切换
# 板端 UI 只有两页（巡检 / 菜谱）。模式口令独立于 classify_intent：后者管「今晚吃什么」
# 会话编排，这里只回答「要不要切页」；两者共用一套 ASR 口径，互不吞话。
_MODE_PATROL_WORDS = ("巡检", "寻检", "训检", "巡护", "巡视", "看护",
                      "巡一下", "检查厨房", "厨房看护")
_MODE_RECIPE_WORDS = ("菜谱", "菜普", "菜铺", "菜埔", "菜单", "做菜", "做饭",
                      "吃什么", "吃啥", "吃点什么", "想吃什么", "做啥吃", "推荐菜",
                      "做什么菜", "今晚吃", "今天吃")
_MODE_EXIT_WORDS = ("结束", "退出", "关闭", "停止", "取消", "关掉", "停掉", "离开")
_MODE_SWITCH_RE = re.compile(
    r"(?:切到|切换到|换到|换成|回到|转到|改成|转为|进入|打开|开始)"
    r"(巡检|寻检|训检|看护|菜谱|菜普|菜铺|做饭|做菜)")
_MODE_NEG_RE = re.compile(r"^(?:先?别|不要|不用|不想|不)(?:再|接着)?(?:切换?|进入?|打开?|开始|去|做|吃)?")


def classify_mode_command(text: str) -> str | None:
    """把一句 ASR 文本判成页面切换口令：``patrol`` / ``recipe`` / ``None``。

    覆盖用户点名的六种说法及口语变体：巡检、菜谱、开始巡检、菜谱模式、今天吃什么、
    结束菜谱模式；显式「结束/退出/切到」优先于普通关键词（否则「结束菜谱模式」
    会被「菜谱」子串误判成进入菜谱）。也容忍板载 ASR 把「菜谱模式」转成
    「爱股模式 / 爱虎模式」这类只剩「模式」后缀的噪声（有「模式」且无巡检词
    → 菜谱），但**不**对无关闲聊猜模式，判不出返回 None。
    """
    raw = str(text or "")
    if not re.sub(r"[\s，。！？!?、,.]", "", raw):
        return None
    t = _normalize(raw) or re.sub(r"[\s，。！？!?、,.]", "", raw)
    if not t:
        return None
    if t in ("不做了", "不做菜", "不做饭", "不做菜了", "不做饭了", "不吃了"):
        return "patrol"
    food_tendency = is_food_tendency(raw) or is_food_tendency(t)
    has_patrol = any(w in t for w in _MODE_PATROL_WORDS)
    has_recipe = any(w in t for w in _MODE_RECIPE_WORDS) or food_tendency
    has_pattern = "模式" in t
    has_exit = any(w in t for w in _MODE_EXIT_WORDS)
    if _mode_negated(t) and (has_patrol or has_recipe or has_pattern):
        return None

    # 显式「切到/返回 X」给出目的地，优先于其它子串。
    m = _MODE_SWITCH_RE.search(t)
    if m:
        return "patrol" if any(k in m.group(1) for k in ("巡", "寻", "训", "看护")) else "recipe"

    if has_exit:
        if has_patrol and not has_recipe:
            return "recipe"          # 结束巡检 → 回菜谱
        if has_recipe or has_pattern or any(k in t for k in ("菜", "饭", "吃")):
            return "patrol"          # 结束菜谱模式 / 退出做菜 / 结束模式 → 回巡检
        return None

    if has_patrol and not has_recipe:
        return "patrol"
    if has_recipe and not has_patrol:
        return "recipe"
    if has_patrol and has_recipe:
        # 两者都出现且无「切到」：按最后提到的模式为准。
        lp = max(t.rfind(w) for w in _MODE_PATROL_WORDS if w in t)
        r_positions = [t.rfind(w) for w in _MODE_RECIPE_WORDS if w in t]
        if food_tendency:
            r_positions.append(len(t) - 1)
        lr = max(r_positions) if r_positions else -1
        return "patrol" if lp > lr else "recipe"
    if has_pattern:
        return "recipe"              # 容忍「菜谱模式」被 ASR 听成「爱股模式」
    return None


# ---------------------------------------------------------------- 推荐/确认页语音决策
# 供 UI 主循环复用：推荐列表已经展示但还没开做时，语音要能像点击一样选菜、
# 换菜、拒绝、开做；食材池确认页语音也能当显式确认，延续「语音选菜→自动开做」。
_START_CHOICE = {
    "开始", "开始吧", "开始做", "开始做饭", "开始做菜", "开始教学", "开做",
    "做吧", "做这个", "做这道", "做这道菜", "就做这个", "就做这道", "就它了",
    "就这个", "这个", "这个吧", "这道", "这道吧", "选这个",
    "它", "它了", "它吧", "这个了", "这道菜", "就这道菜",
}
_CONFIRM_CHOICE = {
    "确认", "确认一下", "确认看推荐", "确认食材", "确认食材池", "看推荐",
    "开始推荐", "推荐", "推荐吧", "看看", "看看吧", "看看能做什么",
    "看看能做什么菜", "能做什么", "能做什么菜", "看看吃什么", "看看有啥吃的",
}
_CHANGE_DISH_PHRASES = (
    "换一道", "换一个", "换一道菜", "换个菜", "换菜", "换别的", "换到别的",
    "下一道", "下一个", "另一个", "另一道", "换个别的", "再来一道",
)


def is_change_dish_command(text: str) -> bool:
    """做菜中「换一道」类口语（与「换第3步」区分：带步数的是切步，不是换菜）。

    注意：「换一道/换一个/换一道菜」里的「一」会被 `parse_command` 的宽松数字
    正则读成 `switch(1)`；换菜短语本身必须先于这个解析结果生效，否则用户做菜中
    喊「换一道」会被当成回头重做第 1 步（真声学回环探针 C6 抓到的回归）。
    """
    t = _normalize(text)
    if not t or not any(k in t for k in _CHANGE_DISH_PHRASES):
        return False
    act, _ = cooking.parse_command(text)
    if act in ("next", "repeat", "status", "negated"):
        return False
    # 去掉换菜短语后若仍剩「第N步 / N步」，才算显式切步纠错；否则就是换菜
    residual = t
    for k in sorted(_CHANGE_DISH_PHRASES, key=len, reverse=True):
        residual = residual.replace(k, "")
    if "步" in residual or re.search(r"第[0-9零一两二三四五六七八九十]+", residual):
        return False
    return True


def classify_recipe_choice(text: str, names) -> tuple[str, int | None] | None:
    """推荐/确认态的语音意图：choose/start/change/reject/confirm/recommend。

    - choose + idx：报了第几个或菜名；
    - start：说「开始/就它了/做这道」→ 开做当前选中菜；
    - change：说「换一道/下一道/另一个」→ 只换推荐，不直接开做；
    - reject + idx/None：说「不要第一个/别做 X」→ 绝不误开做；
    - confirm：确认页说「确认看推荐/看看能做什么」→ 显式确认；
    - recommend：说「今天吃什么/想吃什么」→ 可触发智能确认/复述推荐。
    不认识的闲聊返回 None，由调用方按 manual/ambient 决定是否静默。
    """
    raw = str(text or "")
    t = _normalize(raw)
    if not t:
        return None
    clean_names = []
    for n in (names or []):
        s = str(n or "").strip()
        if s:
            clean_names.append(s)
    if t in _CONFIRM_CHOICE:
        return ("confirm", None)
    neg = _CHOOSE_NEG.match(t)
    if neg:
        rest = t[neg.end():].strip() or ""
        idx = None
        m = _ORDINAL.match(rest)
        if m:
            n = cooking._cn_to_int(m.group(1))
            if isinstance(n, int) and n > 0:
                idx = n - 1
        if idx is None and rest:
            for i, name in enumerate(clean_names):
                if name and (name in rest or rest in name):
                    idx = i
                    break
        if idx is not None and not (0 <= idx < len(clean_names)):
            idx = None
        if idx is not None or rest in ("", "了", "这个", "它", "这个菜", "这道", "这道菜") or any(
                w in t for w in ("不要", "别做", "不吃", "不做", "不选")):
            return ("reject", idx)
    if any(k in t for k in _CHANGE_DISH_PHRASES):
        return ("change", None)
    m = _ORDINAL.match(t)
    if m:
        n = cooking._cn_to_int(m.group(1))
        if isinstance(n, int) and n > 0:
            return ("choose", n - 1)
    for i, name in enumerate(clean_names):
        if name and (name in t or (len(t) >= 2 and t in name)):
            return ("choose", i)
    if t in _START_CHOICE:
        return ("start", None)
    if classify_intent(raw) == "cook_start":
        return ("recommend", None)
    return None


class VoiceFlow:
    """idle → choosing → cooking 的语音会话编排。

    `handle(text)` 每次吃一句 ASR 文本，返回统一 dict：
    `{intent, phase, voice, ...}`；`voice` 就是该轮该说的话（sink 已发一遍）。
    """

    PHASES = ("idle", "choosing", "cooking")

    def __init__(self, *, sinks=None, recipes=None, available=None, top_k: int = 2,
                 inventory_fn=None, resume=None):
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
        self._last_ingredients: list[str] = list(self.available)
        self.ledger = interaction.DialogueLedger()
        # SOTA 第五轮：会话级忌口记忆（"我不吃辣 / 对花生过敏"）自动应用到推荐
        self.preferences = interaction.PreferenceMemory(
            normalizer=cooking.normalize_ingredient)
        # SOTA 第六轮：可选传入持久化状态（board UI 从 resume.json 读取）；有 cook 才形成续做提议
        loaded = continuity.normalize_state(resume) if isinstance(resume, dict) else None
        self.resume_offer = None
        if loaded is not None:
            self.preferences.restore(loaded.get("preferences"))
            if loaded.get("cook"):
                self.resume_offer = loaded

    def _cooking_progress_text(self, now: float | None = None) -> str:
        if self.cook is None:
            return "现在没有在做的菜。"
        steps = self.cook.steps
        i = self.cook.idx
        step = str(steps[i - 1] or "").strip() if 1 <= i <= len(steps) else ""
        msg = continuity.current_step_summary(
            cooking.dish_name(self.cook.dish), i, len(steps), step)
        try:
            view = self.cook.timer_view(now=now)
        except Exception:  # noqa: BLE001 — 脏计时不能拖垮对话
            view = None
        if isinstance(view, dict):
            if view.get("state") == "running" and view.get("remaining") is not None:
                left = max(1, int(view["remaining"] + 0.999))
                msg += f"本步计时还有约{cooking.fmt_duration(left)}。"
            elif view.get("state") == "fired":
                msg += "本步计时已经响过了。"
        return msg

    def _restore_resume(self, now: float | None = None) -> tuple[str, dict]:
        offer = self.resume_offer if isinstance(self.resume_offer, dict) else None
        if offer is None or not isinstance(offer.get("cook"), dict):
            return "现在没有上次没做完的菜；说「今天吃什么」开始新的。", {}
        c = offer["cook"]
        dishes = [dict(d) for d in (c.get("dishes") or []) if isinstance(d, dict)]
        idx = c.get("dish_idx", 0)
        try:
            idx = max(0, min(int(idx), len(dishes) - 1))
        except (TypeError, ValueError, OverflowError):
            idx = 0
        snap = c.get("snapshot") or {}
        self.dishes = dishes
        self._offer_idx = idx
        ing = list(c.get("ingredients") or [])
        if ing:
            self.available = ing
            self._last_ingredients = list(ing)
        self.cook = cooking.CookSession.restore(snap, dishes, self.sinks)
        self.cook.ledger = self.ledger
        timer = self.cook.rearm_current(now=now)
        view = self.cook.timer_view(now=now)
        conflict = self.preferences.conflicts(self.cook.dish)
        timer_note = ""
        if timer:
            timer_note = (f"本步计时按现在重新计"
                          f"{cooking.fmt_duration(timer['sec'])}，到点我叫你。")
        elif isinstance(view, dict) and view.get("state") == "fired":
            timer_note = "本步计时之前已经响过了。"
        conflict_note = (f"不过正在做的这道含{'、'.join(conflict)}，"
                         "要停就说「结束」。" if conflict else "")
        msg = continuity.resume_voice_text(
            offer, timer_note=timer_note, conflict_note=conflict_note)
        self.phase = "cooking"
        self.resume_offer = None
        self._emit(msg)
        return msg, {
            "dish": cooking.dish_name(self.cook.dish),
            "idx": self.cook.idx,
            "total": len(self.cook.steps),
            "dishes": dishes,
            "timer_rearmed": bool(timer),
            "conflict": conflict,
        }

    def _restart_dish(self, dish: dict, *, now: float | None = None,
                      servings=2) -> dict:
        self.cook = cooking.CookSession(dish, self.sinks, servings=servings,
                                        ledger=self.ledger)
        self.cook.start(now=now)
        out = self.cook.next(now=now)
        self.phase = "cooking"
        self.resume_offer = None
        return out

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

    def _emit(self, voice: str, screen: str = "", *, record: bool = True) -> None:
        text = str(voice or "").strip()
        if record and text:
            try:
                self.ledger.remember(text, source="voice_flow", mode=self.phase)
            except Exception:  # noqa: BLE001 — 记忆失败不能拖累编排
                pass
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
        self._last_ingredients = list(ingredients)
        prefs = self.preferences.filters()
        res = cooking.recommend_or_tell(ingredients, top_k=self.top_k,
                                        recipes=self.recipes, **prefs)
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
        self.resume_offer = None
        self.phase = "choosing"
        names = "、".join(cooking.dish_name(d) for d in dishes[:self.top_k])
        seen = ("刚拍的台面" if inv["live"] and not inv.get("empty_fallback")
                else "现有食材")
        pref_note = self.preferences.note()
        msg = (f"看到 {len(ingredients)} 样食材（{seen}），可以做{names}。"
               "做哪道？说「第一个」或直接报菜名。")
        if pref_note:
            msg = f"按你的忌口避开{pref_note}。" + msg
        self._emit(msg)
        return self._result("cook_start", msg, dishes=dishes, inventory=inv)

    def _ordinal(self, t: str) -> int | None:
        m = _ORDINAL.match(t)
        if not m:
            return None
        digit = m.group(1)
        n = cooking._cn_to_int(digit) if digit.isdigit() else cooking._cn_to_int(digit)
        return (n - 1) if isinstance(n, int) and n > 0 else None

    def _back_to_pool(self, *, undo: bool = False) -> dict:
        """从推荐态退回食材核对（SOTA 对话修复）：不把“改食材/上一步”当未知或开做。"""
        if self.phase == "choosing":
            self.phase = "idle"
            self.dishes = []
            self.cook = None
            self._offer_idx = 0
            lead = "好，退回上一步：" if undo else "好，改食材："
            msg = lead + "重新核对食材，再报一次食材或说「今天吃什么」重新盘点。"
            self._emit(msg)
            return self._result("edit_pool", msg)
        if self.phase == "cooking":
            msg = "正在做菜，先不切走；做完或说「结束」再改食材。"
            self._emit(msg)
            return self._result("edit_pool", msg)
        msg = ("现在还没有上一步可以退；直接报食材，或者说「今天吃什么」开始。"
               if undo else "现在还没开始选菜——直接报食材，或者说「今天吃什么」开始。")
        self._emit(msg)
        return self._result("edit_pool", msg)

    def _choose(self, text: str, now: float | None = None) -> dict:
        n = len(self.dishes)
        cur = self._offer_idx if 0 <= self._offer_idx < n else 0
        if self.dishes and interaction.is_compare_request(text):
            idxs = interaction.option_indices(text)
            if len(idxs) < 2:
                idxs = [cur] + ([i for i in range(n) if i != cur][:1] if n > 1 else [])
            msg = interaction.compare_options(self.dishes, idxs, self.available)
            self._emit(msg)
            return self._result("compare", msg)
        if self.dishes and interaction.is_option_inquiry(text):
            idxs = interaction.option_indices(text)
            target = idxs[0] if idxs else cur
            if not (0 <= target < n):
                msg = f"只有 {n} 道菜，说第1到第{n}个。"
                self._emit(msg)
                return self._result("option_info", msg)
            dish = self.dishes[target]
            msg = interaction.describe_option(target, dish, self.available)
            self._emit(msg)
            return self._result("option_info", msg,
                                dish=cooking.dish_name(dish), idx=target)
        if self.dishes and interaction.is_reason_request(text):
            idxs = interaction.option_indices(text)
            idx = idxs[0] if idxs else cur
            if not (0 <= idx < n):
                msg = f"只有 {n} 道菜，说第1到第{n}个。"
                self._emit(msg)
                return self._result("explain", msg)
            dish = self.dishes[idx]
            msg = interaction.explain_recommendation(dish, self.available)
            pref_note = self.preferences.note()
            if pref_note:
                msg += f"（已按你的忌口避开{pref_note}）"
            self._emit(msg)
            return self._result("explain", msg, dish=cooking.dish_name(dish))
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
            self.cook = cooking.CookSession(dish, self.sinks, ledger=self.ledger)
            # now 必须穿透到 CookSession.start：dev/测试注入的时钟仿真锚点
            # 若在这里丢掉，后续 timer 的 armed_at 会对不上，过点提醒永不触发。
            out = self.cook.start(now=now)
            self.phase = "cooking"
            self.resume_offer = None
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
        if interaction.is_stop_request(text):
            # 用户明确叫停：只给屏幕视觉反馈，不再继续播报语音
            msg = "好，后面的先不播了。"
            try:
                self.sinks.get("screen", lambda m: None)(msg)
            except Exception:  # noqa: BLE001 — 外设异常不中断编排
                pass
            return {**self._result("stop", "", handled=True), "screen": msg}
        if interaction.is_recap_request(text):
            msg = interaction.recap_reply(self.ledger.last())
            self._emit(msg, record=False)
            return self._result("recap", msg)
        # SOTA 第六轮：跨重启续做 / 进度查询 / 从头开始 / 丢弃续做提议
        cooking_now = self.phase == "cooking" and self.cook is not None
        if continuity.is_resume_status_query(text):
            if cooking_now:
                msg = self._cooking_progress_text(now=now)
            elif self.resume_offer is not None:
                msg = continuity.resume_offer_text(self.resume_offer)
            else:
                msg = "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
            self._emit(msg)
            return self._result("resume_status", msg,
                                has_offer=bool(self.resume_offer))
        if continuity.is_resume_dismiss_request(text):
            if cooking_now:
                msg = "正在做菜；要停就说「结束菜谱模式」，我不擅自把进度丢掉。"
                self._emit(msg)
                return self._result("resume", msg)
            if self.resume_offer is not None:
                self.resume_offer = None
                msg = "好，上次那道先不续做了；想重新开始就说「今天吃什么」。"
                self._emit(msg)
                return self._result("resume_dismiss", msg)
            msg = "现在没有待续做的菜；说「今天吃什么」开始新的。"
            self._emit(msg)
            return self._result("resume_dismiss", msg)
        if not (cooking_now and continuity.is_continue_next_phrase(text)):
            if continuity.is_resume_request(text):
                if cooking_now:
                    msg = self._cooking_progress_text(now=now)
                    self._emit(msg)
                    return self._result("resume", msg)
                if self.resume_offer is not None:
                    msg, extra = self._restore_resume(now=now)
                    return self._result("resume", msg, **extra)
                msg = ("现在没有上次没做完的菜；"
                       "说「今天吃什么」开始新的。")
                self._emit(msg)
                return self._result("resume", msg)
            if continuity.is_restart_request(text):
                if cooking_now and self.cook is not None:
                    dish = self.cook.dish
                    servings = self.cook.servings
                    self.resume_offer = None
                    out = self._restart_dish(dish, now=now, servings=servings)
                    return {"intent": "resume_restart", "phase": self.phase,
                            "dish": cooking.dish_name(dish), **out}
                if self.resume_offer is not None:
                    c = self.resume_offer.get("cook") or {}
                    dishes = [dict(d) for d in (c.get("dishes") or [])
                              if isinstance(d, dict)]
                    idx = c.get("dish_idx", 0)
                    try:
                        idx = max(0, min(int(idx), len(dishes) - 1))
                    except (TypeError, ValueError, OverflowError):
                        idx = 0
                    if dishes:
                        dish = dishes[idx]
                        self.dishes = dishes
                        self._offer_idx = idx
                        ing = list(c.get("ingredients") or [])
                        if ing:
                            self.available = ing
                            self._last_ingredients = list(ing)
                        servings = (c.get("snapshot") or {}).get("servings", 2)
                        self.resume_offer = None
                        out = self._restart_dish(
                            dish, now=now, servings=servings)
                        return {"intent": "resume_restart",
                                "phase": self.phase,
                                "dish": cooking.dish_name(dish), **out}
                msg = ("现在没有在做的菜，也没有可重来的上次进度；"
                       "说「今天吃什么」开始新的。")
                self._emit(msg)
                return self._result("resume_restart", msg)
        # SOTA 第五轮：饮食偏好/忌口记忆先于选菜与做菜指令；否定选项/退出语不误吞
        pref = self.preferences.apply(
            text, known_dishes=[cooking.dish_name(d) for d in self.dishes],
            known_ingredients=cooking.known_ingredients(self.recipes))
        if pref is not None:
            action = pref.get("action")
            changed = bool(pref.get("changed"))
            msg = pref["message"]
            extra: dict = {"action": action, "changed": changed,
                           "filters": self.preferences.filters()}
            if (self.phase == "cooking" and self.cook is not None
                    and changed and action in ("set", "clear")):
                conflict = self.preferences.conflicts(self.cook.dish)
                if conflict:
                    msg += (f"不过正在做的这道含{'、'.join(conflict)}，"
                            "要停就说「结束」。")
                extra["conflict"] = conflict
            elif (self.phase == "choosing" and self.dishes
                  and action == "set" and changed):
                kept, removed = self.preferences.filter_dishes(self.dishes)
                if removed:
                    if kept:
                        self.dishes = kept
                        self._offer_idx = max(
                            0, min(self._offer_idx, len(kept) - 1))
                        names = "、".join(
                            cooking.dish_name(d) for d in kept[:self.top_k])
                        msg += (f"已避开{len(removed)}道，现在能做{names}；"
                                "说「第一个」或菜名。")
                    else:
                        items = list(self._last_ingredients or self.available)
                        res2 = cooking.recommend_or_tell(
                            items, top_k=self.top_k, recipes=self.recipes,
                            **self.preferences.filters())
                        new_dishes = list(res2.get("dishes") or [])
                        if new_dishes:
                            self.dishes = new_dishes
                            self._offer_idx = 0
                            names = "、".join(
                                cooking.dish_name(d)
                                for d in new_dishes[:self.top_k])
                            msg += (f"已避开{len(removed)}道，按新忌口重算可以做"
                                    f"{names}；说「第一个」或菜名。")
                        else:
                            self.dishes = []
                            self.phase = "idle"
                            self._offer_idx = 0
                            msg += (res2.get("message")
                                    or "按现在忌口没找到能做的菜。")
                    extra["filtered"] = len(removed)
                    extra["remaining"] = len(self.dishes)
            elif (self.phase == "choosing" and self.dishes
                  and action == "clear" and changed):
                msg += "以后推荐会正常带上；想重算就说「今天吃什么」。"
            self._emit(msg)
            return self._result("preference", msg, **extra)
        if interaction.is_pool_edit_request(text):
            return self._back_to_pool()
        if interaction.is_undo_request(text) and self.phase != "cooking":
            return self._back_to_pool(undo=True)
        if social.is_social_ack(text):
            phase = ("done" if (self.phase == "cooking" and self.cook is not None
                               and self.cook.done) else self.phase)
            msg = social.ack_reply(phase)
            self._emit(msg)
            return self._result("social", msg, handled=True)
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
