#!/usr/bin/env python3
"""顶部 USER/OK 硬件键：改为亮屏/熄屏切换，不再退出应用。"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h

    def draw_rect(self, *a, **k):
        pass

    def draw_string(self, *a, **k):
        pass

    def draw_image(self, *a, **k):
        pass

    def save(self, path):
        Path(path).write_bytes(b"fake")


class _ImageMod:
    Color = _Color
    Image = _Canvas

    @staticmethod
    def load_font(*a, **k):
        return None

    @staticmethod
    def set_default_font(*a, **k):
        return None

    @staticmethod
    def load(path):
        return None


class _Disp:
    def __init__(self, backlight=61.5):
        self._bl = float(backlight)
        self.bl_history = []

    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        pass

    def get_backlight(self):
        return self._bl

    def set_backlight(self, val):
        self._bl = float(val)
        self.bl_history.append(self._bl)


class _Touch:
    def __init__(self):
        self.events = []

    def read(self):
        if self.events:
            return self.events.pop(0)
        return (0, 0, False)


def _make_ui():
    disp = _Disp(61.5)
    touch = _Touch()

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
    return ui, disp, touch


def _events(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()
            if x.strip()]


def test_install_hw_key_listener_press_only_and_clears_exit_flag():
    calls = []
    exit_flags = []
    holder = {}

    class FakeState:
        KEY_PRESSED = 1
        KEY_RELEASED = 0

    class FakeKey:
        def __init__(self, cb):
            holder["cb"] = cb
            holder["obj"] = self

    class FakeKeyMod:
        State = FakeState
        Key = FakeKey

    class FakeApp:
        @staticmethod
        def set_exit_flag(val):
            exit_flags.append(val)

    obj = board_ui.hw_key_mod.install_hw_key_listener(
        calls.append, key_mod=FakeKeyMod, app_mod=FakeApp)
    assert obj is holder["obj"]
    holder["cb"](352, 1)          # KEY_PRESSED → 一次切换请求
    assert calls == [352]
    assert exit_flags == [False]  # 默认退出标志被清掉
    holder["cb"](352, 0)          # KEY_RELEASED 不触发
    holder["cb"](352, 2)          # KEY_LONG_PRESSED 不触发
    assert calls == [352]


def test_ui_loop_hw_key_toggles_screen_without_exiting(tmp_path, monkeypatch):
    ui, disp, _touch = _make_ui()
    ui.page = "recipe"   # 暂停巡检，专测硬件键与闲时省电的交互
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    hooks = {"press": None, "closed": 0}

    class FakeKeyObj:
        def close(self):
            hooks["closed"] += 1

    def fake_install(on_press, **_kw):
        hooks["press"] = on_press
        return FakeKeyObj()

    monkeypatch.delenv("KITCHEN_HW_KEY", raising=False)
    monkeypatch.setattr(board_ui.hw_key_mod, "install_hw_key_listener", fake_install)

    phase = {"stage": 0, "t0": time.time(), "slept_at": 0.0, "timed_out": False}

    def need_exit():
        now = time.time()
        if phase["stage"] == 0:
            phase["stage"] = 1
            hooks["press"](352)                 # 按一下：主动熄屏
        elif phase["stage"] == 1 and ui.power_state == "sleep":
            phase["slept_at"] = now
            phase["stage"] = 2
        elif phase["stage"] == 2 and now - phase["slept_at"] > 0.45:
            # 超过 idle_sleep_sec=0.25 也不得被自动唤醒（手动熄屏要保持）
            phase["stage"] = 3
            hooks["press"](352)                 # 再按一下：亮屏
        elif phase["stage"] == 3 and ui.power_state == "active":
            phase["stage"] = 4
            return True
        if now - phase["t0"] > 5.0:
            phase["timed_out"] = True
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: str(frame),
        lambda p: {"risk": "safe", "normal": True, "hazards": [],
                   "summary": "无异常", "confidence": "高", "person_present": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={}, need_exit=need_exit,
        idle_dim_sec=0.12, idle_sleep_sec=0.25,
        background_patrol=False,
    )

    assert phase["timed_out"] is False and phase["stage"] == 4
    assert hooks["closed"] == 1
    ev = _events(tmp_path / "ui_events.jsonl")
    assert any(e["event"] == "hw_key_bound" for e in ev)
    toggles = [e for e in ev if e["event"] == "hw_key_toggle"]
    assert [e["action"] for e in toggles] == ["sleep", "wake"]
    sleeps = [e for e in ev if e["event"] == "power_sleep"]
    wakes = [e for e in ev if e["event"] == "power_wake"]
    assert sleeps and sleeps[0]["backlight"] == 0.0
    assert [w["reason"] for w in wakes] == ["key"]
    # 手动熄屏期间没有任何自动唤醒（auto/blocked），且未走退出路径
    assert not any(e["event"] == "exit" for e in ev)
    assert 0.0 in disp.bl_history and disp.get_backlight() == 61.5
    assert ui.power_state == "active"
    assert disp.shown if hasattr(disp, "shown") else True