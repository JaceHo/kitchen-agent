#!/usr/bin/env python3
"""技能二「灶台私厨」。

对外技能名统一为「灶台私厨」；用户口语「今晚吃什么 / 今天吃什么 / 吃什么」
保留为语音别名，由 `voice_flow` 统一识别，不作为产品/技能名对外使用。

架构（被真机探针实测逼出来的正确分工，见 docs/EVAL.md）：
- 眼睛：MiniCPM-V 只做一件事——看台面/冰箱，输出受约束的中文 JSON；
- 大脑：本地菜谱模板库做确定性检索（大模型不自由发挥步骤）；
- 嘴+手：分步语音 + 屏幕步骤卡 + 计时提醒；顺序多轮追问已真板实测，生成中打断未支持。

纯函数 + 可注入 sink：本地用 stub，板上把 sink 换成 CPM Harness 工具调用。
"""
from __future__ import annotations

import functools
import json
import math
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from . import culinary_tips, interaction, recipe_qa, settings, social, voice_attention
from .camera import image_data_url

DEFAULT_API = "http://127.0.0.1:8081/v1/chat/completions"
DEFAULT_MODEL = "MiniCPM-V-4_7-1B-Q4_K_M.gguf"

# 背景污染防护（2026-12-20 真机：摄像头拍到旁边显示器，MiniCPM-V 把
# 「何岩峙/newtrend/aiserv」三个桌面图标当成食材吐出）。两段提示都加同一句
# 负向约束，只认真实摆放的食材；模型侧是第一道，代码侧白名单是第二道兜底。
_PROMPT_NO_SCREEN = (
    "忽略屏幕、显示器、文字、图标、标签和包装字样，只认画面里真实摆放的食材；"
    "屏幕/图片里的食物、桌面物品、盒子、纸巾、电线、设备都不算食材；"
    "不确定的不列；没有真实食材时返回空数组 []，不要猜、不要凑数。"
)
PROMPT_RECOGNIZE = (
    "你是厨房食材识别模块。看图只列出画面里真实摆放、"
    "清晰可见的食材（中文常用名）。" + _PROMPT_NO_SCREEN
    + '只输出 JSON：{"ingredients":["..."],"notes":""}'
)

# 重试姿态：实测长提示+高温下模型会陷入长推理、内容区打满 token 不出 JSON
PROMPT_RECOGNIZE_STRICT = (
    '列出图中真实摆放的食材，' + _PROMPT_NO_SCREEN
    + '只输出 JSON：{"ingredients":["..."]}'
)

RECIPES_PATH = Path(__file__).with_name("recipes.json")

# 传播叙事常量：一顿家常菜 vs 外卖的账（演示口径，非精确财务）
SAVING_NOTE = "在家做这顿，预计比点外卖省 15～25 元。"


def load_recipes() -> list[dict]:
    return json.loads(RECIPES_PATH.read_text(encoding="utf-8"))["recipes"]


def coverage_stats(recipes: list[dict] | None = None) -> dict:
    """「95% 覆盖」可复算指标：分母=常见食材池，分子=needs 并集命中数。

    underused = 池中不足 2 道菜的食材（保证任意常见食材都推得出至少两个方向）。
    """
    pool = [x for g in COMMON_INGREDIENTS.values() for x in g]
    counts = {_norm(x): 0 for x in pool}
    for r in recipes if recipes is not None else load_recipes():
        for n in {_norm(x) for x in r["needs"]}:
            if n in counts:
                counts[n] += 1
    covered = sum(1 for c in counts.values() if c > 0)
    return {
        "pool": len(pool),
        "covered": covered,
        "ratio": round(covered / len(pool), 3) if pool else 0.0,
        "target": COVERAGE_TARGET,
        "pass": covered / len(pool) >= COVERAGE_TARGET and all(
            c >= 2 for c in counts.values()) if pool else False,
        "underused": sorted([k for k, c in counts.items() if c < 2]),
    }


def _json_dict_candidates(text: str) -> list[dict]:
    """扫描文本里所有可严格解码的 JSON 对象（探针 M2）。"""
    dec = json.JSONDecoder()
    out: list[dict] = []
    i = 0
    while True:
        j = text.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(text, j)
        except json.JSONDecodeError:
            i = j + 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        i = max(end, j + 1)
    return out


def parse_json_loose(text: str) -> dict | None:
    """容错解析模型输出（实测小模型会漏右引号/尾逗号/多解释）。"""
    text = "" if text is None else str(text)
    m = re.search(r"\{.*\}", text, re.S)
    raw = m.group(0) if m else ""
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        # 修复①：键缺右引号  "dishes:[  ->  "dishes":[
        fixed = re.sub(r'"(\w+)\s*:\s*(?!")', r'"\1":', raw)
        # 修复②：尾逗号
        fixed = re.sub(r",\s*([}\]])", r"\1", fixed)
        try:
            obj = json.loads(fixed)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    # 探针 M2：模型先复述 schema 再给答案（两段 JSON 夹说明文字），贪婪匹配
    # 整段非法。扫描所有严格 JSON 对象，优先最后一个含期望键的（答案在后）。
    cands = _json_dict_candidates(text)
    if not cands:
        return None
    wanted = ("ingredients", "dishes")
    picked = [o for o in cands if any(k in o for k in wanted)]
    return picked[-1] if picked else cands[-1]


