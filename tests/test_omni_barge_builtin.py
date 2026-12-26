#!/usr/bin/env python3
"""路线 1 内置麦闭环：固定延迟、参考能量归一化 VAD、假打断恢复与近端探针测试。"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import omni_barge, omni_realtime  # noqa: E402

JPEG = b"\xff\xd8" + b"kitchen-frame" + b"\xff\xd9"
QUIET = b"\x00\x00" * 400
LOUD = struct.pack("<h", 9000) * 400        # RMS ≈ 0.27
POST_LOUD = struct.pack("<h", 2400) * 400   # RMS ≈ 0.073


def _blk(rms: float, dur: float = 0.05, sr: int = 16000) -> bytes:
    n = max(1, int(round(sr * dur)))
    amp = int(round(max(0.0, min(1.0, rms)) * 32767))
    return struct.pack(f"<{n}h", *([amp] * n))


def _warm(v: omni_barge.BargeVad, t: float, *, rms: float = 0.0,
          far: float = 0.0, dur: float = 0.05) -> float:
    t += dur
    assert v.feed(_blk(rms, dur), now=t, playing=True, far_rms=far) is None
    return t


def test_vad_far_reference_normalization_gates_double_talk():
    v = omni_barge.BargeVad(threshold=0.06, max_threshold=0.30,
                            echo_ratio=1.5, far_ratio=1.45,
                            min_speech_s=0.40, gap_s=0.20,
                            warmup_s=0.35, cooldown_s=0.5)
    t = 0.0
    # 基线回声 0.08 建立 0.5s
    for _ in range(8):
        t = _warm(v, t, rms=0.08)
    # far 参考 0.25 → 门限 0.3625，0.30 的近端说话不能穿透回声门
    for _ in range(9):
        t += 0.05
        assert v.feed(_blk(0.30), now=t, playing=True, far_rms=0.25) is None
    # 同样 0.30 在 far=0 时超过 0.06/基线门限，持续 0.40s 应触发
    onset = None
    for _ in range(9):
        t += 0.05
        onset = v.feed(_blk(0.30), now=t, playing=True, far_rms=0.0)
        if onset is not None:
            break
    assert onset is not None


def test_vad_deep_raises_threshold_and_cough_short_noise_filtered():
    v = omni_barge.BargeVad(threshold=0.10, max_threshold=0.30,
                            echo_ratio=1.5, far_ratio=1.0,
                            min_speech_s=0.40, gap_s=0.12,
                            warmup_s=0.30, cooldown_s=0.5)
    t = 0.0
    for _ in range(7):
        t = _warm(v, t, rms=0.0)
    # deep=True 门限 ×1.25 = 0.125：0.11 持续 0.45s 不触发
    for _ in range(9):
        t += 0.05
        assert v.feed(_blk(0.11), now=t, playing=True, deep=True) is None
    # 短咳嗽 0.30s 不足 min_speech_s=0.40
    for _ in range(6):
        t += 0.05
        assert v.feed(_blk(0.30), now=t, playing=True) is None
    # 停顿超过 gap_s 后重新累计；连续 0.45s 才触发
    for _ in range(3):
        t = _warm(v, t, rms=0.0)
    onset = None
    for _ in range(9):
        t += 0.05
        onset = v.feed(_blk(0.30), now=t, playing=True)
        if onset is not None:
            break
    assert onset is not None
    # 非 deep 下 0.11 超过 0.10 应能触发
    v2 = omni_barge.BargeVad(threshold=0.10, max_threshold=0.30,
                             echo_ratio=1.5, far_ratio=1.0,
                             min_speech_s=0.40, gap_s=0.12,
                             warmup_s=0.30, cooldown_s=0.5)
    t = 0.0
    for _ in range(7):
        t = _warm(v2, t, rms=0.0)
    got = None
    for _ in range(9):
        t += 0.05
        got = v2.feed(_blk(0.11), now=t, playing=True)
        if got is not None:
            break
    assert got is not None


def test_followup_confirmation_filters_short_noise_and_far_echo():
    v = omni_barge.BargeVad(threshold=0.06, max_threshold=0.30,
                            echo_ratio=1.5, far_ratio=1.45,
                            min_speech_s=0.40, gap_s=0.15,
                            followup_min_speech_s=0.25)
    t = 0.0
    # 短“嗯/好”0.15s：不确认
    for _ in range(3):
        t += 0.05
        assert v.feed_followup(_blk(0.30), now=t) is False
    # 停顿后连续 0.25s：确认
    for _ in range(3):
        t += 0.05
        assert v.feed_followup(_blk(0.0), now=t) is False
    confirmed = False
    for _ in range(5):
        t += 0.05
        confirmed = v.feed_followup(_blk(0.30), now=t)
    assert confirmed is True
    # 远端参考很大时，残余回声不能确认
    for _ in range(8):
        t += 0.05
        assert v.feed_followup(_blk(0.30), now=t, far_rms=0.30) is False


def test_install_near_probe_wraps_aec_cancel_with_raw_fallback():
    class FakeAec:
        def __init__(self):
            self.calls = []

        def cancel(self, data):
            self.calls.append(bytes(data))
            return POST_LOUD

    class AudioNoNear:
        def __init__(self):
            self._aec = FakeAec()
            self._duck_scale = lambda data, deep=False: data

    audio = AudioNoNear()
    seen = []
    assert omni_realtime._install_near_probe(
        audio, lambda pre, post, deep=False, raw=None: seen.append((pre, post, deep, raw)))
    out = audio._aec.cancel(LOUD)
    assert out == POST_LOUD
    assert seen and seen[0][0] == POST_LOUD and seen[0][3] == LOUD


def test_install_near_probe_duck_fallback_keeps_legacy_teardown():
    class AudioDuck:
        def __init__(self):
            self._duck_scale = lambda data, deep=False: b"duck"

    audio = AudioDuck()
    seen = []
    assert omni_realtime._install_near_probe(
        audio, lambda pre, post, deep=False, raw=None: seen.append((pre, post, deep, raw)))
    out = audio._duck_scale(LOUD, deep=True)
    assert out == b"duck"
    assert seen and seen[0][0] == LOUD and seen[0][2] is True


def test_config_defaults_for_builtin_aec_and_barge():
    cfg = omni_realtime.OmniConfig()
    assert cfg.aec_fixed_delay_ms == 160.0
    assert cfg.barge_min_speech_s >= 0.30
    assert cfg.barge_false_timeout_s >= 1.5
    assert cfg.barge_resume_false is True
    assert 0.0 <= cfg.barge_far_ratio <= 6.0


class FakeSpeaker:
    def __init__(self):
        self.puts = []
        self.stopped = False
        self.lock = threading.Lock()

    def put(self, pcm, rate):
        with self.lock:
            self.puts.append((bytes(pcm), int(rate)))

    def stop(self):
        self.stopped = True


class FakeAudio:
    def __init__(self):
        self.speakers = []
        self.current = None
        self.unit_cb = None
        self.near_cb = None
        self.stopped_speaker = 0
        self.started_speaker = 0

    def set_on_unit(self, fn):
        self.unit_cb = fn

    def set_on_near(self, fn):
        self.near_cb = fn

    def start_speaker(self):
        self.current = FakeSpeaker()
        self.speakers.append(self.current)
        self.started_speaker += 1
        return self.current

    def stop_speaker(self):
        self.stopped_speaker += 1
        if self.current is not None:
            self.current.stop()
            self.current = None

    def start_mic(self):
        if self.unit_cb:
            self.unit_cb(b"\x01\x00" * 16000, 0.0)

    def mic_healthy(self):
        return True

    def stop_mic(self):
        pass

    def emit_near(self, pre, post, deep=False):
        if self.near_cb:
            self.near_cb(pre, post, deep)


def test_paced_speaker_collects_unplayed_chunks_and_interruptible_resumes():
    audio = FakeAudio()
    sp1 = audio.start_speaker()
    player = omni_realtime.InterruptiblePlayer(audio, sp1)
    chunk = struct.pack("<h", 1000) * 3200  # 200ms @16k
    for _ in range(8):
        player.put(chunk, 16000)
    time.sleep(0.05)
    assert player.playing()
    assert player.interrupt() is True
    assert audio.started_speaker == 2
    assert player.has_suspended()
    sp2 = audio.speakers[1]
    time.sleep(0.05)
    before = len(sp2.puts)
    resumed = player.resume_suspended()
    assert resumed > 0
    assert not player.has_suspended()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and len(sp2.puts) <= before:
        time.sleep(0.02)
    assert len(sp2.puts) > before


class FalseRecoveryWS:
    """只回 listen、不回新回答：用于验证假打断超时后恢复旧回答。"""

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self._first = False
        self._queue_done = False
        self.first_audio = struct.pack(f"<{24000 * 2}f", *([0.1] * (24000 * 2)))  # 2s

    async def recv(self):
        if not self._queue_done:
            self._queue_done = True
            return json.dumps({"type": "session.queue_done"})
        return await self.incoming.get()

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "session.init":
            await self.incoming.put(json.dumps({"type": "session.created",
                                                "session_id": "s-1"}))
            return
        if msg.get("type") != "input.append":
            return
        inp = msg.get("input") or {}
        if inp.get("force_listen"):
            await self.incoming.put(json.dumps({
                "type": "response.output.delta", "kind": "listen"}))
            return
        if not self._first:
            self._first = True
            await self.incoming.put(json.dumps({
                "type": "response.output.delta", "kind": "listen"}))
            await self.incoming.put(json.dumps({
                "type": "response.output.delta", "kind": "text",
                "text": "先炒鸡蛋", "end_of_turn": False}, ensure_ascii=False))
            await self.incoming.put(json.dumps({
                "type": "response.output.delta", "kind": "audio",
                "audio": base64.b64encode(self.first_audio).decode()}))


class FakeConnect:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *a):
        return False


def test_false_interruption_resumes_suspended_answer_without_followup():
    async def go():
        cfg = omni_realtime.OmniConfig(
            enabled=True, protocol="map", model="MiniCPM-o-5.5",
            api_key="k", ws_url="wss://example.invalid/v1/realtime",
            barge_threshold=0.20, barge_max_threshold=0.40,
            barge_min_speech_s=0.20, barge_warmup_s=0.20,
            barge_cooldown_s=0.3, ready_timeout_s=2.0, poll_s=0.05,
            barge_replay_gap_s=0.01, barge_listen_wait_s=0.1,
            barge_false_timeout_s=0.30, barge_followup_min_speech_s=0.25,
            barge_resume_false=True, audio_settle_s=0.0,
            initial_audio=False,
        )
        ws = FalseRecoveryWS()
        audio = FakeAudio()
        events = []
        stop = threading.Event()
        engine = omni_realtime.RealtimeEngine(
            config=cfg, frame_fn=lambda: JPEG, audio_factory=lambda: audio,
            ws_connect=lambda _k, _u: FakeConnect(ws), prompt="p", stop_event=stop,
            on_event=lambda k, p: events.append((k, p)),
        )
        task = asyncio.create_task(engine.run())
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if audio.speakers and audio.speakers[0].puts and any(e[0] == "text" for e in events):
                break
            await asyncio.sleep(0.02)
        assert audio.speakers and audio.speakers[0].puts
        for _ in range(8):
            audio.emit_near(QUIET, QUIET)
            await asyncio.sleep(0.03)
        for _ in range(8):
            audio.emit_near(LOUD, POST_LOUD)
            await asyncio.sleep(0.04)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any(e[0] == "resumed" for e in events):
            audio.emit_near(QUIET, QUIET)
            await asyncio.sleep(0.03)
        assert any(e[0] == "interrupted" for e in events)
        resumed = [p for k, p in events if k == "resumed"]
        assert resumed and resumed[0]["chunks"] > 0
        # 新扬声器在假打断恢复后继续收到剩余 TTS 分片
        sp2 = audio.speakers[1]
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not sp2.puts:
            await asyncio.sleep(0.02)
        assert sp2.puts
        stop.set()
        await asyncio.wait_for(task, timeout=3.0)
    asyncio.run(go())


def test_far_ref_rms_reads_normalized_float32_ring_segment():
    import numpy as np
    seg = np.full(960, 0.04, np.float32)
    rms = omni_realtime.far_ref_rms(seg)
    assert 0.035 < rms < 0.045, rms
    # 半幅 0.1 的块应读成 0.1 左右，而不是 astype("<i2") 后的 0
    seg2 = np.full(480, 0.1, np.float32)
    assert omni_realtime.far_ref_rms(seg2) > 0.09


def test_board_ui_barge_probe_payload_does_not_collide_with_path_param():
    import ast
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "kitchen" / "board_ui.py"
    text = src.read_text()
    assert '"probe": "aec" if raw is not None else "duck"' not in text
    assert 'if k not in ("path", "event")' in text
