#!/usr/bin/env python3
"""弱 CPU 板端防卡死回归：环境噪声不唤醒屏幕 + 相机空识别冷却退避。"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from kitchen import board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402

from test_pool_ui_flow import _events as pool_events, _img, _make_ui as _pool_ui  # noqa: E402
from test_power_sleep import TARGETS as POWER_TARGETS, _events, _make_ui as _power_ui  # noqa: E402


def test_ambient_noise_does_not_wake_sleeping_screen(tmp_path):
    ui, disp, _touch = _power_ui()
    ui.page = "patrol"
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    q: queue.Queue = queue.Queue()
    state = {"t0": time.time(), "sleep_seen": False, "noise_sent": 0}

    def need_exit():
        if ui.power_state == "sleep":
            state["sleep_seen"] = True
            if state["noise_sent"] < 1:
                q.put("I.")          # SenseVoice 环境噪声幻觉
                q.put("The.")
                state["noise_sent"] += 1
        return time.time() - state["t0"] > 3.2

    def analyze(_path):
        return {"normal": True, "hazards": [], "summary": "无异常",
                "confidence": "高", "person_present": True}

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        targets=POWER_TARGETS,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, need_exit=need_exit,
        live_interval=0, voice_queue=q,
        idle_dim_sec=0.15, idle_sleep_sec=0.35,
    )
    ev = _events(tmp_path / "ui_events.jsonl")
    assert state["sleep_seen"] and state["noise_sent"] >= 1
    assert any(e["event"] == "power_sleep" for e in ev), ev
    assert not any(e["event"] == "power_wake" and e.get("reason") == "voice"
                   for e in ev), ev
    assert any(e["event"] == "voice_heard" and e.get("text") == "I." for e in ev)


def test_camera_empty_result_enters_cooldown_even_with_small_frame_noise(tmp_path):
    ui, _touch = _pool_ui(tmp_path)
    a = _img(tmp_path / "n1.jpg", (100, 100, 100))
    b = _img(tmp_path / "n2.jpg", (116, 116, 116))   # 帧差 ~16：过 8 阈值但不是真换场景
    seq = [a, b]
    idx = {"i": 0}
    calls = []

    def live():
        p = seq[idx["i"] % 2]
        idx["i"] += 1
        return p

    ui.page = "recipe"
    t0 = time.time()

    def need_exit():
        return time.time() - t0 > 0.5

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        live_interval=0.02, live_frame_fn=live, need_exit=need_exit,
        recognize_fn=lambda p: calls.append(p) or {"ingredients": [], "notes": ""},
        sinks={"log_only": lambda m: None},
    )
    ev = pool_events(tmp_path)
    starts = [e for e in ev if e["event"] == "camera_recognize_start"]
    assert len(calls) == 1, calls
    assert len(starts) == 1, starts
    assert any(e["event"] == "camera_recognized_empty" for e in ev)
