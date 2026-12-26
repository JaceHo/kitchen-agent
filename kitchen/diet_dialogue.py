#!/usr/bin/env python3
"""饮食记忆对话控制器：把营养口令稳定路由到 DietMemory / nutrition。

纯逻辑层，不依赖硬件或 UI；board_ui 与 dev 测试共用同一套规则：
- 明确记录：`开饭`（仅在做菜完成/当前菜明确时）、`吃完了`（同上）、
  `记一下这顿 [菜名]`、`记录这顿 [菜名]`；
- 查询：`今天营养怎么样`、`今天吃了什么`、`最近吃了什么`；
- 缺口推荐：`还能吃什么` / `按今天缺口推荐`（遵守忌口并避开最近吃过的菜）；
- 透明控制：`改成1人份` / `这顿2人份` / `删除上一顿` / `清空饮食记录`；
- 家庭档案：`营养档案`、`我是成年女性`、`加一个老人`、`家里三口人`、
  `重置饮食档案`。
所有回复都带“粗估/非医疗”边界，不诊断、不开处方。
"""
from __future__ import annotations

import re

from . import cooking
from . import nutrition
from . import nutrition_data as nd

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _clean(text: str) -> str:
    return re.sub(r"[\s，。！？!?、,.~～…：:；;]+", "", str(text or ""))


def _cn_int(token: str) -> int | None:
    t = str(token or "").strip()
    if not t:
        return None
    if t.isdigit():
        try:
            return int(t)
        except ValueError:
            return None
    if t in _CN_DIGITS:
        return _CN_DIGITS[t]
    if t.startswith("十") and len(t) == 2:
        tail = _CN_DIGITS.get(t[1])
        return 10 + tail if tail is not None else None
    if len(t) == 2 and t[1] == "十":
        head = _CN_DIGITS.get(t[0])
        return head * 10 if head is not None else None
    if len(t) == 3 and t[1] == "十":
        head, tail = _CN_DIGITS.get(t[0]), _CN_DIGITS.get(t[2])
        if head is not None and tail is not None:
            return head * 10 + tail
    return None


def _has(text: str, *phrases: str) -> bool:
    return any(p in text for p in phrases)


_CLEAR_RE = re.compile(
    r"(?:清空|清除|清掉|删光|删除全部|删掉全部|忘掉|重置)(?:今天|今日|今儿)?(?:的)?(?:饮食|营养)(?:记录|日志|历史)?|"
    r"(?:把)?(?:今天|今日|今儿)?(?:的)?(?:饮食|营养)(?:记录|日志|历史)?(?:都|全部|全)?"
    r"(?:清空|清除|删掉|删除|删了|清掉|忘掉)")
_REMOVE_LAST_RE = re.compile(
    r"(?:把)?(?:上一顿|刚才那顿|刚才那餐|最后一顿|刚才那条|刚才记录|上一条饮食|上一条记录|上一顿饮食)"
    r"(?:记录)?(?:删掉|删除|删了|撤销|撤回|去掉|取消)|"
    r"(?:删除|删掉|删了|撤销|撤回|取消|去掉)"
    r"(?:上一顿|刚才那顿|刚才那餐|最后一顿|上一条饮食|上一条记录|刚才那条|刚才记录|刚才的饮食|上一顿饮食)")
_MEALS_QUERY_RE = re.compile(
    r"(?:今天|今日|今儿|今晚|中午|早上|晚上)(?:都|一共|总共)?(?:吃了什么|吃什么了|吃啥|吃了啥|"
    r"吃的什么|吃的啥|有哪些菜|吃了哪些菜|吃了几顿|的饮食记录|的饮食)|"
    r"(?:最近|这几天|这周|本周|这一周)(?:都|一共)?(?:吃了什么|吃了啥|吃啥了|吃的什么|的饮食记录|的饮食)|"
    r"我(?:今天|今儿|这周|最近)?(?:吃了什么|吃了啥|吃了哪些菜)")
