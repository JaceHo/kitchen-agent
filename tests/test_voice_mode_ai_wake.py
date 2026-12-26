#!/usr/bin/env python3
"""「语音模式」/「小灵」同音变体任意模式唤醒 Omni（2026-12-26）。

覆盖：
- 「语音模式 / 打开语音模式 / 语音模式，<问题>」不再被「模式」后缀误判为菜谱模式；
- 手动点「语音」、常驻监听（菜谱/巡检）、休眠熄屏下都能唤醒进入 Omni；
- 「小灵」更多 ASR 同音变体（小琳/晓霖/小麟/晓林 等）仍不误唤醒「小灵通/小零食」。
"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui, recipe_qa, voice_attention, voice_flow  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)


def test_voice_mode_units_not_recipe_and_recognized():
    for phrase in ("语音模式", "打开语音模式", "进入语音模式", "切换到语音模式",
                   "语音模式吧", "语音模试", "语因模式", "语音问答"):
        assert recipe_qa.is_explicit_ai_request(phrase), phrase
        assert voice_attention.strip_voice_mode_wake(phrase) == (True, ""), phrase
        assert voice_flow.classify_mode_command(phrase) is None, (
            phrase, voice_flow.classify_mode_command(phrase))
    assert voice_attention.strip_voice_mode_wake("语音模式，为什么先炒鸡蛋") == (
        True, "为什么先炒鸡蛋")
    # 原有菜谱模式分类不受影响
    assert voice_flow.classify_mode_command("菜谱模式") == "recipe"
    assert voice_flow.classify_mode_command("烹饪模式") == "recipe"


def test_xiaoling_more_asr_homophones_and_guard():
    for phrase, rest in (
        ("小琳", ""),
        ("晓琳，排骨焯水用什么水", "排骨焯水用什么水"),
        ("小霖", ""),
        ("晓霖 帮我看看火候", "帮我看看火候"),
        ("小麟，帮我看看火候", "帮我看看火候"),
        ("晓麟，现在怎么做", "现在怎么做"),
        ("晓林", ""),
    ):
        woke, got = voice_attention.strip_omni_wake_word(phrase)
        assert woke is True and got == rest, (phrase, woke, got)
    for bad in ("小灵通", "小零食", "我.", "I."):
        woke, _rest = voice_attention.strip_omni_wake_word(bad)
        assert woke is False, bad


def _manual_case(tmp_path, phrase):
    ui, touch = _make_ui()
    ui.omni_available = True
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["voice_btn"])
    started = []
    state = {"t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 31, "mode": "inline"}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: bool(started) or time.time() - state["t0"] > 8.0,
        **_base_kwargs(
            tmp_path, listen_fn=lambda on_tick=None: phrase,
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    return ui, started, _events(tmp_path)


def test_manual_voice_button_voice_mode_enters_omni(tmp_path):
    for idx, phrase in enumerate(("语音模式", "打开语音模式", "语音模式，为什么先炒鸡蛋")):
        sub = tmp_path / f"manual_{idx}"
        sub.mkdir()
        ui, started, evs = _manual_case(sub, phrase)
        assert started, f"手动语音「{phrase}」应启动 Omni"
        assert started[0]["trigger"] == "wake"
        assert started[0]["wake_word"] == "语音模式"
        if "为什么" in phrase:
            assert started[0]["initial_question"] == "为什么先炒鸡蛋"
        else:
            assert "initial_question" not in started[0], started[0]
        assert any(e["event"] == "omni_start" and e.get("trigger") == "voice_wake"
                   and e.get("wake") == "语音模式" for e in evs)
        assert not any(e["event"] == "omni_blocked" and e.get("reason") == "voice_busy"
                       for e in evs), phrase
        assert "语音模式已开启" in ui.recipe_status


def _ambient_case(tmp_path, phrase, page="recipe"):
    ui, _ = _make_ui()
    ui.omni_available = True
    if page == "recipe":
        _recipe_ready(ui)
    else:
        ui.page = "patrol"
    ui.render()
    q = queue.Queue()
    q.put(phrase)
    started = []
    state = {"t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 32, "mode": "inline"}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: bool(started) or time.time() - state["t0"] > 8.0,
        **_base_kwargs(
            tmp_path, voice_queue=q,
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    return ui, started, _events(tmp_path)


def test_ambient_voice_mode_enters_omni_in_recipe_and_patrol(tmp_path):
    cases = (
        ("recipe", "语音模式", "", "语音模式"),
        ("patrol", "语音模式，为什么先炒鸡蛋", "为什么先炒鸡蛋", "语音模式"),
        ("patrol", "小琳，为什么先炒鸡蛋", "为什么先炒鸡蛋", "小灵"),
    )
    for idx, (page, phrase, expect_q, wake_label) in enumerate(cases):
        sub = tmp_path / f"ambient_{idx}"
        sub.mkdir()
        ui, started, evs = _ambient_case(sub, phrase, page=page)
        assert started, f"{page} 页常驻语音「{phrase}」应直接进入 Omni"
        assert started[0]["trigger"] == "wake"
        assert started[0]["wake_word"] == wake_label
        if expect_q:
            assert started[0]["initial_question"] == expect_q, started[0]
        assert started[0].get("page") == page
        assert not any(e["event"] == "voice_mode_switch" for e in evs), phrase
        assert not any(e["event"] == "ignored_asleep" for e in evs), phrase
        assert any(e["event"] == "omni_start" and e.get("trigger") == "voice_wake"
                   for e in evs)


def test_sleeping_board_voice_mode_wakes_and_enters_omni(tmp_path):
    from test_power_sleep import _make_ui as _power_make_ui
    for idx, phrase in enumerate(("语音模式", "小琳，为什么先炒鸡蛋")):
        sub = tmp_path / f"sleep_{idx}"
        sub.mkdir()
        ui, _disp, _touch = _power_make_ui()
        ui.page = "patrol"
        ui.omni_available = True
        ui.render()
        q = queue.Queue()
        started = []
        state = {"sent": False, "t0": time.time()}

        def start_fn(ctx):
            started.append(dict(ctx))
            return {"ok": True, "session_id": 33, "mode": "inline"}

        def need_exit():
            if ui.power_state == "sleep" and not state["sent"]:
                state["sent"] = True
                q.put(phrase)
            return bool(started) or time.time() - state["t0"] > 8.0

        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            need_exit=need_exit,
            **{
                **_base_kwargs(
                    sub, voice_queue=q,
                    sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
                    omni_start_fn=start_fn, omni_stop_fn=lambda: None,
                ),
                "idle_dim_sec": 0.12, "idle_sleep_sec": 0.25,
            },
        )
        assert started, f"休眠中「{phrase}」应唤醒并进入 Omni"
        assert ui.power_state == "active"
        assert started[0]["trigger"] == "wake"
        evs = _events(sub)
        assert any(e["event"] == "power_wake" and e.get("reason") == "voice" for e in evs)
        assert not any(e["event"] == "voice_heard" and e.get("asleep")
                       for e in evs if "语音模式" in str(e.get("text", "")))