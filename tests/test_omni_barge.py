#!/usr/bin/env python3
"""可随时打断（barge-in）：FL 协议、VAD、停播清队列与前缀重放测试。"""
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


def _pcm16(amp: int, n: int = 640) -> bytes:
    return struct.pack(f"<{n}h", *([amp] * n))


QUIET = _pcm16(0)
LOUD = _pcm16(9000)   # RMS ≈ 0.27
POST_LOUD = _pcm16(2400)


class SeqWS:
    def __init__(self, incoming=None):
        self.incoming = list(incoming or [])
        self.sent = []

    async def recv(self):
        if not self.incoming:
            raise asyncio.QueueEmpty()
        return json.dumps(self.incoming.pop(0), ensure_ascii=False)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def test_force_listen_is_optional_protocol_field():
    async def go():
        ws = SeqWS([{"type": "session.queue_done"}, {"type": "session.created", "session_id": "s1"}])
        s = omni_realtime.RealtimeSession(ws)
        await s.start()
        await s.receive()
        await s.receive()
        audio = b"\x00" * (16000 * 4)
        await s.send_input(audio, JPEG)
        await s.send_input(audio, JPEG, force_listen=True)
        normal, fl = ws.sent[-2], ws.sent[-1]
        assert "force_listen" not in normal["input"]
        assert fl["input"]["force_listen"] is True
        assert fl["input"]["audio"] == base64.b64encode(audio).decode()
    asyncio.run(go())


def test_vad_requires_sustained_speech_and_filters_short_noise_and_cooldown():
    v = omni_barge.BargeVad(threshold=0.20, max_threshold=0.40,
                            min_speech_s=0.25, warmup_s=0.30,
                            gap_s=0.12, cooldown_s=0.6)
    t = 0.0
    # warmup: 安静 0.4s
    for _ in range(8):
        t += 0.05
        assert v.feed(QUIET, now=t, playing=True) is None
    # 短促咳嗽 0.15s：不应触发
    for _ in range(3):
        t += 0.05
        assert v.feed(LOUD, now=t, playing=True) is None
    # 回声间隙 0.25s 后重新说 0.35s：应触发
    t += 0.05
    assert v.feed(QUIET, now=t, playing=True) is None
    onset = None
    for _ in range(9):
        t += 0.05
        onset = v.feed(LOUD, now=t, playing=True)
        if onset is not None:
            break
    assert onset is not None
    # cooldown 内不再重复触发
    for _ in range(5):
        t += 0.05
        assert v.feed(LOUD, now=t, playing=True) is None
    # 不在播放时永远不触发
    t += 1.0
    for _ in range(10):
        t += 0.05
        assert v.feed(LOUD, now=t, playing=False) is None


def test_audio_buffer_keeps_preroll_from_onset():
    buf = omni_barge.BargeAudioBuffer(max_age_s=2.0)
    for i in range(20):
        buf.append(float(i) * 0.05, struct.pack("<2h", i, -i))
    snap = buf.snapshot(0.50, 1.0, pre_roll_s=0.10)
    # onset 0.50 前 0.10 -> 从 0.40 开始，至少包含 speech 起点之后的数据
    assert snap
    assert len(snap) % 2 == 0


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
    """支持 set_on_near（pre-duck/post-duck 实时小块）与可重建扬声器。"""

    def __init__(self, unit=b"\x01\x00" * 16000):
        self.unit = unit
        self.unit_cb = None
        self.near_cb = None
        self.speakers: list[FakeSpeaker] = []
        self.current: FakeSpeaker | None = None
        self.started_speaker = 0
        self.stopped_speaker = 0
        self.started_mic = False
        self.stopped_mic = False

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
        self.started_mic = True
        if self.unit_cb:
            self.unit_cb(self.unit, 0.0)

    def mic_healthy(self):
        return True

    def stop_mic(self):
        self.stopped_mic = True

    def emit_near(self, pre: bytes, post: bytes, deep: bool = False):
        if self.near_cb:
            self.near_cb(pre, post, deep)


class BargeWS:
    """模拟 MAP：普通输入返回长回答；收到 force_listen 截断并回到 listen。"""

    def __init__(self):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self._created = False
        self._first_audio_sent = False
        self._queue_done = False
        self.closed = False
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
            await self.incoming.put(json.dumps({
                "type": "response.output.delta", "kind": "text",
                "text": "盐和糖。", "end_of_turn": True}, ensure_ascii=False))
            await self.incoming.put(json.dumps({
                "type": "response.output.delta", "kind": "audio",
                "audio": base64.b64encode(struct.pack("<4f", 0.2, 0.2, 0.2, 0.2)).decode()
            }))
            return
        if not self._first_audio_sent:
            self._first_audio_sent = True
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
        self.ws.closed = True
        return False


