#!/usr/bin/env python3
"""语音卡住 / 界面像重启 的根因回归（2026-12-26 板端 19:09 时序）。

覆盖：
- 「小灵」唤醒是用户明确手势，后台巡检线程还在跑时也要能进 Omni；
- 续做提示语音版更短（避免 19 秒长播报期间常驻监听被 pause 像卡死）；
- TTS 合成读响应有总时限；播放超时按时长有界（不赌网络/音频设备）；
- 相机空识别遇到画面持续大幅变化也不能 3.5 秒内反复拉 VLM；
- 暗屏后的第一次环境采样只建新基线，不拿旧签名立刻误唤醒造成亮/暗抖。
"""
from __future__ import annotations

import queue
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board, board_ui, continuity  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    _base_kwargs, _events, _make_ui,
)
from test_pool_ui_flow import _img, _make_ui as _pool_ui  # noqa: E402


def _write_test_wav(path: Path, seconds: float = 0.3, rate: int = 16000) -> str:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return str(path)


def test_xiaoling_wake_not_blocked_by_running_patrol(tmp_path):
    ui, _touch = _make_ui()
    ui.page = "patrol"
    ui.omni_available = True
    patrol_started = threading.Event()
    release = threading.Event()
    q: queue.Queue = queue.Queue()
    started, spoken = [], []
    state = {"sent": False, "t0": time.time()}

    def analyze(_path):
        patrol_started.set()
        release.wait(2.0)
        return {"normal": True, "hazards": [], "summary": "无异常",
                "confidence": "高", "person_present": False}

    def live():
        if patrol_started.is_set() and not state["sent"]:
            q.put("小灵，排骨焯水用什么水")
            state["sent"] = True
        return None

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 31, "mode": "inline"}

    def done():
        return bool(started) or time.time() - state["t0"] > 5.0

    try:
        board_ui.run_ui_loop(
            ui, lambda t: "", analyze,
            need_exit=done,
            **_base_kwargs(
                tmp_path, live_frame_fn=live, voice_queue=q,
                sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
                omni_start_fn=start_fn, omni_stop_fn=lambda: None,
            ),
        )
    finally:
        release.set()
    ev = _events(tmp_path)
    assert started, f"小灵唤醒被巡检阻塞了：{spoken}"
    assert started[0]["trigger"] == "wake"
    assert started[0]["initial_question"] == "排骨焯水用什么水"
    assert not any(e["event"] == "omni_blocked" for e in ev)
    assert any(e["event"] == "omni_preempts_patrol" for e in ev)


def test_resume_offer_spoken_is_short_but_keeps_safety():
    state = {
        "version": 1, "saved_at": 1000.0, "cook_saved_at": 1000.0,
        "cook": {
            "idx": 4,
            "snapshot": {"name": "冬瓜排骨汤", "idx": 4,
                         "step": "加盐和胡椒粉", "total": 4},
            "dishes": [{"name": "冬瓜排骨汤",
                        "steps": ["焯水", "炖", "加冬瓜", "加盐和胡椒粉"]}],
            "dish_idx": 0,
            "pool": {"items": [], "active": [], "excluded": []},
            "preferences": {"tags": [], "ingredients": []},
        },
    }
    full = continuity.resume_offer_text(state, now=1000.0 + 4 * 3600)
    short = continuity.resume_offer_spoken(state, now=1000.0 + 4 * 3600)
    assert "冬瓜排骨汤" in short and "第4步" in short and "继续做" in short
    assert "上次约4小时前" in short
    assert len(short) <= 42 and len(short) < len(full) - 5
    stale = continuity.resume_offer_spoken(state, now=1000.0 + 26 * 3600)
    assert "先确认食材和火候" in stale, stale