_SUMMARY_QUERY_RE = re.compile(
    r"(?:今天|今日|今儿)?(?:的)?(?:营养|饮食)(?:怎么样|如何|情况|够不够|够吗|咋样|咋地|好不好|行不行)|"
    r"(?:今天|今日|今儿)(?:吃得|吃的)(?:怎么样|如何|咋样|好不好)|"
    r"(?:今天|今日|今儿)(?:摄入|缺什么|缺啥|缺点啥|缺点什么|营养够不够|营养够吗).*|"
    r"(?:最近|这周|这一周|本周)(?:的)?营养(?:怎么样|如何|情况|汇总|够不够|够吗)|"
    r"(?:今天|今日|今儿)?(?:蛋白|蛋白质|钙|铁|维C|维生素C|维生素|膳食纤维|盐|钠|热量|脂肪|碳水)"
    r"(?:够|够不够|够吗|多少|多不多|高不高|高吗|超标|怎么样|咋样)|"
    r"(?:今天|今日|今儿)(?:吃了多少(?:卡|千卡|大卡|热量)?|摄入(?:了)?多少|热量(?:是)?多少)|"
    r"我今天(?:摄入|吃了多少).*")
_GAP_QUERY_RE = re.compile(
    r"还能吃(?:什么|啥|点什么|点啥)|还能(?:来|做|推荐)(?:点)?(?:什么|啥)|"
    r"下一顿(?:吃什么|吃啥|怎么吃|吃点啥|来点啥)|"
    r"按(?:今天|今日|今儿)?(?:的)?缺口(?:推荐|来|吃|来点|给点)?|"
    r"(?:今天)?(?:缺(?:什么|啥|点啥|点什么)|补(?:什么|点啥|点什么)|吃什么补).*|"
    r"(?:推荐|来)(?:点|些)?(?:适合|能补|补缺口|补钙|补铁|补蛋白|补维C|补维生素|补纤维)|"
    r"有什么(?:推荐|菜|吃的).*(?:补|适合)|"
    r"吃什么(?:能)?补(?:钙|铁|蛋白|维C|维生素|纤维)")
_EXPERIENCE_QUERY_RE = re.compile(
    r"(?:我的)?(?:饮食|吃饭)?经验(?:总结|摘要|怎么样|如何|查询)?|"
    r"(?:我的)?饮食习惯|常吃(?:什么|啥)(?:菜)?|最近口味(?:变化)?|"
    r"口味有?(?:什么)?变化|饮食偏好变化|提醒确认率|常做什么菜")
_EXPERIENCE_CLEAR_RE = re.compile(
    r"(?:清空|清除|清掉|删除|删掉|删了|忘掉)(?:我的)?(?:饮食)?经验(?:记录|摘要|总结)?|"
    r"(?:把)?(?:我的)?(?:饮食)?经验(?:记录|摘要|总结)?(?:都|全部|全)?(?:给)?"
    r"(?:清空|清除|清掉|删掉|删除|删了|忘掉)")
_PROFILE_QUERY_RE = re.compile(
    r"(?:营养|饮食)(?:档案|目标|参考)|每天(?:需要|该吃|要吃)?多少|每日需要|"
    r"每天(?:要|该)吃多少|家里几口人|按谁算")
_PROFILE_RESET_RE = re.compile(r"(?:清空|重置|恢复默认)(?:的)?(?:饮食|营养)?档案")
_PROFILE_ONE_RE = re.compile(
    r"只有我一个|就我一个|我一个人(?:吃|住)?|单身|就我一个人住?")
# 必须带「我家/家里/全家/我们/按/算」或「N口之家」；旧实现前缀可选，
# 电视/闲聊里的「两个人」「一个人」都会被当成改家庭人数（2026-12-24 实机日志）。
_HOUSEHOLD_RE = re.compile(
    r"(?:(?:我家|家里|全家|我们|按|算)(?:有|一共|总共|共)?\s*"
    r"([0-9一二两三四五六七八九十]+)\s*(?:口人|口(?:之家)?|个人|人(?!份))"
    r"|([0-9一二两三四五六七八九十]+)\s*口之家"
    r"|^([0-9一二两三四五六七八九十]+)\s*(?:口人|口|个人|人(?!份))"
    r"(?:吃饭|吃|一起|怎么算|也算)$)"
    r"(?:吃饭|吃|一起|怎么算|也算)?")
_SERVINGS_RE = re.compile(
    r"(?:改成|改到|改为|改|算|按|记成|记成?|记作|当作)\s*"
    r"([0-9一二两三四五六七八九十]+)\s*(?:人份|份|个人吃|个人|人的量)|"
    r"(?:这顿是|这顿|这餐|刚才那顿|刚刚那顿|份量是|份量改成|份量改到)\s*"
    r"([0-9一二两三四五六七八九十]+)\s*(?:人份|份|个人吃|个人|人的量)|"
    r"([0-9一二两三四五六七八九十]+)\s*人份|"
    r"(?:我)?(?:就)?吃了?\s*([0-9一二两三四五六七八九十]+)\s*份(?!量)|"
    r"(?:这顿|这餐|刚才那顿).{0,8}(?:我)?(?:就)?一个人吃")
