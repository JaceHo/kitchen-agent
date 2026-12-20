#!/usr/bin/env python3
"""语音顶层编排：意图分类、切模式、选菜后接 CookSession 分步对话（全离线）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitchen.cooking import load_recipes  # noqa: E402
from kitchen.voice_flow import VoiceFlow, classify_intent  # noqa: E402


def _sinks():
    out = {"voice": [], "screen": []}
    return out, {"voice": out["voice"].append, "screen": out["screen"].append}


def test_classify_intent_cook_start_variants():
    for text in ("今天吃什么", "今晚吃啥", "我想做菜", "帮我推荐个菜吧",
                 "来点吃的", "今晚做啥", "看看吃什么"):
        assert classify_intent(text) == "cook_start", (text, classify_intent(text))


def test_classify_intent_cmd_exit_safety_unknown():
    assert classify_intent("下一步") == "cook_cmd"
    assert classify_intent("换第三步") == "cook_cmd"
    assert classify_intent("不做了") == "exit"
    assert classify_intent("我回来了") == "safety"
    assert classify_intent("我出门了") == "safety"
    assert classify_intent("今天不吃什么") == "unknown"
    assert classify_intent("") == "empty"


def test_cook_start_switches_phase_and_recommends():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["西红柿", "鸡蛋"], recipes=load_recipes())
    r = flow.handle("今天吃什么")
    assert r["intent"] == "cook_start" and r["phase"] == "choosing"
    assert r["dishes"], r
    assert "西红柿炒鸡蛋" in r["voice"]
    assert out["voice"], "该轮应播报一句"


def test_empty_inventory_does_not_go_silent():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=[], recipes=load_recipes())
    r = flow.handle("今天吃什么")
    assert r["intent"] == "cook_start" and r["phase"] == "idle"
    assert r["dishes"] == [] and "拍" in r["voice"], r


def test_choose_first_then_step_dialogue():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"], recipes=load_recipes())
    flow.handle("今天吃什么")
    r = flow.handle("第一个")
    assert r["intent"] == "choose" and r["phase"] == "cooking", r
    assert "酸辣土豆丝" in r["dish"], r
    nxt = flow.handle("下一步", now=1.0)
    assert nxt["intent"] == "cook_cmd" and "第1步" in nxt["voice"], nxt
    rep = flow.handle("重复")
    assert "重复" in rep["voice"], rep


def test_choose_by_dish_name():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"], recipes=load_recipes())
    flow.handle("今晚吃什么")
    r = flow.handle("就做酸辣土豆丝")
    assert r["phase"] == "cooking" and "酸辣土豆丝" in r["dish"], r


def test_change_recommendation_stays_choosing():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆", "西红柿", "鸡蛋"],
                     recipes=load_recipes(), top_k=3)
    flow.handle("今天吃什么")
    r = flow.handle("换一道")
    assert r["phase"] == "choosing" and r["intent"] == "choose", r
    assert "看看" in r["voice"], r


def test_cmd_before_start_does_not_claim_cooking():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"], recipes=load_recipes())
    r = flow.handle("下一步")
    assert r["phase"] == "idle" and "今天吃什么" in r["voice"], r


def test_exit_resets_session():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"], recipes=load_recipes())
    flow.handle("今天吃什么")
    flow.handle("第一个")
    assert flow.phase == "cooking"
    r = flow.handle("不做了")
    assert r["intent"] == "exit" and flow.phase == "idle", r
    assert flow.cook is None and flow.dishes == []


def test_safety_is_handed_back_not_taken_over():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"], recipes=load_recipes())
    flow.handle("今天吃什么")
    flow.handle("第一个")
    before = flow.phase
    r = flow.handle("我出门了")
    assert r["intent"] == "safety" and r["handled"] is False, r
    assert flow.phase == before == "cooking", "安全词不改会话、不碰状态机"
    assert r["voice"] == "", "安全词不抢话，交回主流程"
