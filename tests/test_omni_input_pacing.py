#!/usr/bin/env python3
"""MAP 实时 input.append 限速回归：麦克风突发与打断重放不得连发触发 input_rate_exceeded。"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import omni_realtime  # noqa: E402

JPEG = b"\xff\xd8" + b"kitchen-frame" + b"\xff\xd9"
PCM16_1S = b"\x01\x00" * 16000


class RecSession:
    def __init__(self):
        self.sends: list[tuple[float, bool]] = []
        self.on_send = None

    async def send_input(self, pcm, jpeg, *, force_listen: bool = False):
        self.sends.append((time.monotonic(), bool(force_listen)))
        if self.on_send is not None:
            self.on_send()


class FakeAudio:
    def mic_healthy(self) -> bool:
        return True


def test_live_input_pace_default_is_realtime():
    assert omni_realtime.LIVE_INPUT_PACE_S >= 1.0


def test_engine_send_loop_paces_burst_of_mic_units():
    """麦克风回调补送多个 1s 单元时，发送端必须按 input_pace_s 间隔排队。"""
    async def go():
        cfg = omni_realtime.OmniConfig(input_pace_s=0.05, poll_s=0.01)
        stop = threading.Event()
        engine = omni_realtime.RealtimeEngine(
            config=cfg, frame_fn=lambda: JPEG, audio_factory=None,
            ws_connect=lambda _k, _u: None, stop_event=stop,
        )
        engine._send_lock = asyncio.Lock()
        session = RecSession()
        session.on_send = lambda: stop.set() if len(session.sends) >= 4 else None
        units: asyncio.Queue = asyncio.Queue()
        for _ in range(4):
            units.put_nowait(PCM16_1S)
        recv_task = asyncio.create_task(asyncio.sleep(60))
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(
                engine._send_loop(session, FakeAudio(), units, recv_task),
                timeout=2.0)
        finally:
            recv_task.cancel()
        elapsed = time.monotonic() - t0
        assert len(session.sends) == 4
        assert elapsed >= 0.14, elapsed
        gaps = [b[0] - a[0] for a, b in zip(session.sends, session.sends[1:])]
        assert all(g >= 0.04 for g in gaps), gaps

    asyncio.run(go())


def test_barge_frames_wait_for_send_slot_before_fl_and_replay():
    """force_listen 和前缀重放也必须走同一个限速器，不能紧贴上一帧连发。"""
    async def go():
        cfg = omni_realtime.OmniConfig(
            input_pace_s=0.05, barge_replay_gap_s=0.0, barge_listen_wait_s=0.01)
        engine = omni_realtime.RealtimeEngine(
            config=cfg, frame_fn=lambda: JPEG, audio_factory=None,
            ws_connect=lambda _k, _u: None,
        )
        engine._barge_listen_evt = asyncio.Event()
        engine._send_lock = asyncio.Lock()
        engine._last_input_ts = time.monotonic()
        session = RecSession()
        units: asyncio.Queue = asyncio.Queue()
        units.put_nowait(PCM16_1S)
        t0 = time.monotonic()
        async with engine._send_lock:
            await engine._send_barge_frames(session, units, PCM16_1S, JPEG)
        assert [fl for _, fl in session.sends] == [True, False]
        assert session.sends[0][0] - t0 >= 0.04
        assert session.sends[1][0] - session.sends[0][0] >= 0.04

    asyncio.run(go())