_SERVINGS_ANY_RE = re.compile(r"(?:改一下|改改|调整|修改)(?:这顿)?(?:的)?份量")
_LOG_RE = re.compile(
    r"(?:开饭|吃完了|吃好了|记一下这顿|记录这顿|记下这顿|记一下饮食|"
    r"记录饮食|这顿记一下|帮我记一下这顿|记一顿|我吃了|这顿吃了|我吃的是)")
_LOG_NAME_STRIP_RE = re.compile(
    r"(?:帮我|请|麻烦)?(?:记一下这顿|记录这顿|记下这顿|记一下饮食|记录饮食|"
    r"这顿记一下|记一顿|开饭|吃完了|吃好了|我吃了|这顿吃了|我吃的是|"
    r"记一下|记下|记录|补记|今天|今日|今儿|中午|早上|晚上|刚才|的)")
_QUESTION_RE = re.compile(r"吗|呢|了没|没有\s*$")
_LOG_VERB_RE = re.compile(r"记一下|记下|记录|帮我记|补记|记这顿|这顿记")
_LOG_OBJECT_RE = re.compile(r"这顿|这餐|开饭|吃了|吃的|吃完了|吃好了|饮食")

_ADD_VERB = r"(?:加|添加|加上|还有|再算上?|带上|添|添个|算上)"
_MEMBER_ADD = (
    (re.compile(_ADD_VERB + r"(?:一个|个|位)?(?:老人|老年人|长辈)|"
                r"(?:我家|家里)(?:还)?有?(?:一个|个|位)?(?:老人|老年人|长辈)|"
                r"(?:老人|爸妈|父母)(?:也吃|也算|一起|在)"),
     "older_adult", "老人（65+）"),
    (re.compile(_ADD_VERB + r"(?:一个|个|位)?(?:孩子|小孩|小朋友|宝宝|儿子|女儿)|"
                r"(?:我家|家里)(?:还)?有?(?:一个|个|位)?(?:孩子|小孩|小朋友)|"
                r"(?:孩子|小孩)(?:也吃|也算|一起|在)"),
     "school_child", "学龄儿童"),
    (re.compile(_ADD_VERB + r"(?:一个|个|位)?(?:成年男性|男人|男的|男生|老公|丈夫)|"
                r"(?:我家|家里)(?:还)?有?(?:一个|个|位)?(?:成年男性|男人|老公|丈夫)|"
                r"(?:老公|丈夫)(?:也吃|也算|一起)"),
     "adult_male", "成年男性"),
    (re.compile(_ADD_VERB + r"(?:一个|个|位)?(?:成年女性|女人|女的|女生|老婆|妻子|媳妇)|"
                r"(?:我家|家里)(?:还)?有?(?:一个|个|位)?(?:成年女性|女人|老婆|妻子|媳妇)|"
                r"(?:老婆|妻子|媳妇)(?:也吃|也算|一起)"),
     "adult_female", "成年女性"),
)


def _gender_profile(t: str) -> str | None:
    male = _has(t, "我是成年男性", "按成年男性算", "设成成年男性", "按男性算",
                "我是男的", "我是个男的", "我男的", "我是男性", "按男性", "按男的", "按男人")
    female = _has(t, "我是成年女性", "按成年女性算", "设成成年女性", "按女性算",
                  "我是女的", "我是个女的", "我女的", "我是女性", "按女性", "按女的", "按女人")
    if male and not female:
        return "adult_male"
    if female and not male:
        return "adult_female"
    return None


def _servings_number(t: str) -> int | None:
    if re.search(r"(?:这顿|这餐|刚才那顿).{0,8}(?:我)?(?:就)?一个人吃", t):
        return 1
    m = _SERVINGS_RE.search(t)
    if not m:
        return None
    for g in m.groups():
        if g:
            n = _cn_int(g)
            if n is not None:
                return n
    return None


def _is_question(raw: str) -> bool:
    r = str(raw or "").strip()
    return bool(re.search(r"[?？]", r) or _QUESTION_RE.search(r.replace(" ", "")))


_DISH_NAMES_CACHE: list[str] | None = None


