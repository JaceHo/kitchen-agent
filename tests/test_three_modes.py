#!/usr/bin/env python3
"""三模式（巡检/烹饪/语音）：语音模式主屏右栏、上下文记忆、自动返回与首用引导。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import audit_log, board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts = []
        self.rects = []

    def draw_rect(self, x, y, w, h, color, thickness=-1):
        if x == 0 and y == 0 and w == self.w and h == self.h:
            self.texts.clear()
            self.rects.clear()
        self.rects.append((x, y, w, h, color))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, x, y, img):
        pass

    def save(self, path):
        Path(path).write_bytes(b"fake")


class _ImageMod:
    Color = _Color
    Image = _Canvas

    @staticmethod
    def load_font(name, path, size=22):
        return None

    @staticmethod
    def set_default_font(name):
        return None

    @staticmethod
    def load(path):
        return object() if Path(path).exists() else None


class _Disp:
    def __init__(self):
        self.last = None

    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        self.last = c


class _Touch:
    def __init__(self):
        self.events = []

    def read(self):
        return self.events.pop(0) if self.events else (0, 0, False)


def _make_ui():
    disp, touch = _Disp(), _Touch()

    class Display:
        @staticmethod
        def Display():
            return disp

    class Touchscreen:
        @staticmethod
        def TouchScreen():
            return touch

    ui = board_ui.KitchenUI(_maix=(Display, _ImageMod, Touchscreen, None))
    ui._ensure()
    ui._touch = touch
    return ui, touch


def _press(pt):
    return [(pt[0], pt[1], True), (pt[0], pt[1], False)]


def _events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()
            if x]


def _kwargs(tmp_path, **extra):
    kw = dict(
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        targets=[{"id": "stove", "label": "灶台"}],
        sinks={"log_only": lambda m: None},
        live_interval=0.02, live_frame_fn=lambda: None,
        capture_fn=None,
    )
    kw.pop("capture_fn", None)
    kw.update(extra)
    return kw


def test_voice_mode_button_context_memory_and_return(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.risk = "warn"
    ui.summary = "检测到灶台有明火，正在持续观察"
    audit_log.append_audit(tmp_path / "audit.jsonl", {
        "ts": time.time() - 120, "kind": "patrol", "action": "alert",
        "title": "巡检提醒 · 灶台明火", "summary": "检测到灶台明火"})
    ui.voice_history = [{"role": "user", "text": "刚才巡检怎么样",
                         "turn": 1, "ts": time.time() - 60}]
    touch.events = _press(ui.button_rects()["voice_btn"])
    started, stopped = [], {"done": False}

    def start_fn(ctx):
        started.append(dict(ctx))
        sid = 21
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "text", {"text": "刚才巡检有一次明火提醒。"})
        # 松手后点底部「返回…」按钮（omni_stop 热区中心）
        touch.events = [(0, 0, False), (100, 420, True), (100, 420, False)]
        return {"ok": True, "session_id": sid, "mode": "inline"}

    def stop_fn():
        stopped["done"] = True

    t0 = time.time()
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: ((bool(started) and stopped["done"])
                           or time.time() - t0 > 5.0),
        **_kwargs(tmp_path, voice_mode_button=True, first_use_guide=False,
                  omni_start_fn=start_fn, omni_stop_fn=stop_fn,
                  sinks={"voice_callout": lambda m: None,
                         "log_only": lambda m: None}))
    assert started, "板端顶栏「语音」应直达语音模式"
    ctx = started[0]
    assert ctx["voice_mode"] is True and ctx["return_page"] == "recipe"
    assert "明火" in ctx.get("patrol", "")
    assert any("灶台明火" in r for r in ctx.get("recent_records", []))
    assert any("刚才巡检怎么样" in c for c in ctx.get("recent_chat", []))
    assert ui.page == "recipe" and ui.omni_state == ""
    assert any(r.get("role") == "assistant" and "明火" in r.get("text", "")
               for r in ui.voice_history)
    events = _events(tmp_path)
    names = [e["event"] for e in events]
    assert "omni_start" in names and "omni_text" in names
    assert "voice_mode_return" in names and "omni_stop" in names
    evs = {e["event"]: e for e in events}
    assert evs["omni_start"]["voice_mode"] is True
    assert evs["omni_start"]["return_to"] == "recipe"
    assert evs["voice_mode_return"]["returned_to"] == "recipe"


def test_voice_mode_auto_returns_to_previous_mode(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["voice_btn"])
    started, stopped = [], {"done": False}

    def start_fn(ctx):
        started.append(1)
        sid = 22
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "text", {"text": "先热锅再倒油。"})
        return {"ok": True, "session_id": sid, "mode": "inline"}

    def stop_fn():
        stopped["done"] = True

    t0 = time.time()
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: ((bool(started) and stopped["done"])
                           or time.time() - t0 > 8.0),
        **_kwargs(tmp_path, voice_mode_button=True, first_use_guide=False,
                  omni_auto_return_sec=0.2,
                  omni_start_fn=start_fn, omni_stop_fn=stop_fn,
                  sinks={"voice_callout": lambda m: None,
                         "log_only": lambda m: None}))
    assert started and stopped["done"], "空闲超时应自动结束语音模式"
    assert ui.page == "recipe" and ui.omni_state == ""
    events = _events(tmp_path)
    auto = [e for e in events if e["event"] == "omni_auto_return"]
    ret = [e for e in events if e["event"] == "voice_mode_return"]
    assert auto and auto[0]["returned_to"] == "recipe"
    assert ret and ret[0]["reason"] == "auto_timeout"
    assert ret[0]["returned_to"] == "recipe"


def test_voice_mode_topbar_tab_switches_mode_directly(tmp_path):
    ui, touch = _make_ui()
    ui.page = "patrol"
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["voice_btn"])
    started, stopped = [], {"done": False}

    def start_fn(ctx):
        started.append(1)
        sid = 23
        ctx["on_event"](sid, "ready", {})
        # 语音模式中直接点顶栏「烹饪」切回烹饪模式
        touch.events = [(0, 0, False)] + _press(ui.button_rects()["tab_recipe"])
        return {"ok": True, "session_id": sid, "mode": "inline"}

    def stop_fn():
        stopped["done"] = True

    t0 = time.time()
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: ((bool(started) and stopped["done"]
                            and ui.page == "recipe")
                           or time.time() - t0 > 8.0),
        **_kwargs(tmp_path, voice_mode_button=True, first_use_guide=False,
                  omni_start_fn=start_fn, omni_stop_fn=stop_fn,
                  sinks={"voice_callout": lambda m: None,
                         "log_only": lambda m: None}))
    assert ui.page == "recipe" and ui.omni_state == ""
    events = _events(tmp_path)
    assert any(e["event"] == "voice_mode_return"
               and e["reason"] == "mode_tab"
               and e["returned_to"] == "recipe" for e in events)
    assert any(e["event"] == "page_view"
               and e.get("source") == "voice_mode_tab" for e in events)


def test_first_use_guide_shows_once_and_dismisses_without_clicking_through(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"
    started = []
    touch.events = [(10, 470, True), (10, 470, False)]

    def start_fn(ctx):
        started.append(1)
        return {"ok": True, "session_id": 24, "mode": "inline"}

    t0 = time.time()
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: (any(e["event"] == "first_use_guide_dismissed"
                               for e in _events(tmp_path))
                           or time.time() - t0 > 6.0),
        **_kwargs(tmp_path, first_use_guide=True, voice_mode_button=True,
                  omni_start_fn=start_fn, omni_stop_fn=lambda: None,
                  sinks={"voice_callout": lambda m: None,
                         "log_only": lambda m: None}))
    assert not started, "首用引导上的触摸只关闭引导，不应穿透点击底层按钮"
    assert ui.first_use_visible is False
    assert (tmp_path / "first_use_seen.json").exists()
    events = _events(tmp_path)
    assert any(e["event"] == "first_use_guide_shown" for e in events)
    assert any(e["event"] == "first_use_guide_dismissed" for e in events)

    # 同一数据目录第二次启动：不再弹引导
    before = sum(1 for e in _events(tmp_path)
                 if e["event"] == "first_use_guide_shown")
    ui2, _ = _make_ui()
    ui2.page = "patrol"
    t1 = time.time()
    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: time.time() - t1 > 0.25,
        **_kwargs(tmp_path, first_use_guide=True, voice_mode_button=True,
                  omni_start_fn=start_fn, omni_stop_fn=lambda: None,
                  sinks={"voice_callout": lambda m: None,
                         "log_only": lambda m: None}))
    after = sum(1 for e in _events(tmp_path)
                if e["event"] == "first_use_guide_shown")
    assert after == before == 1


def test_voice_mode_described_as_contextual_free_qa():
    """语音模式与巡检/烹饪并列，描述统一为「带上下文的 AI 自由问答」。"""
    from kitchen import brand, omni_realtime

    assert brand.SKILL_VOICE_NAME == "语音模式"
    assert brand.SKILL_VOICE_DESC == "带上下文的 AI 自由问答"
    assert "语音模式（带上下文的 AI 自由问答）" in brand.BRAND_DESC_ZH
    assert "带上下文的 AI 自由问答" in brand.BRAND_PITCH

    prompt = omni_realtime.build_system_prompt({
        "voice_mode": True, "return_page": "recipe", "page": "recipe"})
    assert "语音模式（带上下文的 AI 自由问答）" in prompt
    assert "任何问题" in prompt and "上下文" in prompt
    assert "临时" not in prompt and "只回答厨房" not in prompt
    assert "当前处于语音模式（带上下文的 AI 自由问答）" in prompt

    ui, _ = _make_ui()
    ui.omni_state = "active"
    ui.omni_status = "正在听你说…"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("自由问答" in t for t in texts), texts
    assert not any("问灶灵" in t or "边做边问" in t for t in texts)

    ui2, _ = _make_ui()
    ui2.first_use_visible = True
    ui2.render()
    guide_texts = [t[2] for t in ui2._disp.last.texts]
    assert any("带上下文的 AI 自由问答" in t for t in guide_texts), guide_texts
