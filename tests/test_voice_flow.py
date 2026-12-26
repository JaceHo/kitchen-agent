#!/usr/bin/env python3
"""语音顶层编排：意图分类、切模式、选菜后接 CookSession 分步对话（全离线）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitchen.cooking import load_recipes  # noqa: E402
from kitchen.voice_flow import (  # noqa: E402
    VoiceFlow, classify_intent, classify_mode_command, is_food_tendency)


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


def test_food_tendency_phrases_unify_recipe_mode_and_cook_start():
    """用户列出的找饭吃/做饭倾向口语：同一真源同时命中烹饪模式与 cook_start。"""
    positives = (
        "今晚吃什么？", "今天吃什么？", "早餐吃什么？", "午餐吃什么？",
        "晚餐吃什么？", "早上吃什么？", "吃点什么呢？", "想吃点东西。",
        "做点什么吃呢？", "想吃点啥", "做点啥吃", "今天做点什么吃",
        "晚上吃什么", "夜宵吃什么", "来点吃的", "弄点吃的", "推荐个菜",
        "随便做点什么吃的", "看看有啥吃的", "我饿了", "有点饿了",
    )
    for text in positives:
        assert is_food_tendency(text) is True, (text, "tendency")
        assert classify_mode_command(text) == "recipe", (text, "mode")
        assert classify_intent(text) == "cook_start", (text, "intent")


def test_food_tendency_guardrails_do_not_hijack_negation_or_noise():
    for text in (
        "不要切菜谱", "别巡检", "今天不吃什么", "不吃东西", "不想吃东西",
        "我不想做菜", "别做菜", "吃过了", "吃完了", "吃饱了", "刚吃过",
        "吃不下", "没胃口", "我不饿", "吃点药", "去拿点东西",
        "今天天气不错", "随便聊聊", "", "   ",
    ):
        assert is_food_tendency(text) is False, (text, "tendency")
        if text.strip() in ("", "不做了"):
            continue
        assert classify_mode_command(text) is None, (text, "mode")
        assert classify_intent(text) == "unknown", (text, "intent")
    # 显式退出/模式口令优先级不受新倾向识别影响
    assert classify_mode_command("结束菜谱模式") == "patrol"
    assert classify_mode_command("结束巡检模式") == "recipe"
    assert classify_mode_command("不做了") == "patrol"
    assert classify_intent("我出门了") == "safety"
    assert classify_intent("我回来了") == "safety"


def test_food_tendency_variants_start_recommendation_in_voice_flow():
    for phrase in ("想吃点东西", "做点什么吃呢？", "早餐吃什么？"):
        out, sinks = _sinks()
        flow = VoiceFlow(sinks=sinks, available=["西红柿", "鸡蛋"],
                         recipes=load_recipes())
        r = flow.handle(phrase)
        assert r["intent"] == "cook_start" and r["phase"] == "choosing", r
        assert r["dishes"] and "西红柿炒鸡蛋" in r["voice"], r
        assert out["voice"], phrase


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


def test_live_inventory_recommends_from_captured_frame():
    out, sinks = _sinks()
    # 现场抓帧识别到土豆 → 用它推荐（不是静态 available）
    flow = VoiceFlow(sinks=sinks, available=["鸡蛋"],
                     inventory_fn=lambda: {"ingredients": ["土豆"],
                                           "sources": 1, "failed": 0},
                     recipes=load_recipes())
    r = flow.handle("今天吃什么")
    assert r["phase"] == "choosing", r
    assert r["inventory"]["live"] is True and r["inventory"]["sources"] == 1, r
    assert "酸辣土豆丝" in r["voice"], r  # 用现场土豆，不是静态鸡蛋
    assert "刚拍的台面" in r["voice"], r


def test_live_inventory_failure_falls_back_to_static():
    out, sinks = _sinks()
    def boom():
        raise RuntimeError("camera busy")
    flow = VoiceFlow(sinks=sinks, available=["土豆"], inventory_fn=boom,
                     recipes=load_recipes())
    r = flow.handle("今天吃什么")
    assert r["phase"] == "choosing", r
    assert "酸辣土豆丝" in r["voice"], r  # 回退静态食材仍能推荐
    inv = r["inventory"]
    assert inv["live"] is False and inv["failed"] == 1 and inv["error"] == "RuntimeError", inv
    assert "现有食材" in r["voice"], r  # 如实标注来路


def test_live_inventory_empty_falls_back_with_honest_tag():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["西红柿", "鸡蛋"],
                     inventory_fn=lambda: {"ingredients": [], "sources": 1, "failed": 1},
                     recipes=load_recipes())
    r = flow.handle("今天吃什么")
    assert "西红柿炒鸡蛋" in r["voice"], r
    assert r["inventory"].get("empty_fallback") is True, r
    assert "现有食材" in r["voice"], r


def test_make_live_inventory_helper_wires_capture_to_recognize(monkeypatch):
    from kitchen import cooking
    from kitchen.voice_flow import make_live_inventory
    calls = {"capture": 0, "recognize": 0}

    def fake_capture():
        calls["capture"] += 1
        return "frame.png"

    def fake_inventory(paths, **kw):
        calls["recognize"] += 1
        assert paths == ["frame.png"], paths  # 抓的帧确实进了盘点
        return {"ingredients": ["土豆"], "sources": 1, "failed": 0}

    monkeypatch.setattr(cooking, "inventory_from_photos", fake_inventory)
    inv_fn = make_live_inventory(fake_capture, prepare=False)
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, inventory_fn=inv_fn, recipes=load_recipes())
    r = flow.handle("今天吃什么")
    assert calls == {"capture": 1, "recognize": 1}, calls
    assert r["inventory"]["live"] is True and "酸辣土豆丝" in r["voice"], r


def test_classify_mode_command_user_examples_and_variants():
    for text in ("巡检", "开始巡检", "巡检模式", "巡检一下", "这巡检。", "切换到巡检"):
        assert classify_mode_command(text) == "patrol", (text, classify_mode_command(text))
    for text in ("烹饪", "烹饪模式", "开始烹饪", "切换到烹饪", "切到烹饪模式",
                 "菜谱", "菜谱模式", "开始菜谱", "今天吃什么", "今晚吃什么",
                 "想吃点什么", "打开菜谱", "爱股模式"):
        assert classify_mode_command(text) == "recipe", (text, classify_mode_command(text))
    # 显式结束/退出优先于子串：结束烹饪模式（以及旧别名菜谱模式/退出菜谱）必须回巡检
    for text in ("结束烹饪模式", "退出烹饪", "退出烹饪模式",
                 "结束菜谱模式", "退出菜谱", "退出菜谱模式", "关闭做菜", "不做了",
                 "结束模式", "从菜谱切到巡检", "从烹饪切到巡检"):
        assert classify_mode_command(text) == "patrol", (text, classify_mode_command(text))
    assert classify_mode_command("结束巡检模式") == "recipe"
    assert classify_mode_command("从巡检切到菜谱") == "recipe"
    assert classify_mode_command("从巡检切到烹饪") == "recipe"
    # 否定/无关闲聊/空不猜；ASR 截断尾「模式。」不能反向切回烹饪
    for text in ("不要切菜谱", "别巡检", "今天天气不错", "我出门了", "",
                 "   ", "模式", "模式。", "的模式。", "个模式", "切换模式"):
        assert classify_mode_command(text) is None, (text, classify_mode_command(text))


def test_classify_mode_command_ambient_rejects_tts_echo_and_noise():
    # 常驻监听里实测出现过的 TTS 回声/噪声碎片：绝不能当切页口令再念一遍
    for text in ("巡检提醒药品瓶罐。", "巡检醒。", "巡检提醒。",
                 "我就在巡检模式呢，灶台和水槽都盯着。", "全接提醒出听面"):
        assert classify_mode_command(text, ambient=True) is None, text
    # 明确口令仍照常识别
    for text, want in (("巡检", "patrol"), ("开始巡检", "patrol"),
                       ("巡检模式", "patrol"), ("回到巡检模式", "patrol"),
                       ("烹饪模式", "recipe"), ("今天吃什么", "recipe"),
                       ("开始做菜", "recipe"), ("开始做菜吧", "recipe"),
                       ("结束烹饪模式", "patrol"),
                       ("退出做菜", "patrol"), ("结束做菜", "patrol"),
                       ("关闭做菜", "patrol"), ("取消做菜", "patrol"),
                       ("退出做饭", "patrol"), ("不做菜了", "patrol"),
                       ("不做饭了", "patrol"), ("不做了", "patrol")):
        assert classify_mode_command(text, ambient=True) == want, text
    # 常驻监听不被无关短噪声切走：裸「结束/退出」仍由页面动作/手动语音兜底
    for text in ("结束了。", "退出了。", "不做了嘛呢"):
        assert classify_mode_command(text, ambient=True) in (None, "patrol"), text