def _known_dish_names(recipes=None) -> list[str]:
    global _DISH_NAMES_CACHE
    if recipes is not None:
        names = [str(r.get("name") or "") for r in recipes if isinstance(r, dict)]
    else:
        if _DISH_NAMES_CACHE is None:
            _DISH_NAMES_CACHE = [str(r.get("name") or "")
                                 for r in cooking.load_recipes()]
        names = list(_DISH_NAMES_CACHE)
    return sorted([n for n in names if n], key=len, reverse=True)


def extract_dish(text: str, recipes=None) -> str:
    """从口令里找菜谱库菜名（最长匹配）；找不到返回空串。"""
    t = _clean(text)
    if not t:
        return ""
    for name in _known_dish_names(recipes):
        if name and name in t:
            return name
    return ""


def _pref_filters(preferences) -> tuple[tuple, tuple]:
    if preferences is None:
        return (), ()
    if hasattr(preferences, "filters") and callable(preferences.filters):
        try:
            f = preferences.filters() or {}
            return (tuple(f.get("avoid_tags") or ()),
                    tuple(f.get("avoid_ingredients") or ()))
        except Exception:  # noqa: BLE001
            return (), ()
    if isinstance(preferences, dict):
        return (tuple(preferences.get("avoid_tags") or ()),
                tuple(preferences.get("avoid_ingredients") or ()))
    return (), ()


def classify_diet_intent(text: str, *, cooking_done: bool = False) -> str:
    """只做意图分类；支持常见口语改写，无法确认的“吃完了”不抢原有非做菜语义。"""
    raw = str(text or "")
    t = _clean(raw)
    if not t:
        return "none"
    # 带“档案”的只走档案重置，绝不能误清饮食记录。
    if "档案" in t:
        if _PROFILE_RESET_RE.search(t):
            return "diet_profile_reset"
    elif _CLEAR_RE.search(t):
        return "diet_clear"
    if _REMOVE_LAST_RE.search(t):
        return "diet_remove_last"
    if _EXPERIENCE_CLEAR_RE.search(t):
        return "diet_experience_clear"
    if _PROFILE_RESET_RE.search(t):
        return "diet_profile_reset"
    if _EXPERIENCE_QUERY_RE.search(t):
        return "diet_experience"
    if _PROFILE_QUERY_RE.search(t):
        return "diet_profile_query"
    # 显式记账（带“记一下/记录/帮我记”且说到这顿/菜名/吃）优先于档案与份数，
    # 避免“记一下这顿 西红柿炒鸡蛋 1人份”被误当成改上一顿份数。
    if _LOG_VERB_RE.search(t) and (_LOG_OBJECT_RE.search(t) or extract_dish(t)):
        return "none" if _is_question(raw) else "diet_log"
    if extract_dish(t) and _has(t, "我吃了", "这顿吃了", "吃的是", "吃了"):
        return "none" if _is_question(raw) else "diet_log"
    if _gender_profile(t):
        return "diet_profile_set"
    if _servings_number(t) is not None:
        return "diet_correct_servings"
    if _PROFILE_ONE_RE.search(t):
        return "diet_profile_set"
    if _HOUSEHOLD_RE.search(t):
        return "diet_profile_set"
    for pat, _mid, _label in _MEMBER_ADD:
        if pat.search(t):
            return "diet_profile_add"
    if _SERVINGS_ANY_RE.search(t):
        return "diet_servings_ask"
    if _MEALS_QUERY_RE.search(t):
        return "diet_meals"
    if _SUMMARY_QUERY_RE.search(t):
        return "diet_query"
    if _GAP_QUERY_RE.search(t):
        return "diet_gap"
    if _LOG_RE.search(t):
        # “吃完了/吃好了”既可能是开饭记录也可能是否定继续做；只在明确做菜完成
        # 或口令里带“记一下/记录这顿”时拦截，避免抢既有语义；疑问句不记账。
        if _is_question(raw):
            return "none"
        if _has(t, "吃完了", "吃好了") and not cooking_done and not _has(
                t, "记一下", "记录", "这顿记"):
            return "none"
        return "diet_log"
    return "none"


def format_profile_labels(labels) -> str:
    """把重复成员折叠成「成人（通用）×12」，避免长 TTS 与刷屏式重复播报。"""
    counts: dict[str, int] = {}
    order: list[str] = []
    for raw in labels or ():
        label = str(raw or "").strip()
        if not label:
            continue
        if label not in counts:
            order.append(label)
            counts[label] = 0
        counts[label] += 1
    return "、".join(
        f"{label}×{counts[label]}" if counts[label] > 1 else label
        for label in order)