def test_synthesize_speech_reads_in_chunks_and_enforces_deadline(monkeypatch):
    # 正常分块读取（HTTPResponse/BytesIO 的 read(size)）
    class Resp:
        def __init__(self):
            self.chunks = [b"data: " + b'{"audio": ""}' + b"\n", b"data: [DONE]\n"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, size=-1):
            return self.chunks.pop(0) if self.chunks else b""

    out = Path("/tmp/zaoling-synth-chunk.wav")
    with pytest.raises(RuntimeError):
        board.synthesize_speech(
            "x", out, opener=lambda *a, **k: Resp(),
            api_base="https://x.invalid", api_key="k")
    # SSE 里没有有效 audio 会抛 RuntimeError，但分块读不能卡住/误判超时
    assert not out.exists()

    # 慢速滴流：总时限到了就抛 TimeoutError，不无限等
    class SlowResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, size=-1):
            return b"data: {}\n"

    ticks = iter([0.0, 0.0, 2.0, 2.1])
    fake_time = type("T", (), {"monotonic": staticmethod(lambda: next(ticks))})()
    monkeypatch.setattr(board, "time", fake_time)
    with pytest.raises(TimeoutError):
        board.synthesize_speech(
            "x", "/tmp/zaoling-synth-slow.wav", opener=lambda *a, **k: SlowResp(),
            api_base="https://x.invalid", api_key="k", timeout=1.0)


def test_voice_sink_bounds_synth_and_play_timeouts(tmp_path, monkeypatch):
    out = _write_test_wav(tmp_path / "voice.wav", seconds=0.3)
    seen = {}

    def synth(msg, path, *, timeout=0):
        seen["synth_timeout"] = timeout
        _write_test_wav(Path(path), seconds=0.3)
        return str(path)

    def player(path, *, timeout=0):
        seen["play_timeout"] = timeout
        return True

    sink = board.VoiceSink(synth=synth, player=player, tmp_dir=tmp_path,
                           fallback_beep=False)
    assert sink("提醒", mode="patrol") is True
    assert 3.0 <= seen["synth_timeout"] <= 12.0
    assert 6.0 <= seen["play_timeout"] <= 10.0

    # 4 秒音频给 8 秒播放预算（时长 + 4），但绝不超过 26 秒上限
    assert sink._wav_play_timeout(out) == 6.0
    long_wav = _write_test_wav(tmp_path / "long.wav", seconds=30.0, rate=16000)
    assert sink._wav_play_timeout(long_wav) == 26.0


def test_camera_recognize_rate_limited_when_scene_keeps_changing(tmp_path):
    ui, _touch = _pool_ui(tmp_path)
    a = _img(tmp_path / "a.jpg", (0, 0, 0))
    b = _img(tmp_path / "b.jpg", (255, 255, 255))
    idx = {"i": 0}
    calls = []

    def live():
        idx["i"] += 1
        return a if idx["i"] % 2 else b

    ui.page = "recipe"
    t0 = time.time()

    def need_exit():
        return time.time() - t0 > 0.7

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        live_interval=0.02, live_frame_fn=live, need_exit=need_exit,
        recognize_fn=lambda p: calls.append(p) or {"ingredients": [], "notes": ""},
        sinks={"log_only": lambda m: None},
    )
    ev = _events(tmp_path)
    starts = [e for e in ev if e["event"] == "camera_recognize_start"]
    # 首次 + 一次明显换场景额度；之后连续晃动必须等冷却，不能 0.7s 内反复拉 VLM
    assert 1 <= len(calls) <= 2 and len(starts) == len(calls), (len(calls), len(starts))


def test_dim_resets_ambient_baseline_no_instant_motion_wake(tmp_path):
    ui, _touch = _pool_ui(tmp_path)
    ui.page = "patrol"
    a = _img(tmp_path / "dim_a.jpg", (20, 20, 20))
    b = _img(tmp_path / "dim_b.jpg", (240, 240, 240))
    state = {"frame": a}

    def live():
        return state["frame"]

    t0 = time.time()

    def need_exit():
        if ui.power_state == "dim":
            state["frame"] = b
        return time.time() - t0 > 4.5

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        live_interval=0.05, live_frame_fn=live, need_exit=need_exit,
        idle_dim_sec=0.15, idle_sleep_sec=30.0,
        sinks={"log_only": lambda m: None},
    )
    ev = _events(tmp_path)
    assert any(e["event"] == "power_dim" for e in ev)
    assert not any(e["event"] == "ambient_motion_wake" for e in ev), [
        e for e in ev if e["event"] == "ambient_motion_wake"]