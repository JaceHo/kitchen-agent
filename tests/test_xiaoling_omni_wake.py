#!/usr/bin/env python3
"""「小灵」唤醒 Omni 双向实时语音（2026-12-24）。

覆盖：
- 唤醒词表：「小灵」及 ASR 常见同音变体可识别；「灶灵」仍走本地确定性链路；
  「小灵通/小零食」等普通词不误唤醒；
- 烹饪页常驻语音「小灵，<问题>」直接拉起 Omni，携带当前菜品/步骤/食材/计时/偏好
  与首问，用户不需要重复第二遍；步骤不前进、不播报「没听懂」；
- 裸「小灵」开启 Omni 实时聆听（无首问），模型收到短确认指令；
- 巡检页也能用「小灵」直接拉起 Omni，并带 page=patrol 上下文；
- System prompt 包含步骤进度、独立提醒、家庭偏好与唤醒首问/裸唤醒指令。
"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui, omni_realtime, voice_attention  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)


def _run_voice_case(tmp_path, phrase, *, page="recipe", prefs=None,
                    ui_setup=None):
    ui, touch = _make_ui()
    ui.omni_available = True
    if page == "recipe":
        _recipe_ready(ui)
        touch.events = _press(ui.button_rects()["recipe_step"])
    else:
        ui.page = "patrol"
    if prefs:
        if prefs.get("tags"):
            ui.preferences.add(avoid_tags=prefs["tags"])
        if prefs.get("ingredients"):
            ui.preferences.add(avoid_ingredients=prefs["ingredients"])
    if ui_setup:
        ui_setup(ui)
    q = queue.Queue()
    spoken = []
    started = []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 21, "mode": "inline"}

    def live():
        if not state["sent"]:
            if page == "recipe" and not (ui.cook is not None and ui.cook_step):
                return None
            q.put(phrase)
            state["sent"] = True
        return None

    def done():
        if started:
            return True
        return time.time() - state["t0"] > 8.0

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    return ui, started, spoken, _events(tmp_path)


def test_xiaoling_wake_word_variants_and_guard():
    for phrase, rest in (
        ("小灵", ""),
        ("小灵，排骨焯水用什么水", "排骨焯水用什么水"),
        ("你好小灵，现在怎么做", "现在怎么做"),
        ("小玲 帮我看看火候", "帮我看看火候"),
        ("晓灵，下一步", "下一步"),
    ):
        woke, got = voice_attention.strip_omni_wake_word(phrase)
        assert woke is True, phrase
        assert got == rest, (phrase, got)
        assert voice_attention.is_omni_wake_word(phrase), phrase
    for phrase in ("灶灵，下一步", "小灵通", "小零食", "我.", "I."):
        assert voice_attention.is_omni_wake_word(phrase) is False, phrase
    # 通用 strip_wake_word 也要剥掉「小灵」，避免本地 parse_command 残留唤醒词
    assert voice_attention.strip_wake_word("小灵，下一步") == (True, "下一步")


def test_ui_xiaoling_with_question_starts_omni_with_full_context(tmp_path):
    ui, started, spoken, evs = _run_voice_case(
        tmp_path, "小灵，这个水用什么水", prefs={"tags": ["辣"], "ingredients": ["香菜"]})
    assert started, "说「小灵，问题」必须直接拉起 Omni"
    ctx = started[0]
    assert ctx["initial_question"] == "这个水用什么水"
    assert ctx["page"] == "recipe"
    assert ctx["dish"] == "计时菜A"
    assert ctx["step"] == "下锅"
    assert ctx["ingredients"] == ["鸡蛋"]
    assert ctx["steps"] == ["下锅", "炒匀", "装盘"]
    assert ctx["step_index"] == 1 and ctx["step_total"] == 3
    assert "计时" in str(ctx.get("timer", ""))
    assert ctx["preferences"]["tags"] == ["辣"]
    assert ctx["preferences"]["ingredients"] == ["香菜"]
    assert ctx["trigger"] == "wake" and ctx["wake_word"] == "小灵"
    assert ui.cook_idx == 1, "唤醒问问题不得推进菜谱步骤"
    assert ui.omni_state in ("connecting", "active")
    assert "小灵已唤醒" in ui.recipe_status
    wakes = [e for e in evs if e["event"] == "voice_wake"]
    assert wakes and wakes[0].get("wake") == "小灵" and wakes[0].get("ok") is True
    assert wakes[0].get("has_followup") is True
    ai_req = [e for e in evs if e["event"] == "voice_ai_request"]
    assert ai_req and ai_req[0].get("trigger") == "wake" and ai_req[0].get("ok") is True
    omni = [e for e in evs if e["event"] == "omni_start"]
    assert omni and omni[0].get("trigger") == "voice_wake"
    assert omni[0].get("has_initial_question") is True
    assert not any("没听懂" in s for s in spoken), spoken
    assert not any("我在。直接说" in s for s in spoken), spoken


def test_ui_bare_xiaoling_opens_omni_listening_without_initial_question(tmp_path):
    ui, started, spoken, evs = _run_voice_case(tmp_path, "小灵")
    assert started, "裸「小灵」应直接开启 Omni 双向实时聆听"
    ctx = started[0]
    assert not ctx.get("initial_question"), ctx
    assert ctx["trigger"] == "wake" and ctx["wake_word"] == "小灵"
    assert ctx["dish"] == "计时菜A" and ctx["step"] == "下锅"
    assert "小灵已唤醒" in ui.recipe_status and "我在听" in ui.recipe_status
    omni = [e for e in evs if e["event"] == "omni_start"]
    assert omni and omni[0].get("trigger") == "voice_wake"
    assert omni[0].get("has_initial_question") is False
    assert not any("我在。直接说" in s for s in spoken), spoken


def test_ui_xiaoling_works_on_patrol_page_with_patrol_context(tmp_path):
    ui, started, spoken, evs = _run_voice_case(
        tmp_path, "小灵，巡检模式下灶台有烟怎么办", page="patrol")
    assert started, "巡检页也应用「小灵」直接唤醒 Omni"
    ctx = started[0]
    assert ctx["page"] == "patrol"
    assert ctx["initial_question"] == "巡检模式下灶台有烟怎么办"
    assert ctx["trigger"] == "wake" and ctx["wake_word"] == "小灵"
    omni = [e for e in evs if e["event"] == "omni_start"]
    assert omni and omni[0].get("trigger") == "voice_wake"


def test_ui_manual_voice_button_xiaoling_starts_omni(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["voice_btn"])
    started = []
    state = {"t0": time.time()}

    def listen(on_tick=None):
        return "小灵，排骨焯水用什么水"

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 22, "mode": "inline"}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: bool(started) or time.time() - state["t0"] > 8.0,
        **_base_kwargs(
            tmp_path, listen_fn=listen,
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started and started[0]["initial_question"] == "排骨焯水用什么水"
    assert started[0]["trigger"] == "wake"


def test_prompt_xiaoling_wake_context_and_bare_wake_brief():
    base = {
        "page": "recipe", "dish": "冬瓜排骨汤", "step": "排骨焯水",
        "steps": ["排骨焯水", "下冬瓜", "调味"],
        "step_index": 0, "step_total": 3,
        "ingredients": ["排骨", "冬瓜"],
        "timer": "本步计时进行中，还剩约2分钟",
        "reminder": "独立提醒还剩约1分钟",
        "preferences": {"tags": ["清淡"], "ingredients": ["香菜"]},
        "trigger": "wake", "wake_word": "小灵",
    }
    prompt = omni_realtime.build_system_prompt({
        **base, "initial_question": "这个水用什么水"})
    assert prompt.startswith("You are a helpful assistant.\n")
    assert "当前菜：冬瓜排骨汤" in prompt and "当前步骤：排骨焯水" in prompt
    assert "当前步骤进度：第1步/共3步" in prompt
    assert "独立提醒还剩约1分钟" in prompt
    assert "家庭口味：偏好/清淡；避开/香菜" in prompt
    assert "用户刚通过语音问了：这个水用什么水" in prompt
    assert "唤醒词「小灵」" in prompt and "不要要求用户重复" in prompt

    bare = omni_realtime.build_system_prompt(base)
    assert "唤醒词「小灵」" in bare
    assert "我在，你说" in bare and "保持聆听" in bare
    assert "initial" not in bare.lower()