class DietDialogue:
    """把一条文本转成记忆操作 + 回复；所有方法不抛异常给 UI。"""

    def __init__(self, memory, *, recipes=None, experience=None):
        self.memory = memory
        self.recipes = recipes
        self.experience = experience
        self._pending_log: dict | None = None

    def _dish_names(self) -> list[str]:
        return _known_dish_names(self.recipes)

    def _reply_result(self, intent: str, reply: str, *, changed: bool = False,
                      log: dict | None = None, summary: dict | None = None,
                      event: str = "", extra: dict | None = None) -> dict:
        out = {"intent": intent, "reply": str(reply or ""), "changed": bool(changed),
               "log": log, "summary": summary, "event": event or intent}
        if extra:
            out.update(extra)
        return out

    def handle(self, text: str, *, current_dish: str = "",
               cooking_done: bool = False, servings: float = 2.0,
               ingredients=None, preferences=None, recipes=None) -> dict:
        raw = str(text or "")
        t = _clean(raw)
        if not t:
            return self._reply_result("none", "", event="")
        if recipes is not None:
            self.recipes = recipes
        try:
            # 多轮追问：上一句说“记一下这顿/开饭”但没带菜名，下一句只回菜名也能接上。
            if self._pending_log is not None:
                pending = self._pending_log
                self._pending_log = None
                dish = extract_dish(t, self.recipes)
                other_cmd = _has(t, "删", "清空", "营养", "档案", "还能", "缺",
                                 "记一下", "记录", "改一下", "份量", "多少",
                                 "经验", "习惯", "口味")
                if dish and not other_cmd and not _is_question(raw):
                    return self._log_meal(
                        t, current_dish="", raw=raw,
                        servings=float(pending.get("servings", servings) or servings))
            res = self._handle(t, current_dish=current_dish,
                               cooking_done=cooking_done, servings=servings,
                               ingredients=ingredients, preferences=preferences,
                               raw=raw)
            self._pending_log = ({"servings": float(servings)}
                                 if res.get("intent") == "diet_log_need_dish" else None)
            return res
        except Exception as e:  # noqa: BLE001 — 对话层永不把异常抛给 UI
            print(f"[kitchen] 饮食记录失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)
            return self._reply_result(
                "diet_error",
                "饮食记录这一步没成功，现有记录没动；可以再说一次。",
                event="diet_error", extra={"error": type(e).__name__})

    def _handle(self, t: str, *, current_dish: str, cooking_done: bool,
                servings: float, ingredients, preferences, raw: str = "") -> dict:
        # 0) 经验记忆：查询 / 清空（不动饮食记录与家庭档案）
        if _EXPERIENCE_CLEAR_RE.search(t) and "档案" not in t:
            if self.experience is None:
                return self._reply_result(
                    "diet_experience_clear",
                    "经验记忆还没接上，没有可清除的经验摘要。",
                    event="experience_cleared")
            n = self.experience.clear()
            return self._reply_result(
                "diet_experience_clear",
                f"已清空饮食经验摘要（{int(n)}条）；饮食记录和家庭档案保留。",
                changed=True, event="experience_cleared", extra={"count": int(n)})
        if _EXPERIENCE_QUERY_RE.search(t):
            if self.experience is None:
                return self._reply_result(
                    "diet_experience", "经验记忆还没接上，先记几顿饮食再来看看。",
                    event="experience_query")
            try:
                health = self.experience.verify()
                if not health.get("ok"):
                    return self._reply_result(
                        "diet_experience",
                        "经验记录校验没通过，先不读旧经验；可以说「清空经验记录」重来。",
                        event="experience_query")
                sm = self.experience.latest() or self.experience.refresh(
                    preferences=preferences, append=False)
            except Exception as e:  # noqa: BLE001
                sm = None
            reply = self.experience.format_summary(sm)
            return self._reply_result(
                "diet_experience", reply, event="experience_query",
                extra={"summary_meta": {
                    "frequent_dishes": (sm or {}).get("frequent_dishes", []),
                    "recurring_gaps": (sm or {}).get("recurring_gaps", []),
                    "alert_stats": (sm or {}).get("alert_stats", {}),
                }})
        # 1) 清空 / 删除上一顿
        if "档案" not in t and _CLEAR_RE.search(t):
            n = self.memory.clear()
            return self._reply_result(
                "diet_clear", f"已清空饮食记录（{n}顿）；家庭营养档案保留。",
                changed=True, event="diet_cleared", extra={"count": n})
        if _REMOVE_LAST_RE.search(t):
            last = self.memory.last_entry()
            if not last:
                return self._reply_result("diet_remove_last",
                                          "没有可删除的饮食记录。", event="diet_remove")
            ok = self.memory.remove_entry(str(last.get("id") or ""))
            name = str(last.get("dish") or "上一顿")
            return self._reply_result(
                "diet_remove_last",
                f"已删掉上一顿：{name}。" if ok else "没删掉，记录可能已经变了；再说一次。",
                changed=bool(ok), event="diet_remove")

        # 2) 档案查询 / 设置
        if _PROFILE_RESET_RE.search(t):
            keys = self.memory.reset_profile()
            return self._reply_result(
                "diet_profile_reset",
                "已恢复默认营养档案：成人（通用）1人。",
                changed=True, event="diet_profile_updated",
                extra={"members": keys})
        if _PROFILE_QUERY_RE.search(t) and not _HOUSEHOLD_RE.search(t):
            return self._profile_query_result()
        # 显式记账优先于档案/份数，保证“记一下这顿 西红柿炒鸡蛋 1人份”直接记这顿。
        if (_LOG_VERB_RE.search(t)
                and (_LOG_OBJECT_RE.search(t) or extract_dish(t, self.recipes))
                and not _is_question(raw or t)):
            return self._log_meal(t, current_dish=current_dish,
                                  servings=servings, raw=raw or t)
        if (extract_dish(t, self.recipes)
                and _has(t, "我吃了", "这顿吃了", "吃的是", "吃了")
                and not _is_question(raw or t)):
            return self._log_meal(t, current_dish=current_dish,
                                  servings=servings, raw=raw or t)
        g = _gender_profile(t)
        if g:
            return self._set_profile([g])
        if _PROFILE_ONE_RE.search(t):
            return self._set_profile([str(nd.DEFAULT_MEMBERS[0])])
        m = _HOUSEHOLD_RE.search(t)
        if m:
            n = _cn_int(m.group(1) or m.group(2) or m.group(3))
            if n is not None:
                n = max(1, min(12, n))
                return self._set_profile([str(nd.DEFAULT_MEMBERS[0])] * n)
        for pat, mid, label in _MEMBER_ADD:
            if pat.search(t):
                keys = self.memory.add_member(mid)
                return self._reply_result(
                    "diet_profile_add",
                    f"已加上{label}，当前按{len(keys)}人算：{format_profile_labels(self.memory.profile_labels())}。粗估参考，特殊人群遵医嘱。",
                    changed=True, event="diet_profile_updated",
                    extra={"members": keys})

        # 3) 改份数 / 份数追问
        if _servings_number(t) is not None:
            n = _servings_number(t)
            if n is not None:
                rec = self.memory.correct_servings(n)
                if rec is None:
                    return self._reply_result(
                        "diet_correct_servings",
                        "还没有饮食记录可以改份量；做完菜先说「开饭」或「记一下这顿」。",
                        event="diet_correct")
                sm = self.memory.summary()
                reply = (f"已改成{rec.get('servings'):g}人份：{rec.get('dish')}，"
                         f"{nutrition.format_summary(sm, compact=True)}。")
                return self._reply_result(
                    "diet_correct_servings", reply, changed=True, log=rec,
                    summary=sm, event="diet_corrected")
        if _SERVINGS_ANY_RE.search(t):
            return self._reply_result(
                "diet_servings_ask",
                "想改成几人份？说「改成1人份」或「这顿2人份」。",
                event="diet_servings_ask")

        # 4) 餐次查询
        if _MEALS_QUERY_RE.search(t):
            if _has(t, "这周", "本周", "这一周"):
                rows = self.memory.recent(7)
                reply = "最近7天" + nutrition.format_meals(rows)
            elif _has(t, "最近", "这几天"):
                rows = self.memory.recent(3)
                reply = "最近3天" + nutrition.format_meals(rows)
            else:
                rows = self.memory.entries_for_date()
                reply = "今天" + nutrition.format_meals(rows)
            return self._reply_result("diet_meals", reply,
                                      summary=self.memory.summary(),
                                      event="diet_query")

        # 5) 今日营养汇总
        if _SUMMARY_QUERY_RE.search(t):
            if _has(t, "最近", "这周", "这一周", "本周"):
                sm = self.memory.summary(days=7)
                reply = f"最近7天（粗估）：{nutrition.format_summary(sm)}"
            else:
                sm = self.memory.summary()
                reply = nutrition.format_summary(sm)
            return self._reply_result("diet_query", reply, summary=sm,
                                      event="diet_query")

        # 6) 缺口推荐
        if _GAP_QUERY_RE.search(t):
            sm = self.memory.summary()
            if not sm.get("meals"):
                return self._reply_result(
                    "diet_gap",
                    "今天还没有饮食记录；先做完菜说「开饭」或「记一下这顿」，我再按缺口推荐。",
                    summary=sm, event="diet_gap_recommend")
            avoid_tags, avoid_ing = _pref_filters(preferences)
            exclude = self.memory.recent_dish_names(3)
            recs = nutrition.gap_recommendations(
                sm, available=ingredients, avoid_tags=avoid_tags,
                avoid_ingredients=avoid_ing, exclude=exclude, top_k=3,
                recipes=self.recipes)
            reply = nutrition.format_recommendations(recs)
            if exclude:
                reply += "已避开最近吃过的菜。"
            return self._reply_result(
                "diet_gap", reply, summary=sm, event="diet_gap_recommend",
                extra={"recommendations": recs})

        # 7) 记一顿（必须是明确确认）
        if classify_diet_intent(raw or t, cooking_done=cooking_done) == "diet_log":
            return self._log_meal(t, current_dish=current_dish,
                                  servings=servings, raw=raw or t)

        return self._reply_result("none", "", event="")

    def _log_meal(self, t: str, *, current_dish: str, servings: float,
                  raw: str) -> dict:
        dish = extract_dish(t, self.recipes)
        if not dish and current_dish:
            dish = str(current_dish).strip()
        if not dish:
            return self._reply_result(
                "diet_log_need_dish",
                "要记哪一道？直接说菜名就行，比如「西红柿炒鸡蛋」；"
                "也可以说「记一下这顿 西红柿炒鸡蛋」，刚做完菜说「开饭」我就记当前这道。",
                event="diet_log_blocked")
        serv = servings
        sn = _servings_number(t)
        if sn is not None:
            serv = sn
        elif re.search(r"(?:我)?(?:就)?一个人吃", t):
            serv = 1
        try:
            rec = self.memory.log_meal(dish, servings=serv, source="voice")
        except ValueError as e:
            return self._reply_result(
                "diet_log_blocked", f"没记上：{e}。可以说「记一下这顿 西红柿炒鸡蛋」。",
                event="diet_log_blocked")
        sm = self.memory.summary()
        total = (rec.get("nutrition") or {}).get("totals") or {}
        reply = (f"记下了：{dish} {rec.get('servings'):g}人份，粗估约"
                 f"{int(round(total.get('kcal', 0)))}千卡（±30%）。"
                 + nutrition.format_summary(sm))
        return self._reply_result("diet_log", reply, changed=True, log=rec,
                                  summary=sm, event="diet_logged")

    def _profile_query_result(self) -> dict:
        keys = self.memory.members()
        tgt = nutrition.aggregate_targets(keys)
        labels = format_profile_labels(self.memory.profile_labels())
        reply = (f"当前按{len(keys)}人算：{labels}。每日参考约"
                 f"{tgt['kcal']:.0f}千卡、蛋白质{tgt['protein']:.0f}克、"
                 f"钙{tgt['calcium']:.0f}毫克、铁{tgt['iron']:.0f}毫克；"
                 "按膳食指南食物组估算。可改：说「我是成年女性」「加一个老人」或「家里三口人」。")
        return self._reply_result("diet_profile_query", reply,
                                  summary=self.memory.summary(),
                                  event="diet_profile_query",
                                  extra={"members": keys})

    def _set_profile(self, keys: list[str]) -> dict:
        saved = self.memory.set_members(keys)
        labels = format_profile_labels(self.memory.profile_labels())
        return self._reply_result(
            "diet_profile_set",
            f"已设成{len(saved)}人：{labels}。之后营养目标按这个算；粗估参考，特殊人群遵医嘱。",
            changed=True, event="diet_profile_updated",
            extra={"members": saved})