def _ask_vision(path: str, prompt: str, api: str, model: str,
                max_tokens: int, temperature: float, timeout: int) -> str:
    try:
        data_url = image_data_url(path)  # 红线：送模型前压到 max_side≤800（mimic 覆盖）
    except Exception as e:
        # 补拍文件被删/坏图：图像预处理异常与网络失败同口径返回空，交上层重试/解析失败
        print(f"[kitchen] 视觉请求失败：{type(e).__name__}: {e}", file=sys.stderr)
        return ""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": prompt},
        ]}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    endpoint = settings.chat_completions_url(api)
    req = urllib.request.Request(
        endpoint, data=json.dumps(body).encode(),
        headers=settings.api_headers(endpoint))
    # 网络层异常按「无结果」处理（2026-12-18 探针 D3：黑洞端点曾把 HTTPError
    # 直接穿透到调用方；两段重试只覆盖坏 JSON，不吞连接失败）
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.load(resp)
        # 探针 M3：网关 HTTP 200 错体（error 对象/空 choices/message:null）
        # → 按「无结果」返回 ""，触发 recognize 的严格重试/解析失败兜底
        try:
            content = out["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise ValueError(f"响应结构异常（{type(e).__name__}）") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"[kitchen] 视觉请求失败：{type(e).__name__}: {e}", file=sys.stderr)
        return ""
    if not isinstance(content, str) or not content.strip():
        return ""
    return content


def recognize_ingredients(
    path: str,
    api: str | None = None,
    model: str | None = None,
    prompt: str = PROMPT_RECOGNIZE,
    timeout: int = 300,
) -> dict:
    """看一帧台面 -> {"ingredients": [...], "notes": "..."}。

    两段姿态：默认失败（空内容/坏 JSON）后换严格短提示+低温重试一次。
    实测证据见 docs/EVAL.md。
    """
    api = api or settings.model_endpoint(DEFAULT_API)
    model = model or settings.get("model.model", DEFAULT_MODEL)
    attempts = [(prompt, 0.0, 900), (PROMPT_RECOGNIZE_STRICT, 0.0, 400)]
    last_raw = ""
    for p, temp, mt in attempts:
        text = _ask_vision(path, p, api, model, mt, temp, timeout)
        if text:
            d = parse_json_loose(text)
            # 探针 I2：合法 JSON 但不含 ingredients 字段（如 {"foo":1}）旧实现
            # 当「0 食材成功」直接返回，既不走严格重试，盘点 failed 账也记 0。
            if (isinstance(d, dict) and "ingredients" in d
                    and isinstance(d.get("ingredients"), (list, str))):
                items = d.get("ingredients")
                if isinstance(items, str):
                    items = [items]
                # 内层类型漂移（探针 O1）：null/数字/字典不能变「None」「3」这种假食材；
                # 非列表（null/5）不能让迭代崩掉——一律按空列表兜底
                clean = [str(x).strip() for x in items
                         if isinstance(x, (str, int, float))
                         and not isinstance(x, bool) and str(x).strip()]
                # 单点收口：所有调用方（板端 UI / 语音 / 评测）都过白名单，
                # 非食材串（显示器图标/桌面文字）不进库存、不进推荐、不进 UI。
                clean = _known_ingredients(clean)
                # 输出统一为中文标准名（4.7-1B 会吐 tomatoes/煎蛋 等别名；
                # 推荐匹配本就按 _norm 归一，这里让板端 UI/评测也直接看到标准名）。
                canonical: list[str] = []
                for x in clean:
                    n = _norm(x)
                    if n and n not in canonical:
                        canonical.append(n)
                clean = canonical
                if clean or not items:
                    return {"ingredients": clean,
                            "notes": str(d.get("notes", ""))}
                # 4.7-1B 实测：首答带「土豆块/煎蛋」等修饰会被白名单整项过滤；
                # 此时不能假装“0 食材成功”，走严格短提示重试一次。
            last_raw = text[:200]
    return {"ingredients": [], "notes": "解析失败", "_raw": last_raw}


def _safe_int(raw, default: int) -> int:
    """脏数值配置归一：inf/NaN/不可解析值回落到默认，不让入口崩掉。"""
    if isinstance(raw, bool):
        return int(raw)
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_items(raw) -> list:
    """把单个字符串/list/tuple/set 归一成条目列表；其他脏容器按空处理。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple, set)):
        return list(raw)
    return []


def normalize_ingredient(raw) -> str:
    """公开的食材归一化入口（复用 _norm 单一真源：去空白+小写+别名）。"""
    return _norm(raw)


def known_ingredients(recipes: list[dict] | None = None) -> set[str]:
    """忌口解析可识别的食材词表（常见食材白名单 + 菜谱 needs + 常用香料）。"""
    names = set(_ingredient_whitelist())
    for r in (recipes if recipes is not None else load_recipes()):
        if not isinstance(r, dict):
            continue
        for x in recipe_needs(r):
            n = _norm(x)
            if n:
                names.add(n)
    names.update({"葱", "小葱", "香菜", "辣椒", "蒜", "姜"})
    return names


def recipe_needs(r: dict) -> list[str]:
    """菜谱完整主料 = 常见池 needs + 池外补充 extra_needs（去重、保序）。

    needs 保持 ⊆ COMMON_INGREDIENTS 的旧契约（营养估算/关系索引/覆盖率口径
    都按 82 样常见食材算）；鱿鱼/鸡爪/粉丝等池外主料放 extra_needs，推荐、
    缺料、UI 一起读这里，避免再出现「辣炒鱿鱼只需要洋葱」的假满分。
    """
    out: list[str] = []
    for x in list(r.get("needs") or []) + list(r.get("extra_needs") or []):
        if x is None:
            continue
        sx = str(x).strip()
        if sx and sx not in out:
            out.append(sx)
    return out


def _recommend_avoid_ingredients(avoid_ingredients) -> list[str]:
    out: list[str] = []
    for item in _as_items(avoid_ingredients):
        if item is None:
            continue
        n = _norm(item)
        if n and n not in out:
            out.append(n)
    return out


# 菜名/显式主料识别用的同义写法（只用于判断「这道菜是不是以它为主角」，
# 不用于 needs 校验；needs 校验用下面更严格的 _INGREDIENT_EVIDENCE_TERMS）。
def _surface(s) -> str:
    """仅去空白+小写，不做别名归一化；保留菜名/步骤里真实出现的写法。"""
    return str(s).strip().lower() if s is not None else ""


_INGREDIENT_TITLE_MENTIONS = {
    "鸡蛋": ("蛋",),
    "猪里脊": ("里脊", "肉丝", "肉片", "肉丁", "肉末", "肉"),
    "猪肉末": ("肉末", "肉馅", "肉"),
    "五花肉": ("五花肉", "回锅肉", "红烧肉", "肉"),
    "前腿肉": ("前腿肉", "梅花肉", "肉"),
    "牛肉": ("牛肉", "牛"),
    "牛腩": ("牛腩", "牛"),
    "鸡肉": ("鸡肉", "鸡"),
    "鸡腿": ("鸡腿", "鸡"),
    "鸡翅": ("鸡翅", "鸡"),
    "鸡胸肉": ("鸡胸肉", "鸡胸", "鸡丝", "鸡丁", "鸡"),
    "鸡爪": ("鸡爪", "凤爪"),
    "鸡尖": ("鸡尖", "鸡"),
    "鲫鱼": ("鲫鱼", "鱼"),
    "鲈鱼": ("鲈鱼", "鱼"),
    "带鱼": ("带鱼", "鱼"),
    "黄花鱼": ("黄花鱼", "鱼"),
    "巴沙鱼": ("巴沙鱼", "鱼"),
    "龙利鱼": ("龙利鱼", "鱼"),
    "鱼": ("鱼",),
    "虾": ("虾",),
    "虾仁": ("虾仁", "虾"),
    "虾皮": ("虾皮",),
    "青菜": ("青菜", "时蔬", "菜心"),
    "土豆": ("土豆", "马铃薯"),
    "西红柿": ("西红柿", "番茄"),
    "青椒": ("青椒", "尖椒", "辣椒"),
    "尖椒": ("尖椒", "青椒", "辣椒"),
    "莲藕": ("莲藕", "藕"),
    "芋头": ("芋头", "香芋"),
    "粉丝": ("粉丝",),
    "粉条": ("粉条",),
    "菜心": ("菜心",),
    "花生": ("花生", "花生米", "花生碎"),
    "米饭": ("米饭", "炒饭", "饭"),
    "面条": ("面条", "拌面", "炒面", "焖面", "面"),
    "馒头": ("馒头", "馍"),
    "包菜": ("包菜", "卷心菜"),
    "四季豆": ("四季豆", "豆角"),
    "豆角": ("豆角", "四季豆"),
    "木耳": ("木耳", "黑木耳"),
    "银耳": ("银耳", "白木耳"),
    "红枣": ("红枣", "枣"),
    "雪梨": ("雪梨", "梨"),
    "蛤蜊": ("蛤蜊", "花蛤"),
    "花蛤": ("花蛤", "蛤蜊"),
    "蒜苗": ("蒜苗",),
    "鱿鱼": ("鱿鱼",),
    "玉米": ("玉米",),
}

# 数据真实性校验用的食材证据词：食材必须在菜名或步骤里能被核对到，
# 且先屏蔽「玉米淀粉 / 花生油 / 水淀粉」等复合词，防止假阳性。
_INGREDIENT_EVIDENCE_TERMS = {
    "鸡蛋": ("鸡蛋", "蛋液", "蛋花", "蛋清", "蛋黄", "炒蛋", "煎蛋", "蒸蛋", "蛋"),
    "猪里脊": ("猪里脊", "里脊", "猪肉", "肉丝", "肉片", "肉段", "肉丁"),
    "猪肉末": ("猪肉末", "肉末", "肉馅", "肉糜", "猪肉"),
    "五花肉": ("五花肉", "五花肉块", "猪肉"),
    "前腿肉": ("前腿肉", "梅花肉", "猪肉", "肉片", "肉丝", "肉块", "瘦肉", "肥肉"),
    "牛肉": ("牛肉", "牛里脊", "牛腩", "牛"),
    "牛腩": ("牛腩", "牛肉"),
    "鸡肉": ("鸡肉", "鸡块", "鸡丁", "草鸡", "鸡"),
    "鸡腿": ("鸡腿", "鸡腿肉", "鸡块", "鸡"),
    "鸡翅": ("鸡翅", "鸡翅中", "鸡翅根"),
    "鸡胸肉": ("鸡胸肉", "鸡胸", "鸡丁", "鸡肉", "鸡丝"),
    "鸡爪": ("鸡爪", "凤爪"),
    "鸡尖": ("鸡尖", "鸡翅尖"),
    "鲫鱼": ("鲫鱼", "鱼"),
    "鲈鱼": ("鲈鱼", "鱼"),
    "带鱼": ("带鱼", "鱼"),
    "黄花鱼": ("黄花鱼", "鱼"),
    "巴沙鱼": ("巴沙鱼", "鱼"),
    "龙利鱼": ("龙利鱼", "鱼"),
    "鱼": ("鱼",),
    "虾": ("虾", "虾仁"),
    "虾仁": ("虾仁", "虾"),
    "虾皮": ("虾皮", "虾米"),
    "青菜": ("青菜", "菜心", "时蔬", "上海青", "油菜"),
    "土豆": ("土豆", "马铃薯"),
    "西红柿": ("西红柿", "番茄"),
    "青椒": ("青椒", "尖椒", "辣椒", "青红椒"),
    "尖椒": ("尖椒", "青椒", "辣椒"),
    "莲藕": ("莲藕", "藕"),
    "芋头": ("芋头", "香芋"),
    "粉丝": ("粉丝", "粉条"),
    "粉条": ("粉条", "粉丝"),
    "菜心": ("菜心", "菜"),
    "花生": ("花生", "花生米", "花生碎"),
    "米饭": ("米饭", "剩饭", "饭"),
    "面条": ("面条", "挂面", "面"),
    "馒头": ("馒头", "馍"),
    "包菜": ("包菜", "卷心菜"),
    "四季豆": ("四季豆", "豆角"),
    "豆角": ("豆角", "四季豆"),
    "木耳": ("木耳", "黑木耳"),
    "银耳": ("银耳", "白木耳"),
    "红枣": ("红枣", "枣"),
    "雪梨": ("雪梨", "梨"),
    "蛤蜊": ("蛤蜊", "花蛤"),
    "花蛤": ("花蛤", "蛤蜊"),
    "玉米": ("玉米",),
}

_EVIDENCE_MASK_RES = (
    re.compile(r"玉米(?:淀粉|油)"),
    re.compile(r"花生油"),
    re.compile(r"水淀粉"),
)


def _evidence_text(r: dict) -> str:
    text = (str(r.get("name") or "") + " " + " ".join(
        str(x) for x in (r.get("steps") or []))).lower()
    for pat in _EVIDENCE_MASK_RES:
        text = pat.sub("", text)
    return text


def recipe_evidence_terms(ingredient: str) -> set[str]:
    """菜名/步骤里可核对到该食材的全部写法（标准名 + 别名 + 食材证据词）。"""
    n = _match_norm(ingredient)
    out = {_surface(ingredient), _surface(n)}
    out.update(_surface(x) for x in _INGREDIENT_EVIDENCE_TERMS.get(n, ()))
    for alias, target in INGREDIENT_ALIASES.items():
        if _match_norm(target) == n:
            out.add(_surface(alias))
    return {x for x in out if x}


def recipe_has_ingredient_evidence(r: dict, ingredient: str) -> bool:
    text = _evidence_text(r)
    return any(term and term in text for term in recipe_evidence_terms(ingredient))


def recipe_headline_ingredients(r: dict) -> list[str]:
    """返回菜名/主料字段明确点名的食材（用 recipe_needs 统一口径）。"""
    return [x for x in recipe_needs(r) if _recipe_headlines(r, _match_norm(x))]


# 推荐排序规则（2026-12-22 用户澄清）：
# 1) 按用户报食材的先后顺序分组：第 1 样做主料（菜名/显式主料）的菜为第 0 组，
#    第 2 样做主料的菜为第 1 组……前面组的所有菜严格高于后面组，不允许后面的菜
#    因为同时命中更多配料而跨组插队（如「胡萝卜、洋葱、鸡爪」时洋葱主菜必须全部
#    排在泡椒凤爪之前）；没有任何点名食材做主料的菜归入最后的「仅配料」组。
# 2) 组内按「识别到的食材」等权重、无序匹配：每命中用户点名的一样本事记 1 分，
#    不因食材先后顺序或主料/配料身份改变单样权重；命中样数多者优先，再看配方
#    满足率、缺料数、Jaccard、时长。
# 允许单品菜（如清炒胡萝卜丝/凉拌洋葱）合法竞争。


def _ingredient_variants(norm_ing: str) -> set[str]:
    """标准名 + 所有指向它的一级别名 + 菜名同义写法，用于主料判定。"""
    out = {_surface(norm_ing)}
    for alias, target in INGREDIENT_ALIASES.items():
        if _match_norm(target) == norm_ing:
            out.add(_surface(alias))
    out.update(_surface(x) for x in _INGREDIENT_TITLE_MENTIONS.get(norm_ing, ()))
    return {x for x in out if x}


def _recipe_headlines(r: dict, norm_ing: str) -> bool:
    """食材是否出现在菜名或显式主料字段（主料/招牌，而不是隐藏配料）。"""
    variants = _ingredient_variants(norm_ing)
    name = str(r.get("name") or "").lower()
    if any(v and v in name for v in variants):
        return True
    raw_primary = r.get("primary_ingredients") or r.get("main_ingredients") or []
    if isinstance(raw_primary, str):
        raw_primary = [raw_primary]
    if isinstance(raw_primary, (list, tuple, set)):
        return any(_match_norm(x) == norm_ing for x in raw_primary)
    return False


def recommend(
    available: list[str],
    avoid_tags: tuple[str, ...] = (),
    top_k: int = 2,
    recipes: list[dict] | None = None,
    max_sim: float = 0.6,
    avoid_ingredients: tuple[str, ...] = (),
) -> list[dict]:
    """按食材交集对菜谱库排序，返回 top_k 推荐（含缺失说明）。

    多样性（2026-12-18 用户问题「这种撞车咋办」）：同一个食材组合只推一次。
    needs 的 Jaccard 相似度 > max_sim 视为撞车（如「西红柿炒鸡蛋」vs
    「番茄炒蛋」），跳过后者换下一候选，保证 top2 不是同一盘菜的两个名字。

    忌口：avoid_tags 按菜谱 tags 过滤；avoid_ingredients 按菜名/needs/步骤文本
    做保守过滤（菜谱没标注的隐藏调料不做推断，只保证不推明显含该食材的菜）。
    """
    top_k = _safe_int(top_k, 2)
    if top_k <= 0:                      # 探针 L5：top_k=0 旧实现仍吐第一道
        return []
    # 忌口标签先按单一真源的别名归一（探针 L5：「别做家常菜」= 家常）
    avoid_raw = _as_items(avoid_tags)
    avoid = set()
    for t in avoid_raw:
        if t is None:
            continue
        label = str(t).strip()
        if label:
            avoid.add(TAG_ALIASES.get(label, label))
    avoid_ings = _recommend_avoid_ingredients(avoid_ingredients)
    available = _as_items(available)         # 单值不拆字；脏容器按空库存
    have = {_match_norm(x) for x in available}
    query_terms: list[str] = []
    seen_query: set[str] = set()
    for x in available:
        qn = _match_norm(x)
        if qn and qn not in seen_query:
            seen_query.add(qn)
            query_terms.append(qn)
    scored = []
    for r in recipes if recipes is not None else load_recipes():
        if any(t in r.get("tags", []) for t in avoid):
            continue
        if avoid_ings:
            hay_parts = [str(r.get("name", ""))]
            hay_parts.extend(str(x) for x in (r.get("needs") or []))
            hay_parts.extend(str(x) for x in (r.get("steps") or []))
            hay = " ".join(p.lower() for p in hay_parts)
            if any(t in hay for t in avoid_ings):
                continue
        all_needs = recipe_needs(r)
        needs = [_match_norm(x) for x in all_needs]
        if not needs:
            continue
        hit = [x for x in needs if x in have]
        missing = [orig for orig in all_needs if _match_norm(orig) not in have]
        score = len(hit) / len(needs)
        if not (score == 1.0 or (score >= 0.5 and missing)):
            continue
        union = have | set(needs)
        matched = [orig for orig in all_needs if _match_norm(orig) in have]
        # 分组：找最早出现在用户点名单里的「主料命中」，前面组严格优先。
        # 菜名/显式主料都不命中任一点名食材的菜，归入最后的仅配料组。
        headline_used: list[str] = []
        priority_group = len(query_terms)
        for idx, qn in enumerate(query_terms):
            if qn in needs and _recipe_headlines(r, qn):
                headline_used.append(qn)
                if priority_group == len(query_terms):
                    priority_group = idx
        # 识别到的食材匹配：等权重、无序。每命中一样记 1 分（不按输入顺序
        # 或主/配角色加权），命中样数仅在本组内比较，不能跨组插队。
        recognized_matches = len(hit)
        relevance = round(recognized_matches / len(query_terms), 3) if query_terms else 0.0
        scored.append({
            "name": r["name"], "score": round(score, 2), "used": matched,
            "jacc": round(len(hit) / len(union), 3) if union else 0.0,
            "missing": missing, "mins": r.get("mins", 15),
            "tags": r.get("tags", []), "steps": r.get("steps", []),
            "timers": r.get("timers", []), "needs": list(all_needs),
            "needs_raw": needs,
            "relevance": relevance,
            "recognized_matches": recognized_matches,
            "priority_group": priority_group,
            "headline_used": headline_used,
        })
    # 排序：用户食材顺序分组（前组全部严格高于后组）→ 组内等权重无序
    # 识别命中数 → 配方满足率 → 缺料更少 → Jaccard → 时长。
    # score 仍保留原「菜谱需求满足率」口径供 UI/测试读取。
    scored.sort(key=lambda s: (s["priority_group"], -s["recognized_matches"],
                               -s["score"], len(s["missing"]), -s["jacc"],
                               s["mins"], s["name"]))
    out = []
    for s in scored:
        if all(_jaccard(s["needs_raw"], o["needs_raw"]) <= max_sim for o in out):
            out.append(s)
        if len(out) >= top_k:
            break
    for s in out:
        s.pop("needs_raw", None)
        s.pop("jacc", None)
    return out

def _jaccard(a: list[str], b: list[str]) -> float:
    A, B = {_match_norm(x) for x in a}, {_match_norm(x) for x in b}
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


# 常见叫法 → 词库标准名（2026-12-18 刁钻探针 A 暴露：VLM/用户说「番茄/马铃薯/苞米」
# 而库里是「西红柿/土豆/玉米」，不归一就少推甚至零推）。保守列高频低歧义项。
INGREDIENT_ALIASES = {
    "番茄": "西红柿", "洋柿子": "西红柿",
    "马铃薯": "土豆", "山药蛋": "土豆",
    "苞米": "玉米", "苞谷": "玉米",
    "鸡胸": "鸡胸肉",
# 英文叫法（2026-12-18 探针 S5：VLM 实测会吐出 bread/tomatoes/olive oil
# 等英文条目，不归一就整批漏推；只加低歧义主材，pantry 料不入）
"tomato": "西红柿", "tomatoes": "西红柿",
"egg": "鸡蛋", "eggs": "鸡蛋",
"potato": "土豆", "potatoes": "土豆",
"carrot": "胡萝卜", "carrots": "胡萝卜",
"onion": "洋葱", "onions": "洋葱", "beef": "牛肉", "chicken": "鸡肉",
"shrimp": "虾", "tofu": "豆腐", "rice": "米饭",
# 4.7-1B 实测会吐「煎蛋/荷包蛋」等做法名：归一到鸡蛋，避免白名单整项丢弃
"煎蛋": "鸡蛋", "荷包蛋": "鸡蛋", "炒蛋": "鸡蛋", "蒸蛋": "鸡蛋",
    # 常见别名：同一食材的菜场/口语叫法，避免「青椒/尖椒」「鸡爪/凤爪」互相漏配
    "凤爪": "鸡爪", "鸡脯肉": "鸡胸肉",
    "花蛤": "蛤蜊", "梅花肉": "前腿肉", "卷心菜": "包菜",
    "菜心": "青菜", "鱼": "鲫鱼",
}

# 常见食材池之外、菜谱正文/菜名里真实出现的主料（不进覆盖率分母，但可进 needs 与识别白名单）。
# 背景：旧 needs 只认 COMMON_INGREDIENTS，导致「辣炒鱿鱼」丢了鱿鱼、「泡椒凤爪」丢了鸡爪，
# 短 needs 反而拿满分排到第一，用户只看到洋葱、看不到自己的胡萝卜/主料（2026-12-22）。
EXTRA_RECIPE_INGREDIENTS = [
    "鱿鱼", "鸡爪", "粉丝", "粉条", "腐乳", "虾皮", "海米", "雪梨", "枇杷",
    "苦菊", "四季豆", "芦笋", "咸蛋黄", "蒜苗", "菜心", "鸡尖", "皮蛋",
    "面粉", "肉馅", "柠檬", "香椿", "酒酿", "鱼", "牛奶",
]


def _norm(s: str) -> str:
    """归一化：去空白 + 小写 + 别名到标准名（全链路复用）。"""
    if s is None:                       # 脏条目（探针 O1）：不当成「none」食材
        return ""
    n = str(s).strip().lower()
    return INGREDIENT_ALIASES.get(n, n)


# 只用于「库存 vs 菜谱」匹配的等价词（不改写全局 _norm，避免把常见食材池
# 的 82 样口径折叠成 81 样、破坏覆盖率读数）。
_MATCH_EQUIV = {"尖椒": "青椒"}


def _match_norm(s: str) -> str:
    n = _norm(s)
    return _MATCH_EQUIV.get(n, n)


# ── 决策时序：先盘点，后推荐，再拿菜 ─────────────────────────────
# 关键设计红线：推荐必须发生在用户拿菜之前，否则就是马后炮
# （用户已按自己想法取菜 → agent 只能附和，决策不在环路里）。
# 盘点两通道：① 固定机位抓拍台面可见食材；② 全双工语音问盲区
# （冰箱/橱柜内部不在视场，靠 MiniCPM-o 对话补足，代价敏感）。

# 盘点策略：主材优先（决定「吃哪个方向的菜」），配菜次之，主食最后。
# 不需要穷举库存——命中任一道 100% 即闭环。
STAPLE_GROUPS = [
    ("主材", ["五花肉", "猪里脊", "牛肉", "鸡肉", "鸡翅", "排骨",
              "鸡蛋", "豆腐"]),
    ("配菜", ["西红柿", "土豆", "青椒", "胡萝卜", "洋葱", "青菜",
              "黄瓜", "韭菜", "蒜薹", "豆角", "木耳", "紫菜", "小葱", "花生"]),
    ("主食", ["米饭"]),
]

# ── 「95% 覆盖」的可复算定义（2026-12-18）──────────────────────────
# 分母 = 中国家庭常见菜用食材池（下面 COMMON_INGREDIENTS 全体，约 60 样）；
# 分子 = 被 recipes.json 的 needs 并集覆盖到的样数。
# pantry = 家家常备调味料（葱姜蒜辣椒等），默认有，不进 needs、不计覆盖。
COMMON_INGREDIENTS = {
    "猪肉": ["五花肉", "猪里脊", "排骨", "前腿肉", "猪肝", "猪肉末"],
    "牛羊": ["牛肉", "牛腩", "羊肉"],
    "禽蛋": ["鸡肉", "鸡胸肉", "鸡翅", "鸡腿", "鸡蛋", "鸭蛋"],
    "水产": ["鲫鱼", "鲈鱼", "带鱼", "黄花鱼", "巴沙鱼", "龙利鱼", "虾", "虾仁", "蛤蜊"],
    "豆制品": ["豆腐", "豆干", "香干", "千张", "腐竹"],
    "叶菜": ["青菜", "菠菜", "生菜", "油麦菜", "白菜", "娃娃菜", "空心菜", "芹菜",
             "包菜", "韭菜"],
    "瓜果": ["西红柿", "黄瓜", "茄子", "青椒", "尖椒", "苦瓜", "冬瓜", "南瓜",
             "西葫芦", "丝瓜", "萝卜", "莴笋", "秋葵", "玉米"],
    "根茎": ["土豆", "胡萝卜", "洋葱", "莲藕", "山药", "芋头"],
    "豆角": ["豆角", "豇豆", "荷兰豆", "豆芽", "蒜薹"],
    "菌菇": ["香菇", "金针菇", "平菇", "口蘑", "杏鲍菇", "木耳", "银耳"],
    "海藻": ["紫菜", "海带"],
    "干货果": ["花生", "核桃", "红枣", "枸杞"],
    "主食": ["米饭", "面条", "馒头", "年糕", "米线"],
}
PANTRY = ["小葱", "大蒜", "生姜", "干辣椒", "花椒", "八角", "桂皮",
          "生抽", "老抽", "料酒", "醋", "糖", "盐", "淀粉", "蚝油", "香油"]


def _ingredient_whitelist() -> set[str]:
    """可推荐食材白名单（真源=COMMON_INGREDIENTS + PANTRY + 别名原词）。

    2026-12-20 真机反馈：MiniCPM-V 把摄像头里旁边显示器的桌面图标
    「何岩峙/newtrend/aiserv」当成食材，UI 直接显示成「食材：何岩峙…」。
    这是模型侧背景污染，代码侧用白名单兜底：非食材串一律丢弃，不进库存、
    不进推荐、不进「看到：…」提示。别名原词（番茄/马铃薯/tomato…）须一并
    纳入，否则 _norm 归一前的合法叫法会被误杀。
    """
    wl = {_norm(x) for g in COMMON_INGREDIENTS.values() for x in g}
    wl |= {_norm(x) for x in EXTRA_RECIPE_INGREDIENTS}
    wl |= {_norm(x) for x in PANTRY}
    wl |= {_norm(k) for k in INGREDIENT_ALIASES}   # 别名原词归一后已是标准名
    return wl


def _known_ingredients(items) -> list[str]:
    """只保留白名单内的食材（归一化后比较），非食材串直接丢弃。

    兼容模型常带的修饰：`鸡蛋（煎蛋）`→`鸡蛋`、`土豆(切块)`→`土豆`、
    `土豆块`→`土豆`、`番茄/西红柿`→取首个命中的词。
    """
    wl = _ingredient_whitelist()
    cut_suffixes = ("块", "片", "丝", "丁", "条", "末", "粒", "泥", "段", "圈", "碎")
    out: list[str] = []
    for raw in items:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if _norm(text) in wl:
            out.append(raw)
            continue
        # 去括号修饰：「鸡蛋（煎蛋）」「土豆(切块)」
        base = text.split("（", 1)[0].split("(", 1)[0].strip()
        if base and _norm(base) in wl:
            out.append(base)
            continue
        # 去刀工修饰：「土豆块」「西红柿片」「洋葱丝」→ 标准食材名
        stem = base
        for suffix in cut_suffixes:
            if stem.endswith(suffix):
                cand = stem[:-len(suffix)].strip()
                if cand and _norm(cand) in wl:
                    out.append(cand)
                    stem = ""
                break
        if not stem:
            continue
        # 并列写法：「番茄/西红柿」「葱/蒜」
        for part in text.replace("、", "/").split("/"):
            part = part.strip()
            if part and _norm(part) in wl:
                out.append(part)
                break
    return out

# 权威标签表（单一真源）：fetch_recipes 生成与 validate_recipes 校验共用，
# 防两侧白名单漂移（探针 P1 修：13 道存量标签在旧白名单外，根因即双侧各存一份）。
# 「家常菜」等一律规范为下列同义标准词。
RECIPE_TAGS = ["家常", "快", "下饭", "素", "辣", "甜", "甜酸", "汤", "炖菜",
               "蒸", "早餐", "硬菜", "川", "湘", "东北", "凉菜", "主食",
               "嫩", "鲜", "一锅出", "无刺", "素可荤"]
TAG_ALIASES = {"家常菜": "家常"}

# 单字食材的独立认定表：中文无分词下，「虾」会被「龙虾」「虾皮」误中含；
# 仅当菜名命中下列真实搭配时才认（可审计、保守）。
SINGLE_CHAR_DISHES = {"虾": ("白灼虾", "油焖大虾", "香辣小龙虾", "椒盐虾",
                             "蒜蓉虾", "白灼基围虾")}

COVERAGE_TARGET = 0.95


def _priority_pool(seen: list[str]) -> list[str]:
    """共现驱动的盘点优先级：先问「与已见食材能组成某道菜」的食材。

    实测教训：固定顺序 + 2×3 窗口下，「台面只有西红柿+鸡蛋」的最常见
    组合反而问不到鸡蛋。改为从 recipes.json 反查共现（缺什么问什么），
    没有已见线索时退化为「主材 > 配菜 > 主食」分组序。
    """
    seen_norm = {_norm(x) for x in seen}
    # 佐料（PANTRY）默认家里有，绝不进问句/提示（探针 N5：装满常见食材后
    # 问句曾漏出「家里还有小葱吗？」）
    pantry_norm = {_norm(x) for x in PANTRY}
    common_norm = {_norm(x) for g in COMMON_INGREDIENTS.values() for x in g}
    cooccur: dict[str, int] = {}
    for r in load_recipes():
        needs = [_norm(x) for x in r["needs"]]
        if any(n in seen_norm for n in needs):
            for n in needs:
                if (n not in seen_norm and n not in pantry_norm
                        and n in common_norm):
                    cooccur[n] = cooccur.get(n, 0) + 1
    front = [n for n, _ in sorted(cooccur.items(), key=lambda kv: -kv[1])]
    front_norm = set(front)
    back = [x for _, g in STAPLE_GROUPS for x in g
            if _norm(x) not in seen_norm and _norm(x) not in front_norm
            and _norm(x) not in pantry_norm]
    return front + back


def inventory_questions(seen: list[str] | None = None, max_q: int = 2,
                        per_q: int = 3) -> list[str]:
    """生成盘点问句：共现优先、挑没见过的，每问含 per_q 样，最多 max_q 问。

    实测约束：轮次越多越烦，2 问 × 3 样是家庭场景的容忍上限；
    故盘点目标定为「命中一道菜所需的最小充分集」，而非库存普查。
    脏配置守卫（探针 L5）：per_q=0 曾让 range(step=0) 直接 ValueError。
    """
    max_q = _safe_int(max_q, 2)
    if max_q < 0:
        max_q = 2
    per_q = _safe_int(per_q, 3)
    if per_q < 1:
        per_q = 3
    seen = [str(x) for x in _as_items(seen)
            if x is not None and str(x).strip()]
    pool = _priority_pool(seen)
    qs = []
    for i in range(0, min(len(pool), max_q * per_q), per_q):
        items = pool[i:i + per_q]
        if len(items) == 1:
            qs.append(f"家里还有{items[0]}吗？")
        else:
            qs.append(f"冰箱和柜子里有{'、'.join(items)}吗？")
    return qs


def merge_inventory(*lists: list[str]) -> list[str]:
    """合并视觉 + 口头库存，归一化去重（保序，同义只留标准名）。

    2026-12-18 探针 V4：VLM 中英混吐时 tomatoes+西红柿 曾是两条，问句/展示重复；
    统一到标准名后跨语言同义折叠成一条。
    """
    out: list[str] = []
    seen = set()
    for lst in lists:
        if isinstance(lst, str):
            items = [lst]                    # 单值补报：整条食材，不拆字
        elif isinstance(lst, (list, tuple, set)):
            items = lst
        else:
            items = []                       # None/dict/数字不是库存列表，忽略
        for x in items:
            n = _norm(x)
            if n and n not in seen:
                seen.add(n)
                out.append(n)
    return out


def _clean_ingredients(items) -> list[str]:
    """食材列表清洗（探针 O1/L5）：字符串按单条、非列表按空，去掉 null/容器/布尔。"""
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, list):
        return []
    return [str(x).strip() for x in items
            if isinstance(x, (str, int, float))
            and not isinstance(x, bool) and str(x).strip()]


def inventory_from_photos(paths: list[str], recognize=None, api: str | None = None,
                          model: str | None = None,
                          prompt: str = PROMPT_RECOGNIZE) -> dict:
    """多张照片批量盘点（视觉主通道）：每帧独立识别，归一化去重合并。

    设计理由（2026-12-18）：盘点不做库存普查，采集靠「拍一下」——
    固定机位只看得见台面，冰箱/橱柜内腔只有补拍才能覆盖；多帧比长对话
    盘点便宜得多（视觉是模型强项，对话是短板）。任一帧识别失败/空返回
不阻断其余帧（failed 计数上交，不伪造缺失信息）。
"""
    recognize = recognize or recognize_ingredients
    api = api or settings.model_endpoint(DEFAULT_API)
    model = model or settings.get("model.model", DEFAULT_MODEL)
    # 探针 J1：只拍一张照片的调用方常直接把路径字符串传进来；旧实现逐字符
    # 当照片路径（"fixtures/..." → 25 次识别），sources/failed 全错。
    if isinstance(paths, (str, Path)):
        paths = [str(paths)]
    elif isinstance(paths, (list, tuple, set)):
        paths = list(paths)
    elif paths is None or isinstance(paths, dict):
        paths = []
    else:
        try:
            paths = list(paths)
        except TypeError:
            paths = []
    out: list[str] = []
    failed = 0
    for p in paths:
        try:
            d = recognize(p, api=api, model=model, prompt=prompt)
        except Exception:
            failed += 1
            continue
        if not isinstance(d, dict):
            failed += 1
            continue
        # 解析失败帧也是「失败」而不是「这帧没有食材」：诚实上交 failed 账
        if str(d.get("notes", "")).strip() == "解析失败":
            failed += 1
            continue
        items = d.get("ingredients", [])
        # 备用识别器/旧适配层可能吐字符串或 None（探针 L5）：与主识别同口径清洗，
        # 不能把「西红柿」逐字拆成西/红/柿，或把 None 收成 "none" 食材
        # 第二道防护（2026-12-20 真机）：模型把背景显示器图标读成食材时，
        # 白名单在盘点入口兜底丢弃；不进库存→不进推荐→不进 UI「看到：…」。
        out = merge_inventory(out, _known_ingredients(_clean_ingredients(items)))
    return {"ingredients": out, "sources": len(paths), "failed": failed}


def _clean_servings(value, default: int = 2) -> int:
    """探针 I4/J3：份量来自语音/表单/快照，None/非数字/布尔不能崩掉开始做菜；
    非正数按 1 人份兜底（沿用 F1 口径），不可解析回默认 2 人份。
    合法 JSON 数字 1e309 会被解析成 inf，旧实现 int(inf) 抛 OverflowError。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(1, n)


def _clean_done(value) -> bool:
    """探针 I4：快照 done 的字符串 'false'/'0' 旧实现 bool('false')=True，
    恢复出来直接谎报「做好了」；按真值表解析，未知值保守 False。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) and value == value      # NaN → False
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "1", "是", "完成", "已完成"):
            return True
    return False


def _clean_clock(now):
    """会话时钟归一：None/bool/NaN/Inf/不可解析 -> None（调用方回落实时或不动）。"""
    if now is None or isinstance(now, bool):
        return None
    try:
        v = float(now)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def _locked(fn):
    """CookSession 公开入口串行化：ASR 线程与 tick 线程同会话不竞态（U1）。
    与 RLock 配合，handle 内部再调 next/status 不会自锁。"""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        with self._lock:
            return fn(self, *a, **k)
    return wrapper


class CookSession:
    """一次做菜的交互状态机：next / repeat / switch / status。

    sinks: {"voice": fn(str), "screen": fn(str)} —— 板上换 CPM Harness 工具。
    """

    # ASR 防抖窗口：同一指令 N 秒内重复到达视为识别重复（实测 ASR 常见）
    DEBOUNCE_SEC = 1.2
    # 第八轮：暂停计时超过该时长，恢复时提醒先确认食材和火候（只提醒，不重置剩余时间）
    TIMER_PAUSE_STALE_SEC = 10 * 60

    def __init__(self, dish: dict, sinks: dict, servings: int = 2, *, ledger=None):
        self.dish = dish
        raw_steps = dish.get("steps") if isinstance(dish, dict) else None
        if isinstance(raw_steps, str):
            # 单字符串步骤：整句话算一步，不能 list("洗菜切菜") 拆成单字
            raw_steps = [raw_steps] if raw_steps.strip() else []
        elif isinstance(raw_steps, (list, tuple)):
            raw_steps = list(raw_steps)
        else:
            raw_steps = []
        self.steps = raw_steps
        # 数据时序守卫：非列表/字段缺失/越界/非正秒/布尔假数字的计时器静默丢弃（探针 U5）
        raw_timers = dish.get("timers") if isinstance(dish, dict) else []
        if not isinstance(raw_timers, (list, tuple)):
            raw_timers = []

        def _valid_timer(t) -> bool:
            if not isinstance(t, dict):
                return False
            at, sec = t.get("at"), t.get("sec")
            if isinstance(at, bool) or isinstance(sec, bool):
                return False
            if not isinstance(at, int) or not (1 <= at <= len(self.steps)):
                return False
            if not isinstance(sec, (int, float)) or sec <= 0 or sec != sec:
                return False
            return abs(sec) != float("inf")

        self.timers = [t for t in raw_timers if _valid_timer(t)]
        self.servings = _clean_servings(servings)   # 脏份量按默认 2 人份，不崩（I4）
        self.sinks = sinks if isinstance(sinks, dict) else {}
        self.ledger = ledger
        self.last_utterance = ""
        self.idx = 0
        self.done = False
        self._fired: set[int] = set()         # 已触发的 timer at 序号（幂等）
        self._last_cmd: tuple[str, int | None, float] | None = None
        self._t0: float | None = None         # 会话起点：timer 到点由此起算
        self._t0_synthetic = False            # start/next 是否用注入时钟（探针 J2）
        self._armed_at: dict[int, float] = {}  # timer at → 相对 _t0 的挂锚偏移（探针 L4）
        # 第八轮：本步计时暂停（不持久化；重启续做按第六/七轮边界由用户确认后重挂）
        self._paused: dict[int, float] = {}       # at → 暂停时冻结的剩余秒数
        self._paused_offset: dict[int, float] = {}  # at → 原挂锚点 - 暂停时刻
        self._paused_at: float | None = None       # 暂停时刻（算已暂停多久，脏时钟不猜）
        # 第九轮：计时加时/再等（不持久化；重启续做仍按第六/七轮边界重挂原始时长）
        self._extra_sec: dict[int, float] = {}     # at → 运行中累计追加秒数
        self._timer_override: dict[int, float] = {}  # at → snooze 后的本次计时秒数
        # 第十轮：烹饪模式自然提醒（独立于菜谱步骤计时，支持「2分钟后叫我」与「取消」）
        self._alarms: list[dict] = []
        self._alarm_seq = 0
        self._unknown_streak = 0              # 连续没听懂次数：分级修复（P0）
        self._lock = threading.RLock()        # 全双工：ASR 线程与 tick 线程同会话（U1）

    def to_dict(self) -> dict:
        """落盘/续做用快照（系统时序探针 J3）：关机重启不丢进度与份量。"""
        snap = {"name": dish_name(self.dish), "idx": self.idx,
                "done": self.done, "servings": self.servings}
        # 探针 H5：已响过的计时器必须随快照记住，否则断电续做后继续下一步
        # 会重挂旧计时，同一锅汤再喊一遍「计时到了」。未响过时不加键，
        # 保持旧快照形状兼容。
        if self._fired:
            snap["fired"] = sorted(self._fired)
        return snap

    @classmethod
    def restore(cls, snap: dict, dishes: list[dict], sinks: dict) -> "CookSession":
        # 断电快照可能半写/被截断：脏快照一律 ValueError 诚实失败（调用方
        # 已有「找不到菜谱 → 重新开始」分支），不抛 AttributeError/TypeError（探针 K6）
        if not isinstance(snap, dict):
            raise ValueError(f"恢复快照损坏：{snap!r}，无法恢复会话")
        name = snap.get("name")
        cand = [d for d in (dishes or []) if dish_name(d) == name]
        if not cand:
            raise ValueError(f"找不到菜谱 {name!r}，无法恢复会话")
        # 份量随快照恢复（探针 O4）：旧实现 4 人份重启后变 2 人份；旧快照无此键按 2
        servings = _clean_servings(snap.get("servings", 2))
        s = cls(cand[0], sinks, servings=servings)
        raw_idx = snap.get("idx", 0)
        if isinstance(raw_idx, bool):
            raw_idx = 0
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"恢复快照损坏：idx={raw_idx!r}") from None
        s.idx = max(0, min(idx, len(s.steps)))
        s.done = _clean_done(snap.get("done", False))
        valid_ats = {int(t["at"]) for t in s.timers}
        fired_raw = snap.get("fired", [])
        if isinstance(fired_raw, list):
            s._fired = {x for x in fired_raw
                        if isinstance(x, int) and not isinstance(x, bool)
                        and x in valid_ats}
        return s

    def _emit(self, voice: str, screen: str = "", *, record: bool = True) -> None:
        # 语音/屏幕是独立外设：一个挂了不能拖累另一个与状态机（探针 V1 修）
        text = str(voice or "").strip()
        if record and text:
            self.last_utterance = text
            if self.ledger is not None:
                try:
                    self.ledger.remember(text, source="cooking", mode="recipe")
                except Exception:  # noqa: BLE001 — 记忆失败不能拖累播报
                    pass
        for key, msg in (("voice", voice), ("screen", screen or voice)):
            fn = self.sinks.get(key, lambda m: None)
            try:
                fn(msg)
            except Exception as e:
                print(f"[kitchen] sink {key} 失败：{type(e).__name__}: {e}",
                      file=sys.stderr)

    def _now_pair(self, now: float | None) -> tuple[float, bool]:
        """统一解析计时时钟：返回 (now, synthetic)。脏值/省略按现有口径回退。"""
        import time as _t
        parsed_now = _clean_clock(now)
        if parsed_now is not None:
            return parsed_now, True
        if self._t0 is not None and self._t0_synthetic:
            return self._t0, True
        return _t.time(), False

    def _timer_sec(self, timer: dict) -> float:
        """本轮有效计时秒数 = snooze 覆盖值（若有）+ 运行中累计加时。"""
        try:
            at = int(timer.get("at", 0))
            base = float(self._timer_override.get(at, timer.get("sec", 0)))
            return max(0.0, base + float(self._extra_sec.get(at, 0.0)))
        except (TypeError, ValueError, OverflowError):
            return 0.0

    @_locked
    def start(self, now: float | None = None) -> dict:
        mins = self.dish.get("mins", 15) if isinstance(self.dish, dict) else 15
        voice = (f"来做{dish_name(self.dish)}，{self.servings}人份，"
                 f"一共{len(self.steps)}步，"
                 f"约{mins}分钟。{SAVING_NOTE}")
        import time as _t
        self.idx = 0
        self.done = False
        # 重做/重开是一顿新饭：已响计时与防抖缓存必须清零（探针 N1：
        # 旧实现让第二遍的计时器永远沉默、首条指令被上一遍的防抖吞掉）
        self._fired.clear()
        self._armed_at.clear()
        self._paused.clear()
        self._paused_offset.clear()
        self._paused_at = None
        self._extra_sec.clear()
        self._timer_override.clear()
        self._alarms.clear()
        self._alarm_seq = 0
        self._last_cmd = None
        self._unknown_streak = 0
        parsed_now = _clean_clock(now)
        self._t0 = parsed_now if parsed_now is not None else _t.time()   # 可注入时钟：dev 演练/探针
        self._t0_synthetic = parsed_now is not None
        self._emit(voice, f"{dish_name(self.dish)} · 准备开始")
        return {"voice": voice, "screen": f"{dish_name(self.dish)} · 准备开始",
                "done": False, "step": None}

    @_locked
    def previous_step(self) -> dict:
        """“上一步是什么/做了啥”是查询：只回答，不改 idx/done/计时。"""
        n = len(self.steps)
        if n == 0:
            msg = "这道菜没有步骤可查。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done,
                    "step": None, "prev_info": True}
        if self.done:
            step = str(self.steps[-1] or "").strip()
            msg = f"最后一步是第{n}步：{step}。"
        elif self.idx <= 0:
            msg = "还没开始做，没有上一步；说「下一步」开始。"
        elif self.idx == 1:
            step = str(self.steps[0] or "").strip()
            msg = f"现在才第1步，没有上一步；当前：{step}。"
        else:
            prev_no = self.idx - 1
            step = str(self.steps[prev_no - 1] or "").strip()
            msg = f"上一步是第{prev_no}步：{step}。"
        self._emit(msg)
        return {"voice": msg, "screen": msg, "done": self.done,
                "step": None, "prev_info": True}

    @_locked
    def undo(self, now: float | None = None) -> dict:
        """纠正/回退到上一个做菜步骤；按（动作,参数）防抖，ASR 复读不会连退两步。"""
        n = len(self.steps)
        if n == 0:
            msg = "这道菜没有步骤可退。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done,
                    "step": None, "undo": True}
        if self.done:
            target = n          # 做完后回退 = 回看/重做最后一步，会话复活
        elif self.idx <= 0:
            msg = "还没开始做，没有上一步可以退；说「下一步」开始。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done,
                    "step": None, "undo": True}
        elif self.idx == 1:
            msg = "已经是第1步了，没有更早的步骤；说「下一步」继续，或「重复」再听一遍。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done,
                    "step": None, "undo": True}
        else:
            target = self.idx - 1
        # 回退后重做后面的步骤，计时必须重新计满（否则旧 _fired/_armed_at 让计时沉默）
        for timer in self.timers:
            at = int(timer.get("at", 0))
            if at > target:
                self._fired.discard(at)
                self._armed_at.pop(at, None)
                self._paused.pop(at, None)
                self._paused_offset.pop(at, None)
                self._extra_sec.pop(at, None)
                self._timer_override.pop(at, None)
        out = self.switch(target, now=now)
        out["undo"] = True
        return out

    @_locked
    def next(self, now: float | None = None) -> dict:
        # 第八轮：离开暂停中的本步 = 本步计时作废，不补响旧闹钟；之后重做/切回
        # 该步时由 switch/next 按此刻重新计满（避免暂停很久后一进下一步反而补响）。
        old_idx = self.idx
        if old_idx in self._paused:
            self._fired.add(old_idx)
        self._paused.clear()
        self._paused_offset.clear()
        self._paused_at = None
        if self.done:
            # 探针 T6：完成后又 next/switch 进来 = 用户回头重做某步，会话应复活；
            # 旧实现 done 永锁死、status 出现「做到第1步 + done」的自相矛盾读数。
            self.done = False
        if self.idx >= len(self.steps):
            self.done = True
            msg = social.completion_voice(dish_name(self.dish))
            self._emit(msg, "完成")
            return {"voice": msg, "screen": "完成", "done": True, "step": None}
        step = self.steps[self.idx]
        timer = next((t for t in self.timers if t.get("at") == self.idx + 1), None)
        # 没走 start() 直接从「下一步/开始」开火也是真实用法：首次报步时补锚点，
        # 否则口播承诺「计时 N 秒，到点我叫你」却永远不响（探针 K5）。
        # 锚点按步记 offset（探针 L4）：重做某步重挂计时从当前时刻重新计满。
        if timer:
            import time as _t
            # 探针 J2：调用方省略 now 时（直接 next() 的板端主循环）旧实现把
            # 挂锚偏移硬写成 0 → 计时的起点变成开火时刻，用户在 2 分钟后才
            # 喊「下一步」，秒表却已经走了 2 分钟（甚至到点立刻响）。
            # 注入时钟的演练/测试在 next() 省略 now 时沿用同一注入时钟，保持兼容。
            parsed_now = _clean_clock(now)
            if parsed_now is not None:
                _now = parsed_now
            elif self._t0 is not None and self._t0_synthetic:
                _now = self._t0
            else:
                _now = _t.time()
            if self._t0 is None:
                self._t0 = _now
                self._t0_synthetic = parsed_now is not None
            off = max(0.0, _now - self._t0)
            target_at = self.idx + 1
            if (target_at in self._timer_override
                    or target_at in self._extra_sec):
                # 上一次到过这步且加过时：重新进入按原始时长计满，不继承旧加时
                self._timer_override.pop(target_at, None)
                self._extra_sec.pop(target_at, None)
                self._armed_at.pop(target_at, None)
            self._armed_at.setdefault(target_at, off)
        voice = f"第{self.idx + 1}步，{step}"
        screen = f"{self.idx + 1}/{len(self.steps)} {step}"
        if timer:
            voice += f"。计时{fmt_duration(self._timer_sec(timer))}，到点我叫你。"
        self.idx += 1
        self._emit(voice, screen)
        return {"voice": voice, "screen": screen, "done": False, "step": step,
                "timer": timer}

    @_locked
    def rearm_current(self, now: float | None = None) -> dict | None:
        """续做/恢复后把当前步尚未响过的计时按「现在」重挂（不猜断电流逝）。

        返回被重挂的 timer（无当前步计时/已响过返回 None）。只重挂当前步，
        不恢复断电前的旧锚点，也不回溯触发更早步骤的计时。
        """
        if self.done:
            return None
        # 续做/重挂是重新计满：不继承断电前的暂停态（暂停本就不持久化）
        self._paused.clear()
        self._paused_offset.clear()
        self._paused_at = None
        cur = [t for t in self.timers if int(t.get("at", 0)) == self.idx]
        pending = [t for t in cur if int(t["at"]) not in self._fired]
        for t in cur:
            _at = int(t["at"])
            self._extra_sec.pop(_at, None)
            self._timer_override.pop(_at, None)
        if not pending:
            return None
        import time as _t
        parsed_now = _clean_clock(now)
        if parsed_now is not None:
            tnow = parsed_now
            synthetic = True
        else:
            tnow = _t.time()
            synthetic = False
        self._t0 = tnow
        self._t0_synthetic = synthetic
        for t in pending:
            self._armed_at[int(t["at"])] = 0.0
        primary = pending[0]
        return {"at": int(primary["at"]), "sec": self._timer_sec(primary),
                "timer": primary, "rearmed": True}

    @_locked
    def repeat(self) -> dict:
        if self.idx == 0:
            # 还没 next 过就「重复」是语义错位（探针 P1 修）：先如实引导，不复述未做过的步骤
            msg = "还没开始做——叫一声「下一步」开始。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": False, "step": None}
        i = self.idx - 1
        step = self.steps[i] if self.steps else ""
        voice = f"重复一遍：第{i + 1}步，{step}"
        self._emit(voice)
        return {"voice": voice, "screen": step, "done": False, "step": step}

    @_locked
    def switch(self, i: int, now: float | None = None) -> dict:
        raw_i = i
        if isinstance(i, bool):
            step_i = None
        else:
            try:
                step_i = int(i)
            except (TypeError, ValueError, OverflowError):
                step_i = None
        if step_i is None or not 1 <= step_i <= len(self.steps):
            msg = f"没有第{raw_i}步，一共{len(self.steps)}步。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done, "step": None}
        i = step_i
        # 第八轮：切步/重做先清暂停。离开暂停中的步 -> 旧计时作废；切回同一步
        # 或任何带计时步 -> 走下面的重挂逻辑从此刻重新计满。
        old_idx = self.idx
        if old_idx in self._paused:
            self._fired.add(old_idx)
        self._paused.clear()
        self._paused_offset.clear()
        self._paused_at = None
        # 第九轮：切回/重做该步按原始时长重新计满，不继承上次加时/snooze 覆盖
        self._extra_sec.pop(i, None)
        self._timer_override.pop(i, None)
        self.idx = i - 1
        # 回头重做带计时的步（探针 L4）：旧实现已响集合不让它再响、口播却说
        # 「计时 N，到点我叫你」——承诺落空。重挂锚点从此刻重新计满时长。
        if any(t.get("at") == i for t in self.timers) and (
                i in self._fired or i in self._armed_at):
            import time as _t
            parsed_now = _clean_clock(now)
            if parsed_now is not None:
                tnow = parsed_now
            elif self._t0 is not None and self._t0_synthetic:
                tnow = self._t0
            else:
                tnow = _t.time()
            if self._t0 is None:
                self._t0 = tnow
                self._t0_synthetic = parsed_now is not None
            self._armed_at[i] = max(0.0, tnow - self._t0)
            self._fired.discard(i)
        return self.next(now=now)

    @_locked
    def status(self, now: float | None = None) -> dict:
        import time as _t
        n = len(self.steps)
        if self.done:
            msg = f"{dish_name(self.dish)}做好了，共{n}步。"
        else:
            msg = f"做到第{self.idx}步，共{n}步。"
            if 1 <= self.idx <= n:
                step = str(self.steps[self.idx - 1] or "").strip()
                if step:
                    msg += f"当前：{step}。"
                if self.idx < n:
                    nxt = str(self.steps[self.idx] or "").strip()
                    if nxt:
                        msg += f"下一步：{nxt}。"
        parsed_now = _clean_clock(now)
        if parsed_now is not None:
            now = parsed_now
        elif self._t0 is not None and self._t0_synthetic:
            now = self._t0
        else:
            now = _t.time()
        due = []
        cur_timers = [t for t in self.timers if int(t.get("at", 0)) == self.idx]
        cur_pending = []
        for t in self.timers:
            at = int(t.get("at", 0))
            if at in self._paused:
                continue
            anchor = (self._t0 + self._armed_at.get(at, 0.0)
                      if self._t0 is not None else None)
            if at <= self.idx and at not in self._fired and anchor is not None:
                remain = anchor + self._timer_sec(t) - now
                if remain <= 0:
                    due.append(t)
                elif at == self.idx:
                    cur_pending.append(remain)
        paused_rem = self._paused.get(self.idx) if not self.done else None
        if paused_rem is not None:
            if paused_rem <= 0:
                msg += ("本步计时已暂停，暂停时已经到点了；"
                        "说「继续计时」我马上提醒。")
            else:
                sec = max(1, int(math.ceil(paused_rem)))
                msg += (f"本步计时已暂停，还剩约{fmt_duration(sec)}。"
                        "说「继续计时」恢复。")
            if self._paused_at is not None:
                paused_for = now - self._paused_at
                if paused_for >= self.TIMER_PAUSE_STALE_SEC:
                    msg += (f"已经暂停约{fmt_pause_span(paused_for)}，"
                            "继续前先确认食材和火候。")
        elif due:
            msg += "有计时已过点还没播报——我马上看。"
        elif cur_timers and not self.done:
            if any(int(t.get("at", 0)) in self._fired for t in cur_timers):
                msg += "本步计时已经响过了。"
            elif cur_pending:
                sec = max(1, int(math.ceil(min(cur_pending))))
                msg += f"本步计时还有约{fmt_duration(sec)}。"
            else:
                msg += "本步计时还没开始，按「下一步」或重新开始计时。"
        elif 1 <= self.idx <= n and not self.done:
            msg += "这步没设计时，做完说「下一步」。"
        alarm = self._alarm_view_at(now)
        if alarm is not None:
            if alarm.get("state") == "running":
                sec = max(1, int(math.ceil(float(alarm.get("remaining") or 0))))
                msg += f"另外还有提醒约{fmt_duration(sec)}后到点。"
            elif alarm.get("state") == "due":
                msg += "另外还有一条提醒已到点。"
            else:
                msg += "另外有一条提醒已经响过了。"
        self._emit(msg)
        return {"voice": msg, "screen": msg, "done": self.done, "step": None,
                "timer_paused": bool(paused_rem is not None)}

    @_locked
    def pause_timer(self, now: float | None = None) -> dict:
        """用户时序（第八轮）：暂停本步计时，冻结剩余秒数；tick 不再响。"""
        tnow, _synthetic = self._now_pair(now)
        if self.done:
            msg = "菜已经做好了，没有正在走的计时。"
            self._emit(msg, "没有要暂停的计时")
            return {"voice": msg, "screen": "没有要暂停的计时", "done": True,
                    "step": None, "timer_cmd": "pause", "timer_paused": False,
                    "ok": False, "reason": "done"}
        if self.idx <= 0:
            msg = "还没开始做菜，没有正在走的计时；说「下一步」开始后再叫我暂停。"
            self._emit(msg, "还没开始计时")
            return {"voice": msg, "screen": "还没开始计时", "done": False,
                    "step": None, "timer_cmd": "pause", "timer_paused": False,
                    "ok": False, "reason": "not_started"}
        cur = [t for t in self.timers if int(t.get("at", 0)) == self.idx]
        if not cur:
            msg = f"第{self.idx}步没有计时，不用暂停。"
            self._emit(msg, f"第{self.idx}步没有计时")
            return {"voice": msg, "screen": f"第{self.idx}步没有计时",
                    "done": False, "step": None, "timer_cmd": "pause",
                    "timer_paused": False, "ok": False, "reason": "no_timer"}
        pending = [t for t in cur if int(t["at"]) not in self._fired]
        if not pending:
            msg = "本步计时已经响过了，不用暂停。"
            self._emit(msg, "计时已响过")
            return {"voice": msg, "screen": "计时已响过", "done": False,
                    "step": None, "timer_cmd": "pause", "timer_paused": False,
                    "ok": False, "reason": "already_fired"}
        if self.idx in self._paused:
            rem = float(self._paused[self.idx])
            if rem <= 0:
                msg = ("本步计时已经暂停着，暂停时已经到点了。"
                       "说「继续计时」我马上提醒。")
                screen = "计时已暂停 · 已到点"
            else:
                sec = max(1, int(math.ceil(rem)))
                msg = (f"本步计时已经暂停着，还剩约{fmt_duration(sec)}。"
                       "说「继续计时」接着走。")
                screen = f"计时已暂停 · 剩约{fmt_duration(sec)}"
            self._emit(msg, screen)
            return {"voice": msg, "screen": screen, "done": False,
                    "step": None, "timer_cmd": "pause", "timer_paused": True,
                    "ok": True, "reason": "already_paused",
                    "already_paused": True, "remaining": rem}
        if self._t0 is None or self.idx not in self._armed_at:
            msg = "本步计时还没开始，不用暂停。"
            self._emit(msg, "计时还没开始")
            return {"voice": msg, "screen": "计时还没开始", "done": False,
                    "step": None, "timer_cmd": "pause", "timer_paused": False,
                    "ok": False, "reason": "idle"}
        anchor = self._t0 + self._armed_at[self.idx]
        remain_min = max(0.0, min(
            anchor + self._timer_sec(t) - tnow for t in pending))
        self._paused[self.idx] = remain_min
        self._paused_offset[self.idx] = anchor - tnow
        self._paused_at = tnow
        if remain_min <= 0:
            msg = ("好，本步计时先暂停——暂停时已经到点了；"
                   "说「继续计时」我马上提醒你。")
            screen = "计时暂停 · 已到点"
        else:
            sec = max(1, int(math.ceil(remain_min)))
            msg = (f"好，本步计时先暂停，还剩约{fmt_duration(sec)}。"
                   "回来说「继续计时」接着走。")
            screen = f"计时暂停 · 剩约{fmt_duration(sec)}"
        self._emit(msg, screen)
        return {"voice": msg, "screen": screen, "done": False, "step": None,
                "timer_cmd": "pause", "timer_paused": True, "ok": True,
                "reason": "paused", "remaining": remain_min,
                "paused_at": tnow}

    @_locked
    def resume_timer(self, now: float | None = None) -> dict:
        """系统时序（第八轮）：从冻结的剩余秒数继续，而不是重新计满。"""
        tnow, synthetic = self._now_pair(now)
        if self.done:
            msg = "菜已经做好了，没有暂停中的计时。"
            self._emit(msg, "没有暂停中的计时")
            return {"voice": msg, "screen": "没有暂停中的计时", "done": True,
                    "step": None, "timer_cmd": "resume",
                    "timer_resumed": False, "timer_paused": False,
                    "ok": False, "reason": "done"}
        if self.idx <= 0 or self.idx not in self._paused:
            cur = [t for t in self.timers
                   if int(t.get("at", 0)) == self.idx
                   and int(t["at"]) not in self._fired]
            running = (self.idx >= 1 and bool(cur) and self._t0 is not None
                       and self.idx in self._armed_at)
            if running:
                msg = "本步计时正在走，没有暂停，不用恢复。"
                screen = "计时正在走"
                reason = "running"
            else:
                msg = "现在没有暂停中的计时。"
                screen = "没有暂停的计时"
                reason = "not_paused"
            self._emit(msg, screen)
            return {"voice": msg, "screen": screen, "done": False,
                    "step": None, "timer_cmd": "resume",
                    "timer_resumed": False, "timer_paused": False,
                    "ok": False, "reason": reason}
        remaining = float(self._paused[self.idx])
        offset = self._paused_offset.get(self.idx)
        paused_at = self._paused_at
        self._paused.clear()
        self._paused_offset.clear()
        self._paused_at = None
        if offset is None:
            cur_sec = next(
                (self._timer_sec(t) for t in self.timers
                 if int(t.get("at", 0)) == self.idx
                 and int(t["at"]) not in self._fired), remaining)
            offset = remaining - cur_sec
        # 还原挂锚：新 _t0 让「此刻 + 原剩余」成为新到点时刻，保留多计时器相对差
        self._t0 = tnow + float(offset)
        self._t0_synthetic = bool(synthetic)
        self._armed_at[self.idx] = 0.0
        paused_for: float | None = None
        if paused_at is not None:
            elapsed = tnow - paused_at
            if elapsed >= 0:
                paused_for = float(elapsed)   # 时钟回拨 -> None，不猜已暂停多久
        stale = (paused_for is not None
                 and paused_for >= self.TIMER_PAUSE_STALE_SEC)
        if remaining <= 0:
            msg = "好，继续计时——本步计时已经到点，我马上提醒你。"
            screen = "计时继续 · 已到点"
        else:
            sec = max(1, int(math.ceil(remaining)))
            msg = f"好，继续计时，还剩约{fmt_duration(sec)}，到点我叫你。"
            screen = f"计时继续 · 剩约{fmt_duration(sec)}"
        if stale:
            msg += (f"已经暂停约{fmt_pause_span(paused_for)}，"
                    "先确认食材和火候。")
            screen += " · 先确认火候"
        self._emit(msg, screen)
        return {"voice": msg, "screen": screen, "done": False, "step": None,
                "timer_cmd": "resume", "timer_resumed": True,
                "timer_paused": False, "ok": True, "reason": "resumed",
                "remaining": remaining, "paused_for": paused_for,
                "stale": stale}

    @_locked
    def extend_timer(self, sec: int | None = None,
                     now: float | None = None) -> dict:
        """用户时序（第九轮）：本步计时加时 / 闹钟响后「再等N分钟」。

        - 运行中：截止时刻顺延 N 秒（不重计满）；
        - 暂停中：冻结剩余 +N 秒，保持暂停（不擅自恢复）；
        - 已响/已过点/未挂锚：从此刻按 N 秒重新计时（snooze）；
        - 本步无计时：临时创建一个 N 秒计时（不写回菜谱，重启不保留）；
        - 时长为空：只澄清不猜默认值；超过 30 分钟诚实拒绝。
        """
        tnow, synthetic = self._now_pair(now)
        paused_now = (not self.done and self.idx in self._paused)
        base = {"done": self.done, "step": None, "timer_cmd": "extend",
                "timer_extended": False, "timer_paused": paused_now}
        if sec is None:
            msg = "要再等多久？说「再等2分钟」或「再加1分钟」，一次最多30分钟。"
            self._emit(msg, "要加多久？")
            return {**base, "voice": msg, "screen": "要加多久？",
                    "ok": False, "reason": "need_duration"}
        try:
            add = int(round(float(sec)))
        except (TypeError, ValueError, OverflowError):
            add = 0
        if add <= 0:
            msg = "加时要说一个正的时间，比如「再等2分钟」。"
            self._emit(msg, "加时没听清")
            return {**base, "voice": msg, "screen": "加时没听清",
                    "ok": False, "reason": "invalid"}
        if add > 30 * 60:
            msg = "一次最多加30分钟；想再久可以分两次说。"
            self._emit(msg, "一次最多加30分钟")
            return {**base, "voice": msg, "screen": "一次最多加30分钟",
                    "ok": False, "reason": "too_long", "sec": add}
        if self.done:
            msg = "菜已经做好了，不用再加时。"
            self._emit(msg, "做好了，不用加时")
            return {**base, "voice": msg, "screen": "做好了，不用加时",
                    "ok": False, "reason": "done"}
        if self.idx <= 0:
            msg = ("还没开始做菜，没有正在走的计时；"
                   "说「下一步」开始后再叫我加时。")
            self._emit(msg, "还没开始计时")
            return {**base, "voice": msg, "screen": "还没开始计时",
                    "ok": False, "reason": "not_started"}
        cur = [t for t in self.timers if int(t.get("at", 0)) == self.idx]
        if not cur:
            # 原本没设计时：临时给当前步加一个真实倒计时（会话内有效，不改菜谱）
            self.timers.append({
                "at": self.idx, "sec": float(add),
                "say": "临时加时的计时到了，看看火候"})
            if self._t0 is None:
                self._t0 = tnow
                self._t0_synthetic = bool(synthetic)
            self._armed_at[self.idx] = max(0.0, tnow - self._t0)
            self._timer_override.pop(self.idx, None)
            self._extra_sec.pop(self.idx, None)
            self._fired.discard(self.idx)
            self._paused.pop(self.idx, None)
            self._paused_offset.pop(self.idx, None)
            msg = (f"这步原本没设计时，我给你临时计"
                   f"{fmt_duration(add)}，到点叫你。")
            screen = f"临时计时 · {fmt_duration(add)}"
            self._emit(msg, screen)
            return {**base, "voice": msg, "screen": screen, "ok": True,
                    "reason": "ad_hoc", "timer_extended": True,
                    "ad_hoc": True, "remaining": float(add),
                    "added_sec": add, "sec": add, "timer_paused": False}
        if self.idx in self._paused:
            self._extra_sec[self.idx] = (
                self._extra_sec.get(self.idx, 0.0) + float(add))
            new_rem = float(self._paused[self.idx]) + float(add)
            self._paused[self.idx] = new_rem
            stale_pause = False
            if self._paused_at is not None:
                stale_pause = (
                    tnow - self._paused_at >= self.TIMER_PAUSE_STALE_SEC)
            if new_rem > 0:
                sec_txt = fmt_duration(max(1, int(math.ceil(new_rem))))
                msg = (f"好，本步计时再加{fmt_duration(add)}；现在暂停中，"
                       f"还剩约{sec_txt}。说「继续计时」恢复。")
                screen = f"计时加时 · 暂停中 · 剩约{sec_txt}"
            else:
                msg = (f"好，本步计时再加{fmt_duration(add)}；"
                       "暂停时已经到点，说「继续计时」我马上提醒。")
                screen = "计时加时 · 暂停中 · 已到点"
            if stale_pause:
                msg += "已经暂停较久，继续前先确认食材和火候。"
            self._emit(msg, screen)
            return {**base, "voice": msg, "screen": screen, "ok": True,
                    "reason": "extended_paused", "timer_extended": True,
                    "remaining": new_rem, "added_sec": add,
                    "timer_paused": True, "stale_pause": stale_pause}
        pending = [t for t in cur if int(t["at"]) not in self._fired]
        anchor = (self._t0 + self._armed_at[self.idx]
                  if self._t0 is not None and self.idx in self._armed_at
                  else None)
        old_rem = None
        state = "idle"
        if pending and anchor is not None:
            old_rem = min(anchor + self._timer_sec(t) - tnow for t in pending)
            state = "running" if old_rem > 0 else "due"
        if state == "running":
            self._extra_sec[self.idx] = (
                self._extra_sec.get(self.idx, 0.0) + float(add))
            new_rem = float(old_rem) + float(add)
            sec_txt = fmt_duration(max(1, int(math.ceil(new_rem))))
            msg = (f"好，本步计时再加{fmt_duration(add)}，"
                   f"还剩约{sec_txt}，到点我叫你。")
            screen = f"计时加时 · 剩约{sec_txt}"
            self._emit(msg, screen)
            return {**base, "voice": msg, "screen": screen, "ok": True,
                    "reason": "extended_running", "timer_extended": True,
                    "remaining": new_rem, "added_sec": add,
                    "timer_paused": False}
        # fired / due / idle：从此刻按加时秒数重新计时（snooze）；不补响旧闹钟
        was_fired = not pending
        was_due = bool(pending and old_rem is not None and old_rem <= 0)
        if self._t0 is None:
            self._t0 = tnow
            self._t0_synthetic = bool(synthetic)
        self._armed_at[self.idx] = max(0.0, tnow - self._t0)
        self._timer_override[self.idx] = float(add)
        self._extra_sec.pop(self.idx, None)
        self._fired.discard(self.idx)
        self._paused.pop(self.idx, None)
        self._paused_offset.pop(self.idx, None)
        self._paused_at = None
        if was_fired:
            msg = f"好，再等{fmt_duration(add)}，到点我再叫你。"
            screen = f"计时加时 · 再等{fmt_duration(add)}"
            reason = "snoozed_fired"
        elif was_due:
            msg = f"好，再等{fmt_duration(add)}，我重新计时，到点叫你。"
            screen = f"计时加时 · 再等{fmt_duration(add)}"
            reason = "snoozed_due"
        else:
            msg = (f"本步计时还没开始，我先按{fmt_duration(add)}"
                   "给你计上，到点叫你。")
            screen = f"计时加时 · 再等{fmt_duration(add)}"
            reason = "armed_idle"
        self._emit(msg, screen)
        return {**base, "voice": msg, "screen": screen, "ok": True,
                "reason": reason, "timer_extended": True,
                "remaining": float(add), "added_sec": add,
                "timer_paused": False}

    @_locked
    def timer_view(self, now: float | None = None) -> dict | None:
        """当前步骤的计时器可视化状态（边端 UI 倒计时/到点提示用，不触发播报）。

        返回 None 表示当前步没有计时；有计时时：
        - state="idle"    尚未挂锚（还没开始计时）
        - state="running" remaining 为剩余秒数（向上取整由 UI 负责）
        - state="paused"  用户暂停中，remaining 为冻结的剩余秒数（tick 不响）
        - state="due"     已到点但 tick 还没播报
        - state="fired"   已经播报过（tick 幂等标记）
        """
        if self.done:
            return None
        cur = [t for t in self.timers if int(t.get("at", 0)) == self.idx]
        if not cur:
            return None
        # 同一步有多个计时器时优先展示还没响过、剩余最短的那个
        parsed_now = _clean_clock(now)
        if parsed_now is not None:
            now = parsed_now
        elif self._t0 is not None and self._t0_synthetic:
            now = self._t0
        else:
            import time as _t
            now = _t.time()
        best = None
        for t in cur:
            at = int(t["at"])
            sec = self._timer_sec(t)
            if at in self._fired:
                item = {"at": at, "sec": sec, "state": "fired",
                        "remaining": 0.0, "count": len(cur)}
            elif at in self._paused:
                item = {"at": at, "sec": sec, "state": "paused",
                        "remaining": float(self._paused[at]),
                        "count": len(cur)}
                if self._paused_at is not None:
                    item["paused_for"] = max(0.0, now - self._paused_at)
            elif self._t0 is None or at not in self._armed_at:
                item = {"at": at, "sec": sec, "state": "idle",
                        "remaining": None, "count": len(cur)}
            else:
                remain = self._t0 + self._armed_at[at] + sec - now
                if remain <= 0:
                    item = {"at": at, "sec": sec, "state": "due",
                            "remaining": 0.0, "count": len(cur)}
                else:
                    item = {"at": at, "sec": sec, "state": "running",
                            "remaining": remain, "count": len(cur)}
            if best is None:
                best = item
                continue
            order = {"running": 0, "paused": 1, "due": 2, "idle": 3, "fired": 4}
            if order.get(item["state"], 9) < order.get(best["state"], 9):
                best = item
            elif (item["state"] == best["state"] == "running"
                  and item["remaining"] is not None
                  and best["remaining"] is not None
                  and item["remaining"] < best["remaining"]):
                best = item
        return best

    def _alarm_now(self, now: float | None) -> float:
        parsed_now = _clean_clock(now)
        if parsed_now is not None:
            return parsed_now
        if self._t0 is not None and self._t0_synthetic:
            return self._t0
        import time as _t
        return _t.time()

    def _alarm_view_at(self, now: float) -> dict | None:
        if not self._alarms:
            return None
        active = []
        for al in self._alarms:
            try:
                due = float(al.get("due_ts"))
                sec = int(al.get("sec") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if al.get("fired"):
                state, remain = "fired", 0.0
            elif now >= due:
                state, remain = "due", 0.0
            else:
                state, remain = "running", max(0.0, due - now)
            active.append({
                "at": None, "kind": "alarm", "id": al.get("id"),
                "sec": sec, "state": state, "remaining": remain,
                "label": str(al.get("label") or "提醒"),
                "count": len(self._alarms),
            })
        if not active:
            return None
        order = {"running": 0, "due": 1, "fired": 2}
        active.sort(key=lambda x: (order.get(x["state"], 9),
                                   x["remaining"] if x["state"] == "running" else 0.0))
        return active[0]

    @_locked
    def alarm_view(self, now: float | None = None) -> dict | None:
        """独立提醒状态（与菜谱步骤计时分开；UI chip 与问答都可读）。"""
        return self._alarm_view_at(self._alarm_now(now))

    @_locked
    def add_alarm(self, sec: int | float | None = None, *,
                  label: str = "提醒", now: float | None = None) -> dict:
        """烹饪模式独立提醒：「2分钟后叫我」→ 到点播报一次，可「取消」。"""
        tnow, synthetic = self._now_pair(now)
        base = {"done": self.done, "step": None, "timer_cmd": "set",
                "alarm_cmd": "set", "ok": False, "alarm_sec": None,
                "remaining": None, "alarm_created": False}
        if sec is None:
            msg = "要多久后叫你？说「2分钟后叫我」，一次最多30分钟。"
            self._emit(msg, "要多久后叫你？")
            return {**base, "voice": msg, "screen": "要多久后叫你？",
                    "ok": False, "reason": "need_duration"}
        try:
            add = int(round(float(sec)))
        except (TypeError, ValueError, OverflowError):
            add = 0
        if add <= 0:
            msg = "提醒要说一个正的时间，比如「2分钟后叫我」。"
            self._emit(msg, "提醒时间没听清")
            return {**base, "voice": msg, "screen": "提醒时间没听清",
                    "ok": False, "reason": "invalid"}
        if add > 30 * 60:
            msg = "一次最多30分钟；想再久可以到点再叫我。"
            self._emit(msg, "一次最多30分钟")
            return {**base, "voice": msg, "screen": "一次最多30分钟",
                    "ok": False, "reason": "too_long", "alarm_sec": add}
        self._alarm_seq += 1
        aid = self._alarm_seq
        self._alarms.append({
            "id": aid, "due_ts": float(tnow) + float(add), "sec": add,
            "label": str(label or "提醒"), "fired": False,
            "synthetic": bool(synthetic) or (now is None and self._t0_synthetic),
        })
        dur = fmt_duration(add)
        msg = f"好，{dur}后叫你。到点我会提醒你。"
        screen = f"提醒 · {dur}"
        self._emit(msg, screen)
        return {**base, "voice": msg, "screen": screen, "ok": True,
                "reason": "set", "alarm_sec": add, "remaining": float(add),
                "alarm_created": True}

    @_locked
    def cancel_timer(self, now: float | None = None) -> dict:
        """取消烹饪提醒：优先取消独立提醒；没有提醒时再取消本步计时。

        保持最小惊讶：用户刚说「2分钟后叫我」，随后一句「取消」只取消这条
        提醒，不应顺手把菜谱步骤计时也删掉；再取消一次才轮到本步计时。
        """
        cur = [t for t in self.timers if int(t.get("at", 0)) == self.idx]
        had_alarms = bool(self._alarms)
        had_step = bool(cur) and not self.done
        if not had_alarms and not had_step:
            msg = "现在没有正在走的计时或提醒。"
            screen = "没有计时或提醒"
            self._emit(msg, screen)
            return {"voice": msg, "screen": screen, "done": self.done,
                    "step": None, "timer_cmd": "cancel", "ok": False,
                    "reason": "none", "timer_cancelled": False,
                    "alarm_cancelled": False}
        if had_alarms:
            self._alarms.clear()
            msg = "好，提醒已取消。"
            screen = "提醒已取消"
            cancelled_alarm, cancelled_step = True, False
        else:
            at = int(self.idx)
            self.timers = [t for t in self.timers
                           if int(t.get("at", 0)) != at]
            self._fired.discard(at)
            self._armed_at.pop(at, None)
            self._paused.pop(at, None)
            self._paused_offset.pop(at, None)
            self._extra_sec.pop(at, None)
            self._timer_override.pop(at, None)
            if not self._paused:
                self._paused_at = None
            msg = "好，本步计时已取消。"
            screen = "本步计时已取消"
            cancelled_alarm, cancelled_step = False, True
        self._emit(msg, screen)
        return {"voice": msg, "screen": screen, "done": self.done,
                "step": None, "timer_cmd": "cancel", "ok": True,
                "reason": "cancelled", "timer_cancelled": cancelled_step,
                "alarm_cancelled": cancelled_alarm}

    def _lookup_recipe_question(self, text: str, *, intent: str | None = None,
                                now: float | None = None) -> dict | None:
        """上下文问答纯查询（不发声）：供 handle 判断是否属于有效菜谱问题。"""
        try:
            view = self.timer_view(now)
        except Exception:  # noqa: BLE001 — 脏计时不能拖累问答
            view = None
        return recipe_qa.answer_recipe_question(
            text, self.dish, self.idx, self.done,
            timer_view=view, intent=intent)

    @_locked
    def recipe_question(self, text: str, *, intent: str | None = None,
                        now: float | None = None) -> dict:
        """L2 当前菜谱上下文问答：确定性优先，不编造没写的内容。"""
        ans = self._lookup_recipe_question(text, intent=intent, now=now)
        if ans is None:
            return self.status(now=now)
        msg = str(ans.get("voice") or ans.get("screen") or "").strip()
        if not msg:
            return self.status(now=now)
        self._emit(msg)
        return {"voice": msg, "screen": msg, "done": self.done, "step": None,
                "qa": True, "intent": ans.get("kind") or intent or ""}

    @_locked
    def tick(self, now: float | None = None) -> list[dict]:
        """系统时序接口（探针 J3）：调度循环周期调用，到点计时器在此发声。

        触发过不重复（幂等）；无锚点（未 start）时不猜。板上由定时任务驱动，
        dev mimic 用短计时 + 手工 tick 验证。
        """
        import time as _t
        if now is not None:
            parsed_now = _clean_clock(now)
            if parsed_now is None:
                return []             # 时钟脏值不猜、不误触发计时
            now = parsed_now
        elif self._t0 is not None and self._t0_synthetic:
            now = self._t0         # 合成时钟会话省略 now：沿用会话锚点，不拿真墙钟误触发
        else:
            now = _t.time()
        if self._t0 is None and not self._alarms:
            return []
        out = []
        if self._t0 is not None:
            for t in self.timers:
                at = int(t["at"])
                if at in self._fired or at in self._paused or at > self.idx:
                    continue
                anchor = self._t0 + self._armed_at.get(at, 0.0)
                eff_sec = self._timer_sec(t)
                if now >= anchor + eff_sec:
                    self._fired.add(at)
                    # 探针 L3：一桌多菜时自动播报必须带菜名（两锅同时响分不清谁是谁）；
                    # 探针 L4 配套：锚点按步取 _armed_at（重做该步从重做时刻重新计满）。
                    say = str(t.get("say") or "").strip()
                    if say:
                        tail = say
                    elif self.done or at >= len(self.steps):
                        tail = "检查火候，准备出锅"
                    else:
                        tail = "该进行下一步了"
                    msg = (f"「{dish_name(self.dish)}」第{at}步的计时到了"
                           f"（{fmt_duration(eff_sec)}）——{tail}。")
                    self._emit(msg)
                    out.append({"at": at, "sec": eff_sec, "voice": msg})
        for al in self._alarms:
            if al.get("fired"):
                continue
            try:
                due = float(al.get("due_ts"))
                sec = int(al.get("sec") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if now >= due:
                al["fired"] = True
                dur = fmt_duration(sec)
                msg = f"提醒：{dur}到了，看看火候或锅里的情况。"
                self._emit(msg, f"提醒到点 · {dur}")
                out.append({"at": None, "kind": "alarm", "id": al.get("id"),
                            "sec": sec, "voice": msg})
        return out

    @_locked
    def handle(self, text: str, now: float | None = None, *,
               allow_unknown_repair: bool = True,
               strict: bool = False,
               suppress_ai_deferral: bool = False) -> dict:
        """全双工主入口：口语文本 -> 防抖 -> parse_command -> 派发（探针 J4）。

        未知/空指令默认如实回话（分级修复）；常驻监听（ambient）传入
        `allow_unknown_repair=False` 时，未知/空文本不下发 TTS、不改变状态，
        只返回 `ignored=True`，由外层记 `voice_ignored_noise` 事件。
        DEBOUNCE_SEC 内同指令去重（ASR 重复识别是真实故障模式：连喊两次
        「下一步」不该跳两步）。
        """
        import time as _t
        parsed_now = _clean_clock(now)
        if parsed_now is not None:
            injected = True
            now = parsed_now
        elif self._t0 is not None and self._t0_synthetic:
            injected = False
            now = self._t0         # 仿真会话：文本指令没有时间戳，沿用注入时钟
        else:
            injected = False
            now = _t.time()
        if social.is_social_ack(text):
            self._unknown_streak = 0
            msg = social.ack_reply("done" if self.done else
                                   ("cooking" if self.idx >= 1 else "idle"))
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done,
                    "step": None, "social": True}
        act, arg = parse_command(text, strict=strict)
        if act not in ("unknown", "empty"):
            # 任何被理解的动作/改口都重置连续没听懂计数
            self._unknown_streak = 0
        if act == "recap":
            if self.last_utterance:
                msg = interaction.recap_reply({"text": self.last_utterance})
            else:
                msg = "我刚才还没说话呢。说「重复」可以再听一遍当前步骤。"
            self._emit(msg, record=False)
            return {"voice": msg, "screen": msg, "done": self.done,
                    "step": None, "recap": True}
        # 没 start 就喊「开始/换第N步」：用指令时刻做计时锚点（可注入 now，确定性）
        if act in ("next", "switch") and self._t0 is None:
            self._t0 = now
            self._t0_synthetic = injected
        # 防抖按（动作, 参数）配对：切到别的步是纠错不是 ASR 复读（探针 N2）；
        # unknown/empty/negated 没有状态副作用，也不该被静默吞掉
        # 恢复计时不做静默去重：若计时已在 running/done，再喊「继续计时」
        # 必须诚实回应当前状态（ok=False），不能因为 1.2s 内同短语而无声吞掉。
        if (act not in ("unknown", "empty", "negated", "resume_timer")
                and self._last_cmd
                and act == self._last_cmd[0] and arg == self._last_cmd[1]
                and 0 <= now - self._last_cmd[2] < self.DEBOUNCE_SEC):
            # 探针：时钟回拨/乱序时间戳时 now - last 为负，旧实现仍满足 `< 1.2`
            # → 之后每一条真指令都被当成 ASR 复读吞掉，直到墙钟追回旧时刻。
            # 负流逝不属于防抖窗口：放行并刷新时间锚点（随后同刻重复仍可去重）。
            return {"voice": "", "screen": "", "deduped": True,
                    "done": self.done, "step": None}
        if act not in ("unknown", "empty"):
            # 噪声/空 ASR 不能把可执行指令的防抖锚点冲掉：否则「下一步」→
            # 「嗯啊」（unknown）→ 0.3s 后 ASR 复读「下一步」会连续跳两步。
            # negated 是用户真实改口，仍刷新锚点，让之后的「下一步」正常执行。
            self._last_cmd = (act, arg, now)
        if act == "negated":
            _bare = re.sub(r"[\s，。！？!?]+", "", str(text or ""))
            _cur = [t for t in self.timers
                    if int(t.get("at", 0)) == self.idx]
            if (_bare in ("取消", "取消吧") and not self.done
                    and (bool(self._alarms)
                         or (self.idx >= 1 and bool(_cur)))):
                return self.cancel_timer(now=(now if injected else None))
            if any(k in str(text or "") for k in ("计时", "加时", "再等")):
                msg = "好，计时先不动——需要时叫「下一步」。"
            else:
                msg = "好，先不往下走——需要时叫「下一步」。"
            self._emit(msg)
            return {"voice": msg, "screen": msg, "done": self.done, "step": None}
        # 真实墙钟调用不能伪装成显式注入时钟：否则 pause/resume 等内部
        # 会把它标为 synthetic，后续 tick() 永远停在合成锚点，计时不再响。
        arg_now = now if injected else None
        if act == "cancel_timer":
            return self.cancel_timer(now=arg_now)
        if act == "set_timer":
            return self.add_alarm(arg, now=arg_now)
        if act == "pause_timer":
            return self.pause_timer(now=arg_now)
        if act == "resume_timer":
            return self.resume_timer(now=arg_now)
        if act == "extend_timer":
            return self.extend_timer(arg, now=arg_now)
        if act == "prev_info":
            return self.previous_step()
        if act == "undo":
            return self.undo(now=arg_now)
        if act == "next":
            return self.next(now=arg_now)
        if act == "repeat":
            return self.repeat()
        if act == "status":
            return self.status(now=arg_now)
        if act in ("step_time", "recipe_time"):
            return self.recipe_question(text, intent=act, now=arg_now)
        if act == "switch" and arg is not None:
            return self.switch(arg, now=arg_now)
        # L2 菜谱上下文问答：疑问句（这一步怎么做/火候/用量/为什么…）优先确定性回答
        qa = (self._lookup_recipe_question(text, now=arg_now)
              if act == "unknown" else None)
        if qa is None and act == "unknown":
            # 步骤锚定的口语时长问句（「排骨焯水要多久」）不走修复，直接答本步时长。
            if culinary_tips.is_step_duration_question(
                    text, self.dish, self.idx, self.done):
                qa = self._lookup_recipe_question(
                    text, intent="step_time", now=arg_now)
            else:
                # L1.5：菜谱没写的家常常识（如排骨焯水用冷水还是热水）。
                # ASR 常把问句截短（「排骨焯水用什」「排骨焯水的水」），
                # 这里按“当前步骤 + 关键词”兜底，不要求完整疑问句。
                qa = culinary_tips.answer_step_tip(
                    text, self.dish, self.idx, self.done)
        if qa is not None and suppress_ai_deferral:
            # 上层已判断这是手动/唤醒的开放问题且 Omni 可用：
            # 确定性菜谱没写答案时不要先播「可以说问AI」再让用户重复一遍。
            _qmsg = str(qa.get("voice") or qa.get("screen") or "")
            if "问AI" in _qmsg:
                qa = None
        if qa is not None:
            msg = str(qa.get("voice") or qa.get("screen") or "").strip()
            if msg:
                self._unknown_streak = 0
                self._emit(msg)
                return {"voice": msg, "screen": msg, "done": self.done,
                        "step": None, "qa": True,
                        "intent": qa.get("kind") or ""}
        if not allow_unknown_repair:
            # ambient 噪声/空识别：沉默，不占 TTS、不改变任何状态
            return {"voice": "", "screen": "", "done": self.done,
                    "step": None, "ignored": True, "deduped": False}
        self._unknown_streak += 1
        step_text = ""
        if 1 <= self.idx <= len(self.steps):
            step_text = str(self.steps[self.idx - 1] or "").strip()
        msg = social.cook_unknown_reply(
            dish_name(self.dish), self.idx, len(self.steps), self.done,
            attempt=self._unknown_streak, step=step_text)
        self._emit(msg)
        return {"voice": msg, "screen": msg, "done": self.done, "step": None,
                "unknown": True, "attempt": self._unknown_streak}


def dish_name(dish: dict | None) -> str:
    """None / 缺名 / 空名都兜底「这道菜」——UI 与语音不崩（探针 W2）。

    非 dict 菜名（调用方误传字符串/坏对象）也不得在 .get 处崩溃。
    """
    if not dish:
        return "这道菜"
    if isinstance(dish, dict):
        name = str(dish.get("name") or "").strip()
    elif isinstance(dish, str):
        name = dish.strip()
    else:
        name = ""
    return name or "这道菜"


def fmt_duration(sec) -> str:
    """计时口播格式：600 -> 「10分钟」，90 -> 「1分30秒」（探针 J3）。"""
    try:
        s = int(sec)
    except (TypeError, ValueError, OverflowError):
        return f"{sec}秒"
    if s < 60:
        return f"{s}秒"
    m, r = divmod(s, 60)
    return f"{m}分钟" if not r else f"{m}分{r}秒"


def fmt_pause_span(sec) -> str:
    """暂停时长口播：短时用「X分Y秒」，超过 1 小时用「X小时Y分钟」更自然。"""
    try:
        s = max(1, int(math.ceil(float(sec))))
    except (TypeError, ValueError, OverflowError):
        return fmt_duration(sec)
    if s < 3600:
        return fmt_duration(s)
    h, rest = divmod(s, 3600)
    m = rest // 60
    return f"{h}小时" if m == 0 else f"{h}小时{m}分钟"


# —— 全双工指令解析（mimic 核心件，2026-12-18 探针 P3）：
# 板上由 MiniCPM-o/CPM Harness 出 ASR 文本，这里把口语指令确定性映射到
# CookSession 动作；未知指令如实回 unknown，绝不静默猜测。
_CMD_WORDS = {
    "下一步": "next", "下一个": "next", "继续": "next", "开始": "next",
    "接着来": "next", "继续下一步": "next", "继续做": "next",
    "继续弄": "next", "接着做": "next", "接着弄": "next",
    "重复": "repeat", "再说一遍": "repeat", "再说一次": "repeat", "没听清": "repeat",
    "再讲一遍": "repeat", "重新说一遍": "repeat", "重说一遍": "repeat",
    "重复一下": "repeat",
    "状态": "status", "做到哪": "status", "到哪一步": "status",
    "进度": "status", "进度怎么样": "status", "进度如何": "status",
    "还要多久": "status", "还剩多久": "status", "需要多久": "status",
    "然后呢": "status", "然后": "status",
    "接下来呢": "status", "接下来": "status",
    "接下来做什么": "status", "下一步做什么": "status",
    "几步": "status", "总共几步": "status", "还有几步": "status",
    # 第八轮：暂停/恢复本步计时（带「计时」才收，裸「暂停」「继续」语义不变）
    "暂停计时": "pause_timer", "暂停本步计时": "pause_timer",
    "暂停当前计时": "pause_timer", "暂停一下计时": "pause_timer",
    "暂停倒计时": "pause_timer", "暂停定时": "pause_timer",
    "停止计时": "pause_timer", "停一下计时": "pause_timer",
    "继续计时": "resume_timer", "恢复计时": "resume_timer",
    "接着计时": "resume_timer", "继续本步计时": "resume_timer",
    "恢复本步计时": "resume_timer", "继续倒计时": "resume_timer",
    "恢复倒计时": "resume_timer",
}
_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
            "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# 「换到第3步」与「换第3步」都要认（探针 N2：口语里「到」字最常见）；
# 「回到第1步 / 重做第一步 / 改到第三步」同属显式切步，不能落 unknown。
_SWITCH_VERB = r"(?:换到?|跳到?|切到?|回到|重做|改到)"
_NUM_CMD = re.compile(rf"^{_SWITCH_VERB}(?:第)?([0-9零一两二三四五六七八九十]+)(?:步|个)?$")
# 否定前缀：用户喊「先别继续 / 不要下一步 / 别重复了」不能被当成前进口令
_NEG_PREFIX = re.compile(r"^(?:先?别|不要|不用|不想|停止|取消|停下|不许)")


def _is_negated(t: str) -> bool:
    m = _NEG_PREFIX.match(t)
    if not m:
        return False
    rest = t[m.end():]
    if not rest or rest in ("了", "动"):
        return True
    return (any(k in rest for k in _CMD_WORDS) or bool(_NUM_CMD.match(rest))
            or interaction.is_undo_request(rest)
            or interaction.is_prev_step_question(rest)
            or interaction.is_timer_extend_request(rest))


def _cn_to_int(s: str) -> int | None:
    """阿拉伯或中文数字 -> int；纯中文支持到十（ASR 常出「第三步」）。"""
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if len(s) == 1 and s in _CN_NUM:
        return _CN_NUM[s]
    if len(s) == 2 and s[0] == "十":
        return 10 + _CN_NUM.get(s[1], 0)
    return None


_TAIL_FILLER = re.compile(r"(?:吧|啊|呀|呢|吗|嘛|哦|谢谢|谢了|好吗|行吗|可以吗)+$")
# 口语主语/时间垫词（「先不要继续」「我现在不想继续」「这一步先不用重复」）
# 必须先剥掉再判否定，否则否定前缀匹配落空 → 反被当成 next/repeat
_LEAD_FILLER = re.compile(
    r"^(?:那就|那|我们|帮我|麻烦|请你?|直接|要不|还是|我|先|暂时|现在|今晚|今天|这一步)")
_NUM_PREFIX = re.compile(
    rf"^{_SWITCH_VERB}(?:第)?([0-9零一两二三四五六七八九十]+)(?:步|个)?")


def parse_command(text: str, *, strict: bool = False) -> tuple[str, int | None]:
    """口语 -> (动作, 参数)。

    strict=True 用于常驻监听（ambient）：只接受整句口令/锚定问句，禁掉
    「关键词在句中出现即命中」的子串兜底，避免环境对话里的「继续」被当成下一步。
    """
    raw_t = re.sub(r"[\s，。！？!?]", "", str(text or ""))
    _woke, _wake_rest = voice_attention.strip_wake_word(raw_t)
    if _woke and _wake_rest:
        raw_t = re.sub(r"[\s，。！？!?]", "", _wake_rest)
    t = raw_t
    if not t:
        return ("empty", None)
    # 探针 H4：ASR 口语常带礼貌/语气词（「换到第三步吧」「帮我跳到第二步好吗」
    # 「不用了谢谢」），先剥尾垫词、再剥句首连接词，否定判断在剥后做。
    t = _TAIL_FILLER.sub("", t)
    while t:
        new = _LEAD_FILLER.sub("", t)
        if new == t:
            break
        t = new
    if not t:
        return ("empty", None)
    if interaction.is_timer_cancel_request(t):
        return ("cancel_timer", None)
    if _is_negated(t):
        return ("negated", None)
    # 第八轮：显式「暂停/继续本步计时」先于「继续=下一步」的旧语义
    if interaction.is_timer_pause_request(t):
        return ("pause_timer", None)
    if interaction.is_timer_resume_request(t):
        return ("resume_timer", None)
    # 第十轮：自然口语独立提醒（「2分钟后叫我」）与进度查询（「现在炒的咋样了」）
    _set_req = interaction.parse_timer_set_request(t)
    if _set_req is not None:
        if _set_req.get("kind") == "set":
            return ("set_timer", int(_set_req["sec"]))
        return ("set_timer", None)
    if interaction.is_cooking_progress_query(t):
        return ("status", None)
    # 第九轮：计时加时 / 再等N分钟（无时长只澄清，参数 None）
    _ext = interaction.parse_timer_extend_request(t)
    if _ext is not None:
        if _ext.get("kind") == "extend":
            return ("extend_timer", int(_ext["sec"]))
        return ("extend_timer", None)
    if interaction.is_prev_step_question(t):
        return ("prev_info", None)
    if interaction.is_undo_request(t):
        return ("undo", None)
    m = _NUM_CMD.match(t)
    if m:
        n = _cn_to_int(m.group(1))
        if n is not None:
            return ("switch", n)
    # 复合句「换到第三步再说一遍」：句首数字步数优先于句尾关键词
    if t[0] in "换跳切回重改":
        mp = _NUM_PREFIX.match(t)
        if mp:
            n = _cn_to_int(mp.group(1))
            if n is not None:
                return ("switch", n)
    if interaction.is_recap_request(t):
        return ("recap", None)
    if recipe_qa.is_step_scoped_duration(raw_t):
        return ("step_time", None)
    if t in _CMD_WORDS:
        return (_CMD_WORDS[t], None)
    # 0) 时长意图：「还要多久/需要多久」保留旧 status 映射；更具体的
    # 「这一步需要做多久 / 这道菜要做多久」走 step_time / recipe_time 直接答时长。
    _dur = recipe_qa.duration_intent(t)
    if _dur:
        return (_dur, None)
    if strict:
        # 常驻环境声：不做子串模糊匹配；只认整句口令、数字切步和锚定问句。
        return ("unknown", None)
    for k in sorted(_CMD_WORDS, key=len, reverse=True):   # 长词优先，歧义可预期
        if k in t:
            return (_CMD_WORDS[k], None)
    return ("unknown", None)


def console_sinks() -> dict:
    """dev mimic 默认 sink：语音走终端打印（【语音】前缀），屏幕走【屏幕】。

    之前不传 sinks 就 emit 静默 no-op——用户以为有语音其实没发声（探针 P3 修）。"""
    return {"voice": lambda m: print(f"【语音】{m}"),
            "screen": lambda m: print(f"【屏幕】{m}")}


def recommend_or_tell(available: list[str], avoid_tags: tuple[str, ...] = (),
                      top_k: int = 2, recipes: list[dict] | None = None,
                      avoid_ingredients: tuple[str, ...] = ()) -> dict:
    """带兜底话术的推荐（技能二对客出口）。

    返回 {"dishes": [...], "message": str}：推不出时不沉默——
    空库存提示先盘点；有货但凑不出一道，用 `_priority_pool` 的共现线索
    告诉用户「还差什么、买齐再做」（口径源自设计文档，此前只有文案没有实现）。
    带忌口过滤时，兜底话术会说明是避开忌口后的结果，不假装库存里没菜。
    """
    available = _as_items(available)
    avail = [str(x) for x in available if x is not None and str(x).strip()]
    hits = recommend(avail, avoid_tags=avoid_tags, top_k=top_k, recipes=recipes,
                     avoid_ingredients=avoid_ingredients)
    if hits:
        # 单品菜是合法答案（2026-12-22 用户口径：不强制几个食材凑一道菜）。
        # 排序已经在 recommend 内按「食材顺序分组 + 组内等权无序匹配」处理，这里不再
        # 用「必须同时用上 ≥2 样」的裁剪把清炒胡萝卜丝/凉拌洋葱等单品菜删掉。
        return {"dishes": hits, "message": ""}
    blocked = []
    for label in _as_items(avoid_tags):
        if label is not None and str(label).strip():
            blocked.append(str(TAG_ALIASES.get(label, label)).strip())
    blocked.extend(_recommend_avoid_ingredients(avoid_ingredients))
    blocked = [x for i, x in enumerate(blocked) if x and x not in blocked[:i]]
    pref_prefix = (f"按现在忌口避开{'、'.join(blocked)}后，" if blocked else "")
    if not avail:
        return {"dishes": [],
                "message": "还没看到食材——先拍一下台面，或直接报几个菜名给我。"}
    pool = {_norm(x) for r in (recipes if recipes is not None else load_recipes())
            for x in r.get("needs", [])}
    if not any(_norm(x) in pool for x in avail):
        shown = "、".join(avail[:3])
        return {"dishes": [],
                "message": (f"{pref_prefix}家里这些暂时凑不出一道菜——没认出熟悉的食材"
                            f"（看到：{shown}），把食材放镜头中央，拍一下再试。")}
    tips = [x for x in _priority_pool(avail)][:3]
    suffix = f"，常见的还差：{'、'.join(tips)}，买齐就能做。" if tips else "。"
    return {"dishes": [],
            "message": f"{pref_prefix}家里这些暂时凑不出一道菜{suffix}"}

if __name__ == "__main__":
    import sys
    print(json.dumps(recommend(sys.argv[1:] or ["西红柿", "鸡蛋"]),
                     ensure_ascii=False, indent=2))