def test_engine_barge_in_stops_playback_sends_fl_and_replays_user_speech():
    async def go():
        cfg = omni_realtime.OmniConfig(
            enabled=True, protocol="map", model="MiniCPM-o-5.5",
            api_key="k", ws_url="wss://example.invalid/v1/realtime",
            barge_threshold=0.20, barge_max_threshold=0.40,
            barge_min_speech_s=0.20, barge_warmup_s=0.25,
            barge_cooldown_s=0.5, ready_timeout_s=2.0, poll_s=0.05,
            barge_replay_gap_s=0.02, barge_listen_wait_s=0.2,
            audio_settle_s=0.0, output_volume=70, mic_duck=0.2,
            initial_audio=False,
        )
        ws = BargeWS()
        audio = FakeAudio()
        events: list[tuple[str, dict]] = []
        stop = threading.Event()
        engine = omni_realtime.RealtimeEngine(
            config=cfg, frame_fn=lambda: JPEG, audio_factory=lambda: audio,
            ws_connect=lambda _k, _u: FakeConnect(ws), prompt="p", stop_event=stop,
            on_event=lambda k, p: events.append((k, p)),
        )
        task = asyncio.create_task(engine.run())
        # 等首个音频开始播放
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if audio.speakers and audio.speakers[0].puts and any(
                    e[0] == "text" for e in events):
                break
            await asyncio.sleep(0.02)
        assert audio.speakers and audio.speakers[0].puts
        first_speaker = audio.speakers[0]
        # 先导安静块完成 warmup，再持续“人声”约 0.4s
        for _ in range(25):
            audio.emit_near(QUIET, QUIET)
            await asyncio.sleep(0.04)
        for _ in range(10):
            audio.emit_near(LOUD, POST_LOUD)
            await asyncio.sleep(0.05)
        # 等 FL 发出；停播后需要用户继续说 ~0.25s 才会确认打断，所以这里持续喂语音
        deadline = time.monotonic() + 2.0
        fl_idx = None
        while time.monotonic() < deadline:
            audio.emit_near(LOUD, POST_LOUD)
            for i, m in enumerate(ws.sent):
                if m.get("type") == "input.append" and (m.get("input") or {}).get("force_listen"):
                    fl_idx = i
                    break
            if fl_idx is not None:
                break
            await asyncio.sleep(0.02)
        assert fl_idx is not None, [m.get("type") for m in ws.sent]
        fl = ws.sent[fl_idx]["input"]
        assert base64.b64decode(fl["audio"]) == b"\x00" * omni_realtime.MAX_AUDIO
        # 打断后必须停掉旧扬声器并重建新的播放通道
        assert first_speaker.stopped is True
        assert audio.stopped_speaker >= 1
        assert audio.started_speaker >= 2
        assert any(e[0] == "interrupted" for e in events)
        # FL 后跟着重放的用户语音（非全零、非 FL）；现在 FL/listen 后要等 0.35s
        # 收全用户话尾再取快照，重放会比 FL 晚到。
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            replay = ws.sent[fl_idx + 1:]
            if any(
                m.get("type") == "input.append" and not (m.get("input") or {}).get("force_listen")
                and base64.b64decode((m.get("input") or {}).get("audio", "")) != b"\x00" * omni_realtime.MAX_AUDIO
                for m in replay):
                break
            await asyncio.sleep(0.02)
        replay = ws.sent[fl_idx + 1:]
        assert replay and any(
            m.get("type") == "input.append" and not (m.get("input") or {}).get("force_listen")
            and base64.b64decode((m.get("input") or {}).get("audio", "")) != b"\x00" * omni_realtime.MAX_AUDIO
            for m in replay)
        # 重放必须是 post-AEC/pre-duck 的 pre 块：振幅保持 LOUD（9000），
        # 不能取 duck 后的 POST_LOUD（2400），否则 MAP 容易识别失败。
        replay_pcm = b"".join(
            base64.b64decode((m.get("input") or {}).get("audio", ""))
            for m in replay
            if m.get("type") == "input.append"
            and not (m.get("input") or {}).get("force_listen")
        )
        samples = struct.unpack(f"<{len(replay_pcm) // 2}h", replay_pcm)
        assert samples and max(abs(x) for x in samples) >= 7000
        # 新回答文本到达（旧「先炒鸡蛋」在打断时已清）
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if any(k == "text" and "盐和糖" in str(p.get("text", "")) for k, p in events):
                break
            await asyncio.sleep(0.02)
        assert any(k == "text" and "盐和糖" in str(p.get("text", "")) for k, p in events)
        interrupted_at = next(i for i, e in enumerate(events) if e[0] == "interrupted")
        assert not any(k == "text" and "先炒鸡蛋" in str(p.get("text", ""))
                       for k, p in events[interrupted_at + 1:])
        stop.set()
        await asyncio.wait_for(task, timeout=3.0)
        assert audio.stopped_mic and audio.stopped_speaker
    asyncio.run(go())
