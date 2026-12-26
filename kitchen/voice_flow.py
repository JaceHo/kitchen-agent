#!/usr/bin/env python3
"""语音顶层编排：一句话切进「灶台私厨」并接着对话。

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

from . import board, continuity, cooking, interaction, relation_index, social, voice_attention

# 进入技能二的口语（ normalize 后精确匹配 + 原文子串兜底）
_COOK_START = {
    "吃什么", "吃啥",     "做什么吃", "做啥吃", "做啥", "做什么", "做点吃的", "来点吃的",
    "有啥吃的", "有什么吃的", "想吃什么", "想做菜", "我要做菜",
    "做菜", "做饭", "推荐菜", "推荐个菜", "今晚做啥", "今天做啥",
    "看看吃什么", "吃点什么", "弄点吃的",
    "开始做", "开始做菜", "开始做饭", "开始炒", "开始烹饪", "开炒", "开做", "开火", "开锅",
    "灶台私厨", "私厨", "今天想吃什么",
}
_COOK_HINT = ("吃什么", "吃啥", "做菜", "做饭", "推荐菜", "推荐个菜",
              "做点吃的", "来点吃的", "弄点吃的", "想吃什么", "做啥", "做什么",
              "开始做", "开炒", "开做", "开始烹饪", "灶台私厨", "私厨")
_EXACT_EXIT = {"退出", "不做了", "取消", "算了", "结束", "不吃了"}

_TAIL = re.compile(
    r"(?:吧|啊|呀|呢|吗|嘛|哦|谢谢|谢了|就好|先|一下|好吧|好吗|行吗|可以吗)+$")
_LEAD = re.compile(
    r"^(?:那个|嗯|唉|诶|哎|请问|请|麻烦|那就|那|我们|咱们|我|我想|我要|想要|想|"
    r"帮我|给我|直接|要不|还是|先|暂时|现在|今晚|今天|就|来|去)+")
_NEG = re.compile(r"^(?:先?别|不要|不用|不想|不|停止|取消)")
_ORDINAL = re.compile(
    r"^(?:第)?([0-9零一两二三四五六七八九十]+)(?:(?:个|道|样|份|号)(?:菜|饭)?)?$")
_CHOICE_LEAD = re.compile(
    r"^(?:我|我们|咱们|那|那就|嗯|好|行|先|直接|还是|就|开始|帮我|给我|"
    r"要|想|吃|做|选|点|来|按)+")
_CHOICE_TAIL = re.compile(r"[了啦吧啊呀呢嘛哦]+$")
# 换菜/再推荐同一套短语：UI、VoiceFlow 与意图分类共用，不能再各自维护一份。
_CHANGE_DISH_PHRASES = (
    "换一道", "换一个", "换一道菜", "换一个菜", "换个菜", "换菜", "换道菜",
    "换别的", "换别的菜", "换到别的", "换成别的", "换成其他", "换点别的",
    "换其他的", "换一批", "换一批菜", "换一轮", "换个推荐", "换推荐", "换一个推荐",
    "下一道", "下一道菜", "下一个", "下一个菜", "另一个", "另一个菜",
    "另一道", "另一道菜", "别的", "别的菜",
    "再来一道", "再来一道菜", "再来一个", "再换一个", "再换一道",
    "再推荐一道", "再推荐一个", "再推荐几个", "再推荐一道菜",
    "重新推荐", "重新推一个",
    "还有其他菜吗", "还有别的菜吗", "还有别的吗", "还有别的菜",
    "还有其他推荐吗", "还有没有别的", "还有没有其他菜", "还有没有其他推荐",
    "来点别的", "整点别的",
)
_CHANGE_DISH_RE = re.compile(
    r"(?:"
    r"换(?:一?个|一?道|一?份|一?批|一轮)(?:菜)?"
    r"|换菜|换道菜|换个菜|换份菜"
    r"|换(?:个|成|到)?别的(?:菜)?|换(?:成|到)?其他(?:的)?(?:菜)?"
    r"|换一?批(?:菜)?|换一?轮|换个推荐|换推荐|换一个推荐"
    r"|下一?道(?:菜)?|下一?个(?:菜)?|另一?道(?:菜)?|另一?个(?:菜)?"
    r"|再来一?道(?:菜)?|再来一?个|再换(?:一?个|一?道)?"
    r"|(?:再|重新|另外)(?:给我|帮我)?(?:推荐|推)(?:一?个|一?道|几?个|几?道|一下)?"
    r"|还有(?:没有)?(?:别的|其他|其它|别样)(?:菜|推荐)?(?:吗|嘛|呢)?"
    r"|还有(?:什么|啥)(?:别的)?(?:菜|好菜)"
    r"|来点别的|整点别的"
    r")"
)
# P1 关系索引：显式「类似菜」口令必须先于普通换菜/数字解析；
# 普通「换一道/下一道」仍走原 _CHANGE_DISH_PHRASES / next_dish，不改变旧行为。
_SIMILAR_DISH_PHRASES = (
    "换一道类似的", "换一个类似的", "换个类似的", "换道类似的", "换个差不多的",
    "换一道差不多的", "换道差不多的", "换一道相似菜", "换一个相似菜", "换个相似菜",
    "换道相似菜", "换一道相似的", "换一个相似的", "换个相似的",
    "换一道同类的", "换一个同类的", "换个同类的", "同类菜",
    "换一道像这样的", "换个像这样的", "还有类似的吗", "还有类似的菜吗",
    "有没有类似的", "有没有类似的菜", "还有差不多的吗", "还有差不多的菜吗",
    "来一道类似的", "来个类似的", "再换一道类似的", "再来一道类似的",
    "类似的做法", "换个差不多", "换一道差不多",
)
_SIMILAR_DISH_RE = re.compile(
    r"(?:换|来|要|还有|有没有|再|整|弄)(?:一?个|一?道|一?份|点|些)?"
    r"(?:跟|和)?(?:这个|这道|它)?"
    r"(?:差不多|类似|相似|同类|像这个|像这样)(?:的)?(?:菜)?"
)

# P1-B 替代提示：只在用户明确表达「缺 X / 替换 X」时触发；不抢
# 「把 X 换成 Y」这类已有池编辑指令，也不是营养等价承诺。
_SUB_QUERY_CUES = ("代替", "替代", "换什么", "换啥", "换成什么", "怎么办", "咋办")
_SUB_STRONG_CUES = ("代替", "替代", "换什么", "换啥", "换成什么")
_SUB_MISSING_CUES = ("没有", "没", "缺", "少了", "用完", "没了", "不够")
_SUB_KNOWN_CACHE: dict | None = None


def is_similar_dish_command(text: str) -> bool:
    """识别「换一道类似的 / 还有差不多的吗」等显式相似换菜口令。"""
    t = _normalize(text)
    if not t:
        return False
    if any(k in t for k in _SIMILAR_DISH_PHRASES):
        return True
    return bool(_SIMILAR_DISH_RE.search(t))


def _sub_known_map() -> dict:
    """token(规范名/别名/英文小写) -> 规范食材名；缓存一次，纯只读。"""
    global _SUB_KNOWN_CACHE
    if _SUB_KNOWN_CACHE is not None:
        return _SUB_KNOWN_CACHE
    out: dict[str, str] = {}
    try:
        known = cooking.known_ingredients()
    except Exception:  # noqa: BLE001 — 脏菜谱不能拖垮语音入口
        known = set()
    for name in known:
        if not name:
            continue
        raw = str(name).strip().lower()
        canon = cooking.normalize_ingredient(raw)
        if raw:
            out[raw] = canon
        if canon:
            out.setdefault(str(canon).lower(), canon)
    for alias, canon in cooking.INGREDIENT_ALIASES.items():
        a = str(alias or "").strip().lower()
        c = cooking.normalize_ingredient(canon)
        if a and c:
            out[a] = c
    _SUB_KNOWN_CACHE = out
    return out


def parse_substitute_request(text: str, *, known_map: dict | None = None) -> str | None:
    """解析「没有西红柿怎么办 / 西红柿可以用什么代替 / 没木耳换什么」→ 目标食材。

    只在同时出现「替换/怎么办」问法 + 缺失/替换线索时返回；「把西红柿换成青椒」
    这类显式改池指令返回 None（交回原池编辑流程）。无法确定食材也返回 None。
    """
    raw = re.sub(r"[\s，。！？!?、,.~～…：:；;]+", "", str(text or "")).lower()
    if not raw:
        return None
    if not any(c in raw for c in _SUB_QUERY_CUES):
        return None
    has_missing = any(c in raw for c in _SUB_MISSING_CUES)
    has_replace = any(c in raw for c in _SUB_STRONG_CUES)
    if not (has_missing or has_replace):
        return None
    mapping = known_map if isinstance(known_map, dict) else _sub_known_map()
    hits: list[tuple[int, int, str]] = []
    for token in sorted(mapping, key=len, reverse=True):
        if not token:
            continue
        start = raw.find(token)
        while start >= 0:
            end = start + len(token)
            if not any(not (end <= s or start >= e) for s, e, _ in hits):
                hits.append((start, end, mapping[token]))
                break
            start = raw.find(token, start + 1)
    if not hits:
        return None
    hits.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    # 优先「没有/没/缺」紧邻的那个食材，避免「没有西红柿和鸡蛋」误取后项
    for start, _end, canon in hits:
        prefix = raw[max(0, start - 4):start]
        if any(m in prefix for m in ("没有", "没", "缺", "少了")):
            return canon
    return hits[0][2]


def format_substitute_reply(target: str, candidates: list[dict]) -> str:
    """把同 group 共现候选转成诚实话术：只说搭配建议，不说营养等价。"""
    name = str(target or "").strip() or "这样食材"
    rows = [c for c in (candidates or []) if isinstance(c, dict)
            and str(c.get("ingredient") or "").strip()]
    if not rows:
        return f"没有{name}的话，本地菜谱里找不到合适的替代，建议换一道菜。"
    top = rows[0]
    glabel = relation_index.group_label(str(top.get("group") or ""))
    msg = (f"没有{name}的话，可以试试{top['ingredient']}："
           f"和{name}同属{glabel}，在本地菜谱里一起出现在"
           f"{int(top.get('co_recipes', 0) or 0)}道菜里。")
    if len(rows) > 1:
        msg += (f"也可以考虑{rows[1]['ingredient']}"
                f"（同属{glabel}，共现"
                f"{int(rows[1].get('co_recipes', 0) or 0)}道）。")
    msg += "只是搭配建议，不是营养等价。"
    return msg


# 选菜阶段的否定句：「不要酸辣土豆丝」「别做第一个」「我不吃…」必须先于
# 菜名子串匹配判断，否则名字在否定句里反而命中、直接把被拒的菜端上来。
_CHOOSE_NEG = re.compile(
    r"^(?:我|我们|咱们)?(?:先?别|不要|不用|不想|不|停止|取消)(?:再|去)?(?:做|吃|选|要)?")
_REJECT_SUFFIX_RE = re.compile(
    r"^(.+?)(?:不要了?|不吃了?|不做了?|不选了?|别做了?|别吃了?|算了)(?:吧|啊|呀|啦|了)*$")


def _normalize(text: str) -> str:
    """去标点 → 剥句尾语气词 → 循环剥句首垫词。与 cooking.parse_command 同口径。"""
    t = re.sub(r"[\s，。！？!?、,.~～…：:；;]+", "", str(text or ""))
    while True:
        new = _TAIL.sub("", t)
        if new == t:
            break
        t = new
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
    r"到底|开始|有点|肚子有点|肚子好|肚子|快|真|太|好|都|那|随便)+")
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
    # 做菜 / 做饭 / 下厨 / 做点什么菜 / 开火开炒 / 开始做菜
    re.compile(
        r"^(?:想|要|打算|准备|该|得)?(?:做菜|做饭|下厨|开火|开炒|开锅|开做|"
        r"做顿饭|烹饪|煮饭)(?:吗|嘛|呢)?$"),
    # 推荐个菜 / 推荐一道菜 / 有什么吃的 / 看看有啥吃的 / 还能做什么菜
    re.compile(
        r"^(?:推荐|看看|帮忙看看|帮我看看|给我推荐|推荐一下)"
        r"(?:一下|个|点|些|一道|几道|几个)?(?:菜|吃的|吃什么|吃啥)$"),
    re.compile(
        r"^(?:有|还有|看看)(?:什么|啥|哪些)(?:菜|吃的|好吃的|能吃的)$"),
    re.compile(
        r"^(?:还)?(?:能|可以|会)(?:做|吃)(?:什么|啥)(?:菜|吃的|好吃的)?$"),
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
    """识别「找饭吃 / 决定吃什么 / 想做点吃的」倾向，与「烹饪模式」同一烹饪入口。

    例：今晚吃什么 / 早餐吃什么 / 吃点什么呢 / 想吃点东西 / 做点什么吃呢 /
    来点吃的 / 推荐个菜 / 有点饿了 → True；「今天不吃什么」「吃过了」「吃点药」
    「今天天气不错」「结束菜谱模式 / 结束烹饪模式」→ False。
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
    if (t in _EXACT_EXIT or any(k in t for k in ("退出", "关闭", "结束", "不做了", "取消做菜"))):
        return "exit"
    core = _SELF_LEAD.sub("", t)
    if _is_negated_start(t) or _is_negated_start(core):
        return "unknown"
    if _looks_like_cook_start(raw, t):
        return "cook_start"
    # 换推荐口语要先于 parse_command 拦截，否则「换一道」会被读成 switch 第1步
    if is_similar_dish_command(text) or is_change_dish_command(text):
        return "choose"
    act, _ = cooking.parse_command(text)
    if act in ("next", "repeat", "switch", "status", "negated",
               "undo", "prev_info", "recap",
               "pause_timer", "resume_timer", "extend_timer",
               "set_timer", "cancel_timer"):
        return "cook_cmd"
    choice = classify_recipe_choice(text, [])
    if choice and choice[0] in ("choose", "change", "reject", "confirm", "start"):
        return "choose"
    return "unknown"


