#!/usr/bin/env python3
"""语音模式 UI：留在主界面顶栏（语音按钮高亮 ON）+ 右侧上下分栏显示用户/AI。"""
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


def test_voice_mode_keeps_main_topbar_and_highlights_voice_btn():
    ui, _ = _make_ui()
    ui.page = "patrol"
    # 普通主页基线：顶栏语音按钮为未激活色
    ui.render()
    base_rects = ui._canvas.rects
    vx, vy, vw, vh = ui.button_rects()["voice_btn"]
    assert any(x == vx and y == vy and w == vw and h == vh and c == board_ui.CARD_LIGHT
               for (x, y, w, h, c) in base_rects)

    ui.omni_state = "active"
    ui.omni_status = "正在听你说…"
    ui.omni_user_text = "为什么先炒鸡蛋？"
    ui.omni_reply = "先炒蛋更容易定型。"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    # 顶栏不变：保留主界面标题/巡检/烹饪/语音/退出，没有另起一套「边做边问」页头
    assert brand.BRAND_NAME in texts
    for label in ("巡检", "烹饪", "语音", "退出", "结束实时问答"):
        assert label in texts, label
    # 语音按钮高亮 + ON 指示
    assert "ON" in texts
    voice_rects = [r for r in ui._canvas.rects
                   if r[0] == vx and r[1] == vy and r[2] == vw and r[3] == vh]
    assert any(c == board_ui.ACCENT for (_x, _y, _w, _h, c) in voice_rects)
    # 右侧上下双栏：上=你（用户话），下=AI 回答
    assert "你" in texts and "AI 回答" in texts
    assert any("为什么先炒鸡蛋" in t for t in texts)
    assert any("先炒蛋更容易定型" in t for t in texts)
    assert "边做边问" in texts
    cards = sorted((y, h) for (x, y, w, h, c) in ui._canvas.rects
                   if x == 396 and w == 228 and c == board_ui.CARD)
    assert len(cards) >= 2
    assert cards[0][0] < cards[-1][0], "用户栏必须在上，AI 回答栏在下"
    # 顶栏热区仍是主界面那套 + 底部结束按钮
    rects = ui.button_rects()
    assert {"tab_patrol", "tab_recipe", "voice_btn", "exit", "omni_stop"} <= set(rects)
    assert ui.hit((vx + 2, vy + 2)) == "voice_btn"


def test_voice_mode_topbar_voice_btn_touch_stops_and_returns_main_screen(tmp_path):
    ui, touch = _make_ui()
    ui.omni_available = True
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["voice_btn"])
    started = []
    stopped = {"n": 0}
    state = {"t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        # Omni 激活后，点顶栏高亮的「语音」按钮应关闭语音模式并回到主界面
        ui.omni_state = "active"
        ui.omni_user_text = "为什么先炒鸡蛋"
        # 先补一次松手沿，再点顶栏「语音」按钮（与真实触摸序列一致）
        touch.events = [(500, 20, False)] + _press(ui.button_rects()["voice_btn"])
        return {"ok": True, "session_id": 41, "mode": "inline"}

    def stop_fn():
        stopped["n"] += 1

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: bool(stopped["n"]) or time.time() - state["t0"] > 8.0,
        **_base_kwargs(
            tmp_path, listen_fn=lambda on_tick=None: "语音模式，为什么先炒鸡蛋",
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=stop_fn,
        ),
    )
    assert started and stopped["n"] == 1
    assert ui.omni_state == "" and ui.omni_reply == "" and ui.omni_user_text == ""
    evs = _events(tmp_path)
    assert any(e["event"] == "omni_stop" and e.get("source") == "voice_btn" for e in evs)
    # 回到主界面：顶栏正常渲染，不再出现语音模式底部结束按钮
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert "结束实时问答" not in texts
    assert not any(t == "ON" for t in texts)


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
    assert ui.omni_user_text == "为什么先炒鸡蛋"
    assert ui.omni_reply == "先热锅再倒油。"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert any("为什么先炒鸡蛋" in t for t in texts)
    assert any("先热锅再倒油" in t for t in texts)
    assert "你" in texts and "AI 回答" in texts