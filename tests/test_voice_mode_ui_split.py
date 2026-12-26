#!/usr/bin/env python3
"""语音模式 UI（三模式合流版）：顶栏保持主界面布局、语音按钮仅高亮（无角标）；
右侧上下显示「你问」（用户）与「灶灵回答」（AI），并保留上一轮问答。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui, brand  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)


def test_voice_mode_keeps_main_topbar_and_shows_user_ai_up_down():
    ui, _ = _make_ui()
    ui.page = "patrol"
    ui.render()
    vx, vy, vw, vh = ui.button_rects()["voice_btn"]
    assert any(x == vx and y == vy and w == vw and h == vh and c == board_ui.CARD_LIGHT
               for (x, y, w, h, c) in ui._canvas.rects)

    ui.omni_state = "active"
    ui.omni_status = "正在听你说…"
    ui.omni_question = "为什么先炒鸡蛋？"
    ui.omni_reply = "先炒蛋更容易定型。"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    # 顶栏不变：沿用主界面标题与按钮（巡检/烹饪/语音/退出），语音按钮只高亮不加 ON 角标
    assert brand.BRAND_NAME in texts
    for label in ("巡检", "烹饪", "语音", "退出",
                  "语音模式", "你问", "灶灵回答"):
        assert label in texts, label
    assert "ON" not in texts
    # 语音按钮高亮 + 右侧上下分栏同时显示用户问题与 AI 回答
    assert any(x == vx and y == vy and w == vw and h == vh and c == board_ui.ACCENT
               for (x, y, w, h, c) in ui._canvas.rects)
    q_y = min(t[1] for t in ui._canvas.texts if "为什么先炒鸡蛋" in t[2])
    a_y = min(t[1] for t in ui._canvas.texts if "先炒蛋更容易定型" in t[2])
    assert q_y < a_y, "「你问」必须在上、「灶灵回答」在下"
    # 顶栏热区仍是主界面那套 + 底部返回按钮
    rects = ui.button_rects()
    assert {"tab_patrol", "tab_recipe", "voice_btn", "exit", "omni_stop"} <= set(rects)
    assert ui.hit((vx + 2, vy + 2)) == "voice_btn"


def test_voice_mode_topbar_tab_switches_and_clears_on_indicator(tmp_path):
    ui, touch = _make_ui()
    ui.page = "patrol"
    ui.omni_available = True
    ui.voice_mode_button = True
    touch.events = _press(ui.button_rects()["voice_btn"])
    started = []
    stopped = {"n": 0}
    state = {"t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        sid = 41
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "text", {"text": "先热锅再倒油。"})
        # 语音模式中直接点顶栏「烹饪」切回烹饪模式
        touch.events = [(500, 20, False)] + _press(ui.button_rects()["tab_recipe"])
        return {"ok": True, "session_id": sid, "mode": "inline"}

    def stop_fn():
        stopped["n"] += 1

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: (bool(started) and stopped["n"] > 0
                           and ui.page == "recipe")
                          or time.time() - state["t0"] > 8.0,
        **_base_kwargs(
            tmp_path, voice_mode_button=True, first_use_guide=False,
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=stop_fn,
        ),
    )
    assert started and started[0]["voice_mode"] is True
    assert stopped["n"] >= 1
    assert ui.omni_state == "" and ui.page == "recipe"
    evs = _events(tmp_path)
    assert any(e["event"] == "omni_stop" and e.get("reason") == "mode_tab"
               for e in evs)
    assert any(e["event"] == "voice_mode_return"
               and e.get("reason") == "mode_tab"
               and e.get("returned_to") == "recipe" for e in evs)
    ui.render()
    main_texts = [t[2] for t in ui._canvas.texts]
    assert not any(t == "ON" for t in main_texts)
    assert "你问" not in main_texts and "灶灵回答" not in main_texts


def test_voice_mode_listen_keeps_last_answer_and_user_message(tmp_path):
    ui, touch = _make_ui()
    ui.omni_available = True
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["voice_btn"])
    started = []
    state = {"t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        sid = 42
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "text", {"text": "先热锅再倒油。"})
        # 回答后服务端回到 listen（等待下一问），屏幕仍应保留上一轮问答
        ctx["on_event"](sid, "listen", {})
        return {"ok": True, "session_id": sid, "mode": "inline"}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: (bool(ui.omni_reply) and ui.omni_status == "正在听你说…")
                          or time.time() - state["t0"] > 8.0,
        **_base_kwargs(
            tmp_path, listen_fn=lambda on_tick=None: "语音模式，为什么先炒鸡蛋",
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started[0]["initial_question"] == "为什么先炒鸡蛋"
    assert ui.omni_question == "为什么先炒鸡蛋"
    assert ui.omni_reply == "先热锅再倒油。"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert any("为什么先炒鸡蛋" in t for t in texts)
    assert any("先热锅再倒油" in t for t in texts)
    assert "你问" in texts and "灶灵回答" in texts