def _looks_like_cook_start(raw: str, t: str) -> bool:
    probe = raw + "|" + t
    return (t in _COOK_START or any(k in probe for k in _COOK_HINT)
            or is_food_tendency(raw))


# ---------------------------------------------------------------- v2a 模式语音切换
# 板端 UI 只有两页（巡检 / 烹饪）。模式口令独立于 classify_intent：后者管「灶台私厨」
# 会话编排，这里只回答「要不要切页」；两者共用一套 ASR 口径，互不吞话。
_MODE_PATROL_WORDS = ("巡检", "寻检", "训检", "巡护", "巡视", "看护",
                      "巡一下", "检查厨房", "厨房看护", "看厨房", "看下厨房",
                      "看看厨房", "监控厨房", "监控下厨房", "盯着厨房", "厨房巡检")
_MODE_RECIPE_WORDS = ("烹饪", "菜谱", "菜普", "菜铺", "菜埔", "食谱", "菜单", "做菜", "做饭",
                      "吃什么", "吃啥", "吃点什么", "想吃什么", "做啥吃", "推荐菜",
                      "做什么菜", "今晚吃", "今天吃", "开炒", "开做",
                      "灶台私厨", "私厨")
_MODE_EXIT_WORDS = ("结束", "退出", "关闭", "停止", "取消", "关掉", "停掉", "离开")
_MODE_SWITCH_RE = re.compile(
    r"(?:切到|切换到|换到|换成|回到|转到|改成|转为|进入|打开|开始)"
    r"(巡检|寻检|训检|看护|烹饪|菜谱|菜普|菜铺|灶台私厨|私厨|做饭|做菜)")
_MODE_NEG_RE = re.compile(r"^(?:先?别|不要|不用|不想|不)(?:再|接着)?(?:切换?|进入?|打开?|开始|去|做|吃)?")


def _classify_mode_raw(text: str) -> str | None:
    """把一句 ASR 文本判成页面切换口令：``patrol`` / ``recipe`` / ``None``。

    正式模式名：巡检模式 / 烹饪模式；同时保留旧别名「菜谱 / 菜谱模式 / 今天吃什么」
    以兼容旧口令与 ASR 转写。显式「结束/退出/切到」优先于普通关键词（否则
    「结束烹饪模式 / 结束菜谱模式」会被「烹饪 / 菜谱」子串误判成进入烹饪）。
    也容忍板载 ASR 把「烹饪模式」转成「爱股模式 / 爱虎模式」这类只剩「模式」
    后缀的噪声（有「模式」且无巡检词 → 烹饪），但**不**对无关闲聊猜模式，判不出返回 None。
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
    if t in ("退出", "退出模式", "结束", "结束模式", "关闭", "关闭模式",
             "停止", "停止模式", "退出当前模式", "关闭当前模式", "结束当前模式"):
        return "patrol"
    # 「语音模式/语音问答/语音对话」是 Omni 实时对话口令，不是烹饪/菜谱模式切换。
    if re.search(r"语[音因英阴](?:模[式试事是型]|问答|对话|助手)", t):
        return None

    # 显式「切到/返回 X」给出目的地，优先于其它子串。
    m = _MODE_SWITCH_RE.search(t)
    if m:
        return "patrol" if any(k in m.group(1) for k in ("巡", "寻", "训", "看护")) else "recipe"

    if has_exit:
        if has_patrol and not has_recipe:
            return "recipe"          # 结束巡检 → 回烹饪
        if has_recipe or has_pattern or any(k in t for k in ("菜", "饭", "吃")):
            return "patrol"          # 结束烹饪模式（旧别名 菜谱模式）/ 退出做菜 / 结束模式 → 回巡检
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
        # 容忍「烹饪模式 / 菜谱模式」被 ASR 听成「爱股模式 / 爱虎模式」，
        # 但裸「模式。」是「巡检模式。」被截断后的尾片（2026-12-23 真机事故：
        # 巡检应答后 3s 又来一句「模式。」，旧逻辑把它误切回烹饪）。
        # 只有「模式」前有至少两个实义汉字、且不是通用切换/指代词时才认烹饪。
        idx = t.find("模式")
        prefix = t[:idx] if idx > 0 else ""
        prefix_cn = re.findall(r"[\u4e00-\u9fff]", prefix)
        if len(prefix_cn) >= 2 and prefix not in (
                "那个", "这个", "什么", "怎么", "切换", "回到", "进入",
                "打开", "开始", "关闭", "结束", "退出", "停止"):
            return "recipe"
        return None
    return None


# 常驻监听（ambient）比手动点「语音」更容易听到环境噪声 / 板子自己的 TTS 尾音。
# 这里只做一道严格收口：模式口令必须像一条明确指令，不能是「巡检提醒药品瓶罐」
# 「巡检醒」这类长句/回声碎片；手动语音入口保持原有宽松识别（兼容 ASR 变体）。
_AMBIENT_ECHO_HINTS = ("提醒", "告警", "检测到", "发现", "我就在", "灶台", "水槽",
                       "好嘞", "已切到", "已回到", "有情况", "正在", "盯着")
_AMBIENT_PATROL_RE = re.compile(
    r"^(?:(?:开始|进入|回到|切到|切换到|换到|换成|转到|改成|转为|打开|回|去)(?:到)?)?"
    r"(?:厨房)?(?:巡检|寻检|训检|巡护|巡视|看护|检查厨房|看厨房|看下厨房|看看厨房|"
    r"监控厨房|监控下厨房|盯着厨房|厨房巡检|巡一下)"
    r"(?:模式)?(?:一下)?(?:吧|呀|啊|哦|呢|嘛)?$"
)
# 常驻监听里的「退出做菜 / 结束做菜 / 不做饭了」等收尾口令：必须是完整短句，
# 避免把环境里的「结束了」「不做了」误当切页（TTS 回声已在更前面被过滤）。
_AMBIENT_COOK_EXIT_RE = re.compile(
    r"^(?:我|我们|咱们)?(?:先|今天|现在|暂时|这顿)?(?:"
    r"(?:退出|结束|关闭|关掉|停止|取消|停掉|离开)"
    r"(?:做菜|做饭|烹饪|菜谱|炒菜|煮饭|烹饪模式|菜谱模式|做菜模式|做饭模式)"
    r"|(?:不做|不做菜|不做饭|不炒|不煮|不吃了|不做了)"
    r")(?:了|吧|啦|呀|啊|哦|呢|嘛)*$"
)


def _ambient_mode_command_allowed(t: str, target: str) -> bool:
    explicit = bool(_MODE_SWITCH_RE.search(t))
    if explicit:
        return True
    has_exit = any(w in t for w in _MODE_EXIT_WORDS)
    if target == "patrol":
        if has_exit and len(t) <= 12 and (
                "模式" in t or "烹饪" in t or "菜谱" in t
                or any(k in t for k in ("做菜", "做饭", "炒菜", "煮饭"))):
            return True
        if len(t) <= 14 and _AMBIENT_COOK_EXIT_RE.match(t):
            return True
        core = _TAIL.sub("", t)
        core = re.sub(r"(?:一下)$", "", core)
        return bool(_AMBIENT_PATROL_RE.match(t) or _AMBIENT_PATROL_RE.match(core))
    if any(h in t for h in _AMBIENT_ECHO_HINTS):
        return False
    if len(t) > 16:
        return False
    return True


def classify_mode_command(text: str, *, ambient: bool = False) -> str | None:
    """把一句 ASR 文本判成页面切换口令：``patrol`` / ``recipe`` / ``None``。

    ambient=True 用于常驻监听队列：拒绝环境声/TTS 回声片段（如「巡检提醒药品瓶罐」
    「巡检醒」「我就在巡检模式呢」）误触发切页播报；手动语音按钮仍走宽松模式。
    """
    target = _classify_mode_raw(text)
    if not target or not ambient:
        return target
    raw = str(text or "")
    t = _normalize(raw) or re.sub(r"[\s，。！？!?、,.]", "", raw)
    if not t:
        return None
    if not _ambient_mode_command_allowed(t, target):
        return None
    return target


# ---------------------------------------------------------------- 推荐/确认页语音决策
# 供 UI 主循环复用：推荐列表已经展示但还没开做时，语音要能像点击一样选菜、
# 换菜、拒绝、开做；食材池确认页语音也能当显式确认，延续「语音选菜→自动开做」。
_START_CHOICE = {
    "开始", "开始吧", "开始做", "开始做饭", "开始做菜", "开始教学", "开做",
    "做吧", "做这个", "做这道", "做这道菜", "就做这个", "就做这道", "就它了",
    "就这个", "这个", "这个吧", "这道", "这道吧", "选这个",
    "它", "它了", "它吧", "这个了", "这道菜", "就这道菜",
    "开始炒", "开始烹饪", "开始做这道", "开始做这道菜", "开炒", "开火", "开锅",
    "做这道菜", "做这个菜", "就做这道菜", "就做它", "就选这个", "就要这个",
}
_START_CHOICE_RE = re.compile(
    r"^(?:"
    r"开始(?:做这道菜|做这道|做这个菜|做这个|做菜|做饭|做它|做|炒菜|炒|烹饪|煮饭|煮)?"
    r"|开(?:做|炒|火|锅|工)"
    r"|做(?:这个菜|这个|这道菜|这道|它)?"
    r"|(?:就|要|就要|选|就选|我选|来)(?:做|吃|选)?(?:这个菜|这个|这道菜|这道|它)"
    r"|(?:就它|就这个|就这道菜|就这道|这个菜|这个|这道菜|这道|它)"
    r")(?:了|吧|啊|呀|呢|嘛|哦)*$"
)
_CONFIRM_CHOICE = {
    "确认", "确认一下", "确认看推荐", "确认食材", "确认食材池", "看推荐",
    "开始推荐", "推荐", "推荐吧", "看看", "看看吧", "看看能做什么",
    "看看能做什么菜", "能做什么", "能做什么菜", "看看吃什么", "看看有啥吃的",
    "确认推荐", "确认一下推荐", "看看推荐", "看下推荐", "给我推荐",
    "出推荐", "可以了", "没问题", "都对", "食材没问题", "就这些", "就用这些",
}
_CONFIRM_CHOICE_RE = re.compile(
    r"^(?:"
    r"(?:确认|确定)(?:一下)?(?:看)?(?:推荐|食材池?|菜单|这些|无误)?"
    r"|(?:看|看看|看下|看一下|瞧一瞧|瞧一下|瞧)(?:看)?"
    r"(?:推荐|能做什么菜?|能做什么|能做什么饭|吃什么|有啥吃的)"
    r"|(?:开始|出|给|给我|帮我|要|来)(?:个|点|一下)?推荐(?:吧|一下|看看)?"
    r"|推荐(?:一下|吧|一个|几个|个菜|点吃的)?"
    r"|看看(?:吧)?|能做什么菜?|可以了|没问题|都对|对的|没错|"
    r"这些|用这些|按这些|食材没问题|食材都对|就这些|就用这些|就按这些|这样就行|行了|好了"
    r")$"
)
_CHANGE_DISH_PHRASES = tuple(_CHANGE_DISH_PHRASES)  # 兼容旧引用，实际真源见文件顶部


def _choice_ordinal(text: str) -> int | None:
    """从「我选第一个 / 1号 / 第二道菜 / 就做第一个」抽出 0-based 序号。"""
    s = str(text or "").strip()
    if not s:
        return None
    # 循环剥掉选择动词/垫词，让「帮我选第2道菜」「就做1号」都落到序数。
    for _ in range(4):
        new = _CHOICE_LEAD.sub("", s)
        if new == s:
            break
        s = new
    s = _CHOICE_TAIL.sub("", s)
    m = _ORDINAL.match(s)
    if not m:
        return None
    n = cooking._cn_to_int(m.group(1))
    return (n - 1) if isinstance(n, int) and n > 0 else None


def _choice_name_index(rest: str, names) -> int | None:
    for i, name in enumerate(names):
        if not name:
            continue
        if name in rest or (len(rest) >= 2 and rest in name):
            return i
    return None


def is_change_dish_command(text: str) -> bool:
    """做菜中「换一道」类口语（与「换第3步」区分：带步数的是切步，不是换菜）。

    注意：「换一道/换一个/换一道菜」里的「一」会被 `parse_command` 的宽松数字
    正则读成 `switch(1)`；换菜短语本身必须先于这个解析结果生效，否则用户做菜中
    喊「换一道」会被当成回头重做第 1 步（真声学回环探针 C6 抓到的回归）。
    """
    if is_similar_dish_command(text):
        return False
    t = _normalize(text)
    if not t:
        return False
    if not (any(k in t for k in _CHANGE_DISH_PHRASES) or _CHANGE_DISH_RE.search(t)):
        return False
    act, _ = cooking.parse_command(text)
    if act in ("next", "repeat", "status", "negated"):
        return False
    # 去掉换菜短语后若仍剩「第N步 / N步」，才算显式切步纠错；否则就是换菜
    residual = _CHANGE_DISH_RE.sub("", t)
    for k in sorted(_CHANGE_DISH_PHRASES, key=len, reverse=True):
        residual = residual.replace(k, "")
    residual = residual.strip("，,。.!！ ")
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
    clean_names = _clean_names([str(n or "").strip() for n in (names or []) if str(n or "").strip()])
    if t in _CONFIRM_CHOICE or _CONFIRM_CHOICE_RE.match(t):
        return ("confirm", None)

    # 1) 否定：前置「不要/别做/不吃…」与后置「第一个不要了」
    neg = _CHOOSE_NEG.match(t)
    if neg:
        rest = _CHOICE_TAIL.sub("", t[neg.end():].strip() or "")
        idx = _choice_ordinal(rest)
        if idx is None:
            idx = _choice_name_index(rest, clean_names)
        if idx is not None and not (0 <= idx < len(clean_names)):
            idx = None
        if (idx is not None or rest in ("", "这个", "它", "这个菜", "这道", "这道菜")
                or any(w in t for w in ("不要", "别做", "不吃", "不做", "不选"))):
            return ("reject", idx)
    sm = _REJECT_SUFFIX_RE.match(t)
    if sm:
        prefix = _CHOICE_TAIL.sub("", sm.group(1).strip())
        idx = _choice_ordinal(prefix)
        if idx is None:
            idx = _choice_name_index(prefix, clean_names)
        if idx is not None and not (0 <= idx < len(clean_names)):
            idx = None
        if idx is not None or prefix in ("这个", "它", "这个菜", "这道", "这道菜") \
                or "第" in prefix:
            return ("reject", idx)

    # 2) 相似的菜优先于普通换菜/数字解析；普通「换一道」仍返回 change
    if is_similar_dish_command(raw):
        return ("similar", None)
    # 2.1) 换一批 / 还有别的菜吗 / 再推荐一道
    if is_change_dish_command(raw):
        return ("change", None)

    # 3) 选菜序号：我选第一个 / 1号 / 第二道菜 / 就做第一个
    ord_idx = _choice_ordinal(t)
    if ord_idx is not None:
        return ("choose", ord_idx)

    # 4) 菜名：原句或去掉选择垫词后的核心句
    stripped = t
    for _ in range(4):
        new = _CHOICE_LEAD.sub("", stripped)
        if new == stripped:
            break
        stripped = new
    stripped = _CHOICE_TAIL.sub("", stripped)
    for i, name in enumerate(clean_names):
        if name and (name in t or name in stripped
                     or (len(stripped) >= 2 and stripped in name)):
            return ("choose", i)

    # 5) 开做：开始做这个 / 开炒 / 做吧 / 就它了
    if t in _START_CHOICE or _START_CHOICE_RE.match(t):
        return ("start", None)
    if _looks_like_cook_start(raw, t):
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
        # P1 关系索引：普通 dict 构建（158 道菜 <2ms）；只在显式相似/替代口令时查询
        self._index = relation_index.RelationIndex(recipes=self.recipes)
        self._similar_seen: set[str] = set()
        self._similar_steps = 0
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
            elif view.get("state") == "paused":
                rem = view.get("remaining")
                if rem is not None and float(rem) > 0:
                    left = max(1, int(float(rem) + 0.999))
                    msg += (f"本步计时已暂停，还剩约{cooking.fmt_duration(left)}。"
                            "说「继续计时」恢复。")
                else:
                    msg += ("本步计时已暂停，暂停时已经到点了。"
                            "说「继续计时」我马上提醒。")
            elif view.get("state") == "fired":
                msg += "本步计时已经响过了。"
        try:
            alarm = self.cook.alarm_view(now=now)
        except Exception:  # noqa: BLE001
            alarm = None
        if isinstance(alarm, dict):
            if alarm.get("state") == "running":
                left = max(1, int(float(alarm.get("remaining") or 0) + 0.999))
                msg += f"另外还有提醒约{cooking.fmt_duration(left)}后到点。"
            elif alarm.get("state") == "due":
                msg += "另外还有提醒已到点。"
            elif alarm.get("state") == "fired":
                msg += "另外有一条提醒已经响过了。"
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
        age = continuity.resume_age(offer, now=now)
        msg = continuity.resume_voice_text(
            offer, timer_note=timer_note, conflict_note=conflict_note,
            now=now)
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
            "stale": bool(age.get("stale")),
            "age_bucket": age.get("bucket", "unknown"),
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
        self._similar_seen.clear()
        self._similar_steps = 0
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
        return _choice_ordinal(t)

    def _start_dish_index(self, idx: int, now: float | None = None) -> dict:
        dish = self.dishes[idx]
        self.cook = cooking.CookSession(dish, self.sinks, ledger=self.ledger)
        # now 必须穿透到 CookSession.start：dev/测试注入的时钟仿真锚点
        # 若在这里丢掉，后续 timer 的 armed_at 会对不上，过点提醒永不触发。
        out = self.cook.start(now=now)
        self.phase = "cooking"
        self._offer_idx = idx
        self.resume_offer = None
        self._similar_seen.clear()
        self._similar_steps = 0
        return {"intent": "choose", "phase": self.phase,
                "dish": cooking.dish_name(dish), **out}

    def _similar_dish(self, text: str) -> dict:
        """推荐态「换一道类似的」：只替换当前推荐位，不重拍、不进做菜。"""
        if self.phase == "cooking" and self.cook is not None:
            msg = "正在做菜，先做完或说「取消做菜」再换类似的。"
            self._emit(msg)
            return self._result("similar", msg, handled=False, reason="cooking")
        if not (self.phase == "choosing" and self.dishes):
            msg = "还没推荐菜呢——说「今天吃什么」先看看，再说换一道类似的。"
            self._emit(msg)
            return self._result("similar", msg, handled=False, reason="no_dishes")
        if self._similar_steps >= 5:
            msg = "没有更多类似的，试试「换一道」或「改食材」。"
            self._emit(msg)
            return self._result("similar", msg, exhausted=True)
        cur = self._offer_idx if 0 <= self._offer_idx < len(self.dishes) else 0
        anchor = self.dishes[cur] if isinstance(self.dishes[cur], dict) else {}
        anchor_name = cooking.dish_name(anchor) or str(anchor.get("name") or "")
        if not anchor_name:
            msg = "当前这道菜信息不完整，先说「换一道」重新看看。"
            self._emit(msg)
            return self._result("similar", msg, exhausted=True)
        prefs = self.preferences.filters()
        available = list(self._last_ingredients or self.available)
        exclude = set(self._similar_seen)
        exclude.add(anchor_name)
        for i, item in enumerate(self.dishes):
            if i != cur and isinstance(item, dict):
                nm = str(item.get("name") or "").strip()
                if nm:
                    exclude.add(nm)
        hits = self._index.similar(
            anchor_name, limit=1, exclude=exclude,
            avoid_ingredients=prefs.get("avoid_ingredients") or (),
            avoid_tags=prefs.get("avoid_tags") or (),
            available=available)
        if not hits:
            msg = "没有更多类似的，试试「换一道」或「改食材」。"
            self._emit(msg)
            return self._result("similar", msg, exhausted=True)
        hit = hits[0]
        raw = self._index.get_recipe(hit["dish"]) or {}
        dish = dict(raw)
        dish["name"] = hit["dish"]
        dish["used"] = list(hit.get("shared_ingredients") or [])
        dish["missing"] = list(hit.get("missing") or [])
        dish["similar_to"] = anchor_name
        dish["similar_score"] = hit.get("score", 0.0)
        self.dishes[cur] = dish
        self._offer_idx = cur
        self._similar_seen.add(anchor_name)
        self._similar_seen.add(hit["dish"])
        self._similar_steps += 1
        shared_txt = "、".join(hit.get("shared_ingredients") or [])
        missing = list(hit.get("missing") or [])
        needs = list(dish.get("needs") or [])
        if available:
            if not missing and needs:
                avail_note = f"，现有食材能直接做，{len(needs)}/{len(needs)}样都有"
            else:
                avail_note = f"，还差{'、'.join(missing[:3])}"
        else:
            avail_note = ""
        msg = (f"好，换成{hit['dish']}。和{anchor_name}共有{shared_txt}"
               f"{avail_note}。说「开始」或报菜名就开做。")
        self._emit(msg)
        return self._result("similar", msg, dish=hit["dish"], anchor=anchor_name,
                            shared=list(hit.get("shared_ingredients") or []),
                            score=hit.get("score", 0.0),
                            dishes=self.dishes)

    def _substitute_hint(self, text: str, target: str) -> dict:
        """食材替代提示：纯建议，不改食材池、不改菜谱步骤、不进做菜状态。"""
        prefs = self.preferences.filters()
        rows = self._index.substitutes(
            target, limit=2,
            avoid_ingredients=prefs.get("avoid_ingredients") or ())
        msg = format_substitute_reply(target, rows)
        self._emit(msg)
        return self._result("substitute_hint", msg, target=target,
                            candidates=rows)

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
        names = [cooking.dish_name(d) for d in self.dishes]
        choice = classify_recipe_choice(text, names) if self.dishes else None
        if choice is None:
            msg = "没听清做哪道——说「第一个」或直接报菜名。"
            self._emit(msg)
            return self._result("choose", msg)
        action, arg = choice
        if action == "choose":
            if arg is not None and 0 <= arg < len(self.dishes):
                return self._start_dish_index(arg, now=now)
            msg = f"只有 {len(self.dishes)} 道菜，说第1到第{len(self.dishes)}个。"
            self._emit(msg)
            return self._result("choose", msg)
        if action == "start":
            idx = self._offer_idx if 0 <= self._offer_idx < len(self.dishes) else cur
            return self._start_dish_index(idx, now=now)
        if action == "reject":
            rejected = None
            if arg is not None and 0 <= arg < len(self.dishes):
                rejected = cooking.dish_name(self.dishes[arg])
            msg = (f"好，不做{rejected}——说别的菜名或「换一道」。"
                   if rejected else "好，先不选——说别的菜名或「换一道」。")
            self._emit(msg)
            return self._result("choose", msg)
        if action == "similar":
            return self._similar_dish(text)
        if action == "change":
            self._offer_idx = (self._offer_idx + 1) % len(self.dishes)
            self._similar_seen.clear()
            self._similar_steps = 0
            dish = self.dishes[self._offer_idx]
            msg = f"那看看{cooking.dish_name(dish)}，做这道吗？"
            self._emit(msg)
            return self._result("choose", msg, dish=cooking.dish_name(dish))
        names_txt = "、".join(names[:self.top_k])
        msg = f"可以做{names_txt}。说第几个或菜名，我直接开始。"
        self._emit(msg)
        return self._result("choose", msg, dishes=self.dishes)

    def handle(self, text: str, now: float | None = None, *,
               ambient: bool = False) -> dict:
        """吃一句 ASR 文本，返回本轮结果；sinks 已播报 voice。

        ambient=True 表示常驻监听来源：未知/空文本沉默（不播报「没听懂」），
        CookSession 走 strict 整句命令匹配；显式唤醒可解除限制。
        """
        if ambient:
            _woke, _rest = voice_attention.strip_wake_word(text)
            if _woke:
                if not _rest.strip(" ，,。.!！?？"):
                    return {"intent": "wake", "phase": self.phase,
                            "handled": True, "voice": "", "raw": str(text)}
                text = _rest
                ambient = False
        intent = classify_intent(text)
        if intent == "safety":
            # 交回主流程；不在这里改安全状态机、不动当前会话。
            return {"intent": "safety", "phase": self.phase, "handled": False,
                    "voice": "", "raw": str(text)}
        if ambient and intent in ("unknown", "empty"):
            return {"intent": intent, "phase": self.phase, "handled": True,
                    "voice": "", "ignored": True, "raw": str(text)}
        if interaction.is_stop_request(text):
            # 用户明确叫停：只给屏幕视觉反馈，不再继续播报语音
            msg = "好，后面的先不播了。"
            try:
                self.sinks.get("screen", lambda m: None)(msg)
            except Exception:  # noqa: BLE001 — 外设异常不中断编排
                pass
            return {**self._result("stop", "", handled=True), "screen": msg}
        # 第八/九轮：计时暂停/恢复/加时只在做菜中有意义；未开做时诚实说明，不误动旧语义
        _ext_req = interaction.is_timer_extend_request(text)
        if (interaction.is_timer_pause_request(text)
                or interaction.is_timer_resume_request(text)
                or _ext_req):
            if not (self.phase == "cooking" and self.cook is not None):
                is_pause = interaction.is_timer_pause_request(text)
                is_resume = interaction.is_timer_resume_request(text)
                if is_pause:
                    msg = "现在没有正在做的菜，没有可暂停的计时。"
                    tcmd = "pause"
                elif is_resume:
                    msg = "现在没有正在做的菜，也没有暂停中的计时。"
                    tcmd = "resume"
                else:
                    msg = "现在没有正在做的菜，也没有可加时的计时。"
                    tcmd = "extend"
                self._emit(msg)
                return self._result(
                    "cook_cmd", msg, handled=True, reason="not_cooking",
                    timer_cmd=tcmd)
        if interaction.is_recap_request(text):
            msg = interaction.recap_reply(self.ledger.last())
            self._emit(msg, record=False)
            return self._result("recap", msg)
        # P1 关系索引：显式相似换菜 / 替代提示，先于普通换菜、偏好与续做口令
        if is_similar_dish_command(text):
            return self._similar_dish(text)
        _sub_target = parse_substitute_request(text)
        if _sub_target:
            return self._substitute_hint(text, _sub_target)
        # SOTA 第六轮：跨重启续做 / 进度查询 / 从头开始 / 丢弃续做提议
        cooking_now = self.phase == "cooking" and self.cook is not None
        if continuity.is_resume_status_query(text):
            if cooking_now:
                msg = self._cooking_progress_text(now=now)
            elif self.resume_offer is not None:
                msg = continuity.resume_offer_text(
                    self.resume_offer, now=now)
            else:
                msg = "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
            self._emit(msg)
            age = (continuity.resume_age(self.resume_offer, now=now)
                   if self.resume_offer is not None else None)
            return self._result("resume_status", msg,
                                has_offer=bool(self.resume_offer),
                                stale=bool((age or {}).get("stale")),
                                age_bucket=(age or {}).get("bucket", ""))
        if continuity.is_resume_dismiss_request(text):
            if cooking_now:
                msg = "正在做菜；要停就说「结束烹饪模式」，我不擅自把进度丢掉。"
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
            # 烹饪中有计时/提醒时，裸「取消」优先取消计时，不直接退出做菜；
            # 没有计时/提醒才保持旧语义（退出烹饪）。
            if (self.phase == "cooking" and self.cook is not None
                    and _normalize(text) == "取消"):
                _view = self.cook.timer_view(now=now)
                _alarm = (self.cook.alarm_view(now=now)
                          if hasattr(self.cook, "alarm_view") else None)
                if _view is not None or _alarm is not None:
                    out = self.cook.handle(
                        text, now=now, allow_unknown_repair=not ambient,
                        strict=ambient)
                    return {"intent": "cook_cmd", "phase": self.phase, **out}
            self.phase = "idle"
            self.dishes = []
            self.cook = None
            self._offer_idx = 0
            self._similar_seen.clear()
            self._similar_steps = 0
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
            if self.phase == "cooking" and self.cook is not None:
                # 做菜中被「今天吃什么 / 今晚吃什么 / 开始做菜」打断：只报当前进度，不重置在做的菜
                msg = self._cooking_progress_text(now=now)
                self._emit(msg)
                return self._result("cook_start", msg,
                                    dish=cooking.dish_name(self.cook.dish))
            if self.phase == "choosing" and self.dishes:
                names = [cooking.dish_name(d) for d in self.dishes]
                choice = classify_recipe_choice(text, names)
                if choice and choice[0] == "start":
                    idx = (self._offer_idx if 0 <= self._offer_idx < len(self.dishes)
                           else 0)
                    return self._start_dish_index(idx, now=now)
            return self._start()
        if intent == "choose":
            if self.phase == "choosing":
                return self._choose(text, now=now)
            if (self.phase == "cooking" and self.dishes
                    and is_change_dish_command(text)):
                # 与 UI next_dish 对齐：做菜中换一道 → 终止当前菜，回到选菜态
                self.cook = None
                self.phase = "choosing"
                return self._choose(text, now=now)
            msg = "还没推荐菜呢——说「今天吃什么」看看。"
            self._emit(msg)
            return self._result("choose", msg)
        if intent == "cook_cmd":
            if self.phase == "cooking" and self.cook is not None:
                out = self.cook.handle(text, now=now,
                                       allow_unknown_repair=not ambient,
                                       strict=ambient)
                if out.get("done"):
                    self.phase = "idle"
                    self.cook = None
                return {"intent": "cook_cmd", "phase": self.phase, **out}
            if self.phase == "choosing" and self.dishes:
                names = [cooking.dish_name(d) for d in self.dishes]
                choice = classify_recipe_choice(text, names)
                if choice and choice[0] in ("start", "choose"):
                    return self._choose(text, now=now)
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
