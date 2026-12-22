#!/usr/bin/env python3
"""闲时省电（dim/sleep/快速唤醒）单元 + UI 主循环测试（fake maix）。"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.power import IdlePowerPolicy  # noqa: E402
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
        self.images = []
        self.saved = []

    def draw_rect(self, x, y, w, h, color, thickness=-1):
        if x == 0 and y == 0 and w == self.w and h == self.h:
            self.texts.clear()
            self.rects.clear()
            self.images.clear()
        self.rects.append((x, y, w, h, color))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, x, y, img):
        self.images.append((x, y, img))

    def save(self, path):
        self.saved.append(str(path))
        Path(path).write_bytes(b"fake")


class _LoadedImg:
    def __init__(self, path):
        self.path = path
        self.size = (640, 480)

    def resize(self, w, h):
        self.resized = (w, h)
        return self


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
        return _LoadedImg(path) if Path(path).exists() else None


class _Disp:
    def __init__(self, backlight=61.5):
        self.shown = 0
        self.last = None
        self._bl = float(backlight)
        self.bl_history = []

    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        self.shown += 1
        self.last = c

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


TARGETS = [
    {"id": "stove", "label": "灶台"},
    {"id": "sink", "label": "水槽"},
    {"id": "person", "label": "人在场"},
]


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


def test_policy_active_dim_sleep_and_activity_reset():
    p = IdlePowerPolicy(dim_after=10, sleep_after=30, now=0.0)
    assert p.evaluate(9.9) == ""
    assert p.evaluate(10.0) == "dim" and p.state == "dim"
    assert p.evaluate(20.0) == ""
    assert p.evaluate(30.0) == "sleep" and p.state == "sleep"
    # 活动重置：从 sleep 直接回 active，再重新计时
    p.note_activity(31.0, reason="touch")
    assert p.evaluate(31.0) == "active" and p.state == "active"
    assert p.evaluate(40.0) == "" and p.state == "active"
    assert p.evaluate(42.0) == "dim" and p.state == "dim"


def test_policy_blocked_never_sleeps_and_disabled_is_noop():
    p = IdlePowerPolicy(dim_after=5, sleep_after=10, now=0.0)
    assert p.evaluate(100.0, blocked_reason="risk:unknown") == ""
    assert p.state == "active"
    assert p.last_activity == 100.0
    assert p.evaluate(105.0, blocked_reason="alert_pending") == ""
    assert p.evaluate(110.0, blocked_reason="") == "dim"
    assert p.evaluate(116.0, blocked_reason="") == "sleep"
    # 阻塞条件在休眠中触发（如巡检告警）必须强制回 active
    assert p.evaluate(117.0, blocked_reason="risk:danger") == "active"
    assert p.state == "active" and p.last_activity == 117.0

    off = IdlePowerPolicy(dim_after=0, sleep_after=0, now=0.0)
    assert off.enabled is False
    assert off.evaluate(999999.0) == ""
    assert off.state == "active"


def test_ui_screen_backlight_sleep_and_wake_restore():
    ui, disp, _ = _make_ui()
    assert ui.backlight_nominal == 61.5
    ui.render()
    assert disp.shown == 1
    ui.dim_screen()
    assert ui.power_state == "dim" and not ui.power_sleeping
    assert disp.get_backlight() == 25.0
    ui.enter_sleep_screen()
    assert ui.power_state == "sleep" and ui.power_sleeping
    assert disp.get_backlight() == 0.0
    ui.render()
    assert disp.shown == 1, "休眠时必须跳过整屏重绘"
    ui.wake_screen()
    assert ui.power_state == "active" and not ui.power_sleeping
    assert disp.get_backlight() == 61.5
    ui.render()
    assert disp.shown == 2


def test_ui_screen_turns_aux_light_off_in_sleep_and_restores_on_wake():
    ui, _, _ = _make_ui()

    # 用属性名避免 on 方法覆盖状态字段
    class _FakeLight:
        def __init__(self):
            self.powered = True
        def is_on(self):
            return self.powered
        def off(self):
            self.powered = False
        def on(self):
            self.powered = True

    lt = _FakeLight()
    ui._aux_light = lt
    ui._aux_light_probed = True
    ui.enter_sleep_screen()
    assert lt.powered is False and ui._aux_light_was_on is True
    ui.wake_screen()
    assert lt.powered is True and ui._aux_light_was_on is False


def _events(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()
            if x.strip()]


def test_ui_loop_dim_sleep_touch_and_voice_wake(tmp_path):
    ui, disp, touch = _make_ui()
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    q: queue.Queue = queue.Queue()
    eco_calls: list[bool] = []
    phase = {"injected_touch": False, "active_after_touch": False,
             "injected_voice": False, "active_after_voice": False,
             "timed_out": False, "t0": time.time()}

    def analyze(_path):
        return {"normal": True, "hazards": [], "summary": "无异常",
                "confidence": "高", "person_present": True}

    def need_exit():
        cur = ui.power_state
        if cur == "sleep":
            if not phase["injected_touch"]:
                phase["injected_touch"] = True
                touch.events.append((5, 5, True))   # 暗屏第一下只唤醒
            elif phase["active_after_touch"] and not phase["injected_voice"]:
                phase["injected_voice"] = True
                q.put("巡检")                        # 语音口令直接唤醒并处理
        if phase["injected_touch"] and cur == "active":
            phase["active_after_touch"] = True
        if phase["injected_voice"] and cur == "active":
            phase["active_after_voice"] = True
        if time.time() - phase["t0"] > 5.0:
            phase["timed_out"] = True
            return True
        return phase["active_after_voice"]

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        targets=TARGETS,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={}, need_exit=need_exit,
        live_interval=0.05, live_frame_fn=lambda: str(frame),
        voice_queue=q, idle_dim_sec=0.15, idle_sleep_sec=0.35,
        eco_preview_fn=eco_calls.append,
    )
    assert phase["timed_out"] is False
    ev = _events(tmp_path / "ui_events.jsonl")
    dims = [e for e in ev if e["event"] == "power_dim"]
    sleeps = [e for e in ev if e["event"] == "power_sleep"]
    wakes = [e for e in ev if e["event"] == "power_wake"]
    assert dims and dims[0]["backlight"] == 25.0
    assert len(sleeps) >= 2 and sleeps[0]["backlight"] == 0.0
    assert sleeps[0]["asr_wake"] is True
    reasons = [w["reason"] for w in wakes]
    assert "touch" in reasons and "voice" in reasons
    assert all(w["wake_ms"] >= 0 for w in wakes)
    # 唤醒后实际背光恢复标称值
    assert disp.get_backlight() == 61.5
    assert ui.power_state == "active"
    assert True in eco_calls and False in eco_calls
    assert any(h == 25.0 for h in disp.bl_history)
    assert any(h == 0.0 for h in disp.bl_history)
    # 语音唤醒后口令在巡检页被处理（同一页也会记 voice_mode_switch）
    assert any(e["event"] == "voice_mode_switch" and e["text"] == "巡检" for e in ev)


def test_ui_loop_alert_wakes_sleeping_screen(tmp_path):
    ui, disp, _ = _make_ui()
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    calls = {"n": 0}
    phase = {"t0": time.time(), "timed_out": True}

    def analyze(_path):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"normal": True, "hazards": [], "summary": "无异常",
                    "confidence": "高", "person_present": True}
        # 第二轮：高置信隐患 → 告警/人工确认，必须把休眠屏幕叫醒
        return {"normal": False, "summary": "灶台明火",
                "hazards": [{"item": "明火", "confidence": "高", "score": 0.95}],
                "confidence": "高", "person_present": True}

    def need_exit():
        ev = _events(tmp_path / "ui_events.jsonl") if (tmp_path / "ui_events.jsonl").exists() else []
        woke = any(e["event"] == "power_wake" and e["reason"] in
                   ("patrol_alert", "patrol_risk") for e in ev)
        if woke:
            phase["timed_out"] = False
            return True
        if time.time() - phase["t0"] > 6.0:
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        targets=TARGETS,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=0.45, rounds=0,
        sinks={"screen_alert": ui.alert_sink, "manual_confirm": ui.alert_sink,
               "log_only": lambda m: None},
        need_exit=need_exit,
        idle_dim_sec=0.1, idle_sleep_sec=0.25,
    )
    assert phase["timed_out"] is False
    ev = _events(tmp_path / "ui_events.jsonl")
    assert any(e["event"] == "power_sleep" for e in ev)
    assert any(e["event"] == "power_wake" and e["reason"] in
               ("patrol_alert", "patrol_risk") for e in ev)
    assert disp.get_backlight() == 61.5


def test_ui_loop_deep_audio_sleep_pauses_and_resumes_watch(tmp_path):
    ui, _, touch = _make_ui()
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    audio = []
    phase = {"injected": False, "woke": False, "t0": time.time(), "timed_out": False}

    def need_exit():
        if ui.power_state == "sleep" and not phase["injected"]:
            phase["injected"] = True
            touch.events.append((5, 5, True))
        if phase["injected"] and ui.power_state == "active":
            phase["woke"] = True
            return True
        if time.time() - phase["t0"] > 4.0:
            phase["timed_out"] = True
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: str(frame),
        lambda p: {"normal": True, "hazards": [], "summary": "无异常",
                   "confidence": "高", "person_present": True},
        targets=TARGETS,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={}, need_exit=need_exit,
        idle_dim_sec=0.1, idle_sleep_sec=0.25, idle_sleep_audio=True,
        watch_pause_fn=lambda: audio.append("pause"),
        watch_resume_fn=lambda: audio.append("resume"),
    )
    assert phase["timed_out"] is False
    ev = _events(tmp_path / "ui_events.jsonl")
    sleep = next(e for e in ev if e["event"] == "power_sleep")
    assert sleep["audio_paused"] is True and sleep["asr_wake"] is False
    assert audio[0] == "pause" and "resume" in audio
    wake = next(e for e in ev if e["event"] == "power_wake")
    assert wake["reason"] == "touch" and wake["backlight"] == 61.5

def test_realtime_camera_eco_slows_preview_and_wake_publishes_fast(tmp_path):
    from kitchen import board
    state = {"opens": 0}

    class Img:
        def to_jpeg(self, q):
            return type("J", (), {"to_bytes": lambda self: b"jpg"})()

    class Cam:
        def read(self, block=True):
            return Img()

        def close(self):
            pass

    class Mod:
        def Camera(self, w, h, fmt):
            state["opens"] += 1
            return Cam()

    maix = (Mod(), type("F", (), {"Format": type("Fmt", (), {"FMT_RGB888": "x"})})())
    cam = board.RealtimeCamera(
        out_dir=tmp_path, warmup_sec=0, save_interval=0.02, frame_sleep=0.0,
        eco_interval=0.15, eco_frame_sleep=0.0, _maix=maix).start()
    try:
        time.sleep(0.3)
        s0 = cam.status()["seq"]
        time.sleep(0.35)
        normal_frames = cam.status()["seq"] - s0
        assert cam.power_state()["eco"] is False
        cam.set_power_eco(True)
        assert cam.power_state()["eco"] is True
        assert cam.power_state()["interval"] == 0.15
        time.sleep(0.2)                 # 等进入 eco 后的下一轮
        s1 = cam.status()["seq"]
        time.sleep(0.55)
        eco_frames = cam.status()["seq"] - s1
        assert eco_frames < normal_frames, f"eco 应降低发布帧率：{eco_frames} vs {normal_frames}"
        # 唤醒：清零 _next_save，下一帧应很快发布（用于屏幕点亮后的预览恢复）
        t0 = time.time()
        s2 = cam.status()["seq"]
        cam.set_power_eco(False)
        deadline = t0 + 1.0
        while time.time() < deadline and cam.status()["seq"] <= s2:
            time.sleep(0.005)
        wake_publish_ms = int((time.time() - t0) * 1000)
        assert cam.status()["seq"] > s2
        assert wake_publish_ms < 400, f"唤醒后预览恢复过慢：{wake_publish_ms}ms"
        assert state["opens"] == 1, "eco 不能重开相机"
    finally:
        cam.stop()


def test_board_entry_wires_idle_power_and_eco_preview():
    """入口守卫：板端默认启用闲时省电，并把相机 eco 回调接进 UI 主循环。"""
    src = (ROOT / "scripts" / "board_run.py").read_text(encoding="utf-8")
    assert '"--idle-dim-sec"' in src and '"--idle-sleep-sec"' in src
    assert '"--idle-sleep-audio"' in src
    assert '"eco_preview_fn": realtime_cam.set_power_eco' in src
    assert '"idle_dim_sec": idle_dim' in src and '"idle_sleep_sec": idle_sleep' in src
