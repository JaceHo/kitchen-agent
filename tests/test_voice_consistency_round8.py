#!/usr/bin/env python3
"""第八轮：口语意图跨层一致性回归（选择/模式/交互/续做/做菜指令）。

用户反馈的不是单个词漏识别，而是同一句口语在分类层、选择层、UI/VoiceFlow
状态机里口径漂移。这里把每个真源锁定，并覆盖「先分类/先解析/先模式」的路由冲突。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import continuity, cooking, interaction  # noqa: E402
from kitchen.voice_flow import (  # noqa: E402
    VoiceFlow, classify_intent, classify_mode_command,
    classify_recipe_choice, is_change_dish_command, is_food_tendency,
)

NAMES = ["番茄炒蛋", "清炒时蔬"]
RECIPES = [
    {"name": "番茄炒蛋", "needs": ["番茄", "鸡蛋"], "mins": 10,
     "steps": ["番茄切块", "鸡蛋打散", "下锅合炒"], "tags": []},
    {"name": "清炒时蔬", "needs": ["青菜"], "mins": 8,
     "steps": ["青菜洗净", "热锅下油", "大火清炒"], "tags": []},
    {"name": "酸辣土豆丝", "needs": ["土豆"], "mins": 9,
     "steps": ["土豆切丝", "泡水去淀粉", "下锅快炒"], "tags": ["辣"]},
]


def _flow(top_k=2, available=None):
    spoken = []
    flow = VoiceFlow(
        sinks={"voice": spoken.append, "screen": lambda m: None},
        recipes=RECIPES,
        available=available or ["番茄", "鸡蛋", "青菜", "土豆"],
        top_k=top_k,
    )
    return flow, spoken


# ---------------------------------------------------------------- 选择分类真源

@pytest.mark.parametrize("text", [
    "开始做这个", "开始做这道", "开始做这道菜", "开始炒", "开炒",
    "开始烹饪", "做吧", "就做它", "做它", "要这个", "就要这个",
    "我选这个", "选这个", "就它了",
])
def test_choice_start_variants(text):
    assert classify_recipe_choice(text, NAMES) == ("start", None), text
    assert classify_intent(text) in ("cook_start", "choose"), (
        text, classify_intent(text))


@pytest.mark.parametrize("text,idx", [
    ("选第一个", 0), ("我选第一个", 0), ("就选第一个", 0),
    ("要第一个", 0), ("吃第一个", 0), ("做第一个", 0), ("就做第一个", 0),
    ("1号", 0), ("一号", 0), ("选第二道", 1), ("吃第二个", 1),
    ("做第二个", 1), ("第二个菜", 1), ("第二道菜", 1),
])
def test_choice_ordinal_variants(text, idx):
    assert classify_recipe_choice(text, NAMES) == ("choose", idx), text
    assert classify_intent(text) == "choose", (text, classify_intent(text))


@pytest.mark.parametrize("text,idx", [
    ("第一个不要", 0), ("第一个不要了", 0), ("不要第一个", 0),
    ("别做第一个", 0), ("不吃第一个", 0), ("不要番茄炒蛋", 0),
    ("第二个不吃了", 1),
])
def test_choice_reject_prefix_and_suffix(text, idx):
    assert classify_recipe_choice(text, NAMES) == ("reject", idx), text


@pytest.mark.parametrize("text", [
    "确认推荐", "确认一下推荐", "看看推荐", "看下推荐", "给我推荐", "出推荐",
    "可以了", "没问题", "都对", "食材没问题", "就这些", "就用这些",
])
def test_confirm_variants_on_both_recipe_and_pool_confirm(text):
    assert classify_recipe_choice(text, NAMES) == ("confirm", None), text
    assert classify_recipe_choice(text, []) == ("confirm", None), text
    assert classify_intent(text) == "choose", (text, classify_intent(text))


@pytest.mark.parametrize("text", [
    "换一道", "换一批", "换一批菜", "再推荐一道", "再推荐几个", "重新推荐",
    "还有其他菜吗", "还有别的菜吗", "还有别的吗", "还有其他推荐吗",
    "换点别的", "再来一个", "换个推荐", "再给我推荐一个", "换成别的", "换道菜",
])
def test_change_variants_share_one_truth(text):
    assert classify_recipe_choice(text, NAMES) == ("change", None), text
    assert classify_recipe_choice(text, []) == ("change", None), text
    assert is_change_dish_command(text) is True, text
    assert classify_intent(text) == "choose", (text, classify_intent(text))


def test_change_dish_never_steals_explicit_step_switches():
    for text, step in (("换到第2步", 2), ("换第3步", 3), ("回到第一步", 1),
                       ("重做第2步", 2), ("改到第三步", 3)):
        assert is_change_dish_command(text) is False, text
        assert cooking.parse_command(text) == ("switch", step), text
        assert classify_intent(text) == "cook_cmd", (text, classify_intent(text))
    # 既有锁定语义不回退：上层消歧靠 is_change_dish_command
    assert cooking.parse_command("换一道") == ("switch", 1)


# ---------------------------------------------------------------- 模式与倾向

def test_mode_and_food_tendency_variants_stay_aligned():
    for text in ("看厨房", "监控厨房", "看看厨房", "厨房巡检"):
        assert classify_mode_command(text) == "patrol", text
    for text in ("烹饪", "烹饪模式", "食谱", "食谱模式", "开炒", "开做", "开始做菜"):
        assert classify_mode_command(text) == "recipe", text
    for text in ("退出", "结束", "关闭", "退出模式", "结束烹饪模式", "结束菜谱模式", "不做了"):
        assert classify_mode_command(text) == "patrol", text
    assert classify_mode_command("结束巡检模式") == "recipe"
    assert classify_mode_command("别结束烹饪模式") is None
    assert classify_mode_command("别结束菜谱模式") is None
    assert is_food_tendency("开始做菜") is True
    assert classify_intent("开始做菜") == "cook_start"
    assert is_food_tendency("开炒") is True
    assert classify_intent("开炒") == "cook_start"


# ---------------------------------------------------------------- 交互核

def test_interaction_variants_and_precision():
    for text in ("不要播报了", "不说了", "暂停", "闭嘴", "别播了", "暂停播报"):
        assert interaction.is_stop_request(text) is True, text
    for text in ("停下", "不用了", "先别继续", "下一步", "换一道"):
        assert interaction.is_stop_request(text) is False, text

    for text in ("为什么推荐第一个", "为啥是第一个", "为什么选第2个",
                 "为啥排第一", "为什么是这道", "为啥选它"):
        assert interaction.is_reason_request(text) is True, text
    for text in ("为什么盐要后放", "下一步", "谢谢", "刚才说什么"):
        assert interaction.is_reason_request(text) is False, text

    for text in ("重新核对", "食材要改", "调整食材", "回食材页", "重新识别食材"):
        assert interaction.is_pool_edit_request(text) is True, text
    for text in ("换一道", "换一批", "别说了"):
        assert interaction.is_pool_edit_request(text) is False, text


def test_option_inquiry_supports_chinese_ordinal_hao_and_name_questions():
    assert interaction.option_indices("第二道菜叫什么") == [1]
    assert interaction.option_indices("二号怎么样") == [1]
    assert interaction.option_indices("两个有什么区别") == []
    for text in ("第二道菜叫什么", "第二个叫什么", "第二个啥菜", "二号怎么样"):
        assert interaction.is_option_inquiry(text) is True, text
    assert interaction.is_option_inquiry("第一个和第二个哪个快") is False


# ---------------------------------------------------------------- 续做连续性

def test_continuity_variants_cover_resume_status_restart_dismiss():
    for text in ("继续上次的菜", "继续做完", "把上次做完", "继续刚才的", "接着做"):
        assert continuity.is_resume_request(text) is True, text
    for text in ("上次做到哪里了", "上次做到哪儿了", "上次进度", "上次做到哪了"):
        assert continuity.is_resume_status_query(text) is True, text
    for text in ("重新做这道菜", "重新来一遍", "重头开始", "重新烹饪", "从头开始"):
        assert continuity.is_restart_request(text) is True, text
    for text in ("取消续做", "不继续了", "清掉上次的"):
        assert continuity.is_resume_dismiss_request(text) is True, text
    for text in ("继续", "继续吧", "接着", "继续下一步"):
        assert continuity.is_resume_request(text) is False, text
    # 活跃做菜时这些仍保留「下一步」旧语义
    for text in ("继续做", "接着做", "接着来"):
        assert continuity.is_continue_next_phrase(text) is True, text


# ---------------------------------------------------------------- 做菜指令

def test_parse_command_variants_and_locked_guards():
    cases = {
        "进度": ("status", None), "进度怎么样": ("status", None),
        "还剩多久": ("status", None), "需要多久": ("status", None),
        "再说一次": ("repeat", None), "再讲一遍": ("repeat", None),
        "重新说一遍": ("repeat", None),
        "回到第一步": ("switch", 1), "回到第1步": ("switch", 1),
        "重做第一步": ("switch", 1), "重做第2步": ("switch", 2),
        "改到第三步": ("switch", 3), "接着来": ("next", None),
    }
    for text, expect in cases.items():
        assert cooking.parse_command(text) == expect, (text, cooking.parse_command(text))
    # 既有否定/重复护栏
    for text, expect in (("停下", ("negated", None)),
                         ("先别继续", ("negated", None)),
                         ("下一步重复", ("next", None)),
                         ("不要辣", ("unknown", None)),
                         ("随便说点什么", ("unknown", None)),
                         ("不用了", ("negated", None))):
        assert cooking.parse_command(text) == expect, text


# ---------------------------------------------------------------- VoiceFlow 状态机

def test_voiceflow_select_aliases_start_chosen_dish_and_keep_offer_idx():
    for phrase, expected_name, option_idx in (
            ("开始做这个", None, None), ("做吧", None, None),
            ("选第一个", "番茄炒蛋", None), ("1号", "番茄炒蛋", None),
            ("第二道菜", None, 1)):
        flow, _ = _flow()
        flow.handle("今天吃什么")
        assert flow.phase == "choosing" and len(flow.dishes) >= 2
        if option_idx is not None:
            want = cooking.dish_name(flow.dishes[option_idx])
        else:
            want = expected_name or cooking.dish_name(flow.dishes[flow._offer_idx])
        r = flow.handle(phrase)
        assert r["phase"] == "cooking" and r["dish"] == want, (phrase, r)
        assert flow.cook is not None and flow.cook.idx == 0


def test_voiceflow_change_batch_reject_and_option_query_do_not_cook():
    flow, _ = _flow(top_k=3)
    flow.handle("今天吃什么")
    first = cooking.dish_name(flow.dishes[0])
    r = flow.handle("换一批")
    assert r["intent"] == "choose" and flow.phase == "choosing"
    assert flow.cook is None
    assert cooking.dish_name(flow.dishes[flow._offer_idx]) != first

    r = flow.handle("其他还有别的菜吗")
    assert flow.phase == "choosing" and flow.cook is None

    r = flow.handle("第一个不要了")
    assert r["intent"] == "choose" and flow.phase == "choosing" and flow.cook is None

    r = flow.handle("第二道菜叫什么")
    assert r["intent"] == "option_info" and flow.cook is None
    assert "第2个" in r["voice"]

    r = flow.handle("确认推荐")
    assert flow.phase == "choosing" and flow.cook is None


def test_voiceflow_cooking_food_tendency_reports_progress_not_reset():
    flow, _ = _flow()
    flow.handle("今天吃什么")
    flow.handle("选第一个")
    assert flow.phase == "cooking" and flow.cook is not None
    cook = flow.cook
    dish_name = cooking.dish_name(cook.dish)
    nxt = flow.handle("下一步")
    assert nxt["intent"] == "cook_cmd" and flow.cook.idx == 1
    for phrase in ("今晚吃什么", "开始做菜", "开炒", "我想做菜"):
        r = flow.handle(phrase)
        assert r["intent"] == "cook_start", (phrase, r)
        assert flow.phase == "cooking" and flow.cook is cook, phrase
        assert cooking.dish_name(flow.cook.dish) == dish_name, phrase
        assert flow.cook.idx == 1, phrase
        assert dish_name in r["voice"], (phrase, r["voice"])


def test_voiceflow_cooking_change_batch_clears_cook_and_rotates():
    flow, _ = _flow()
    flow.handle("今天吃什么")
    flow.handle("选第一个")
    old = cooking.dish_name(flow.cook.dish)
    r = flow.handle("换一批")
    assert r["intent"] == "choose" and flow.phase == "choosing"
    assert flow.cook is None
    new = cooking.dish_name(flow.dishes[flow._offer_idx])
    assert new != old


def test_voiceflow_choosing_ordinal_phrases_all_start_like_ui():
    for phrase, idx in (("我选第一个", 0), ("就选第一个", 0),
                        ("吃第二个", 1), ("第二道菜", 1), ("2号", 1)):
        flow, _ = _flow()
        flow.handle("今天吃什么")
        want = cooking.dish_name(flow.dishes[idx])
        r = flow.handle(phrase)
        assert r["phase"] == "cooking" and r["dish"] == want, (phrase, r)