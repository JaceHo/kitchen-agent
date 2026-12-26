#!/usr/bin/env python3
"""dev Mac 本机 MiniCPM-o 4.5（llama-omni-server /backend）接入测试。"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import threading
import time
import wave
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import local_omni, omni_realtime  # noqa: E402

JPEG = b"\xff\xd8" + b"dev-frame" + b"\xff\xd9"


class SeqWS:
    def __init__(self, incoming=None):
        self.incoming = list(incoming or [])
        self.sent: list[dict] = []

    async def recv(self):
        if not self.incoming:
            await asyncio.sleep(30)
        return json.dumps(self.incoming.pop(0), ensure_ascii=False)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


class LocalScriptedWS:
    """模拟 llama-omni-server /backend：收到 session.init 才回 session.created。"""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []

    async def recv(self):
        return await self.q.get()

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "session.init":
            await self.q.put(json.dumps({"type": "session.created",
                                         "session_id": "local-1"}))
        elif msg.get("type") == "input.append":
            await self.q.put(json.dumps({"type": "response.output.delta",
                                         "kind": "listen"}))
            await self.q.put(json.dumps({"type": "response.output.delta",
                                         "kind": "text", "text": "\n\n<thi"},
                                        ensure_ascii=False))
            await self.q.put(json.dumps({"type": "response.output.delta",
                                         "kind": "text", "text": "nk>\n先热锅"},
                                        ensure_ascii=False))
            pcm_f32 = struct.pack("<4f", 0.25, -0.25, 0.0, 0.5)
            await self.q.put(json.dumps({"type": "response.output.delta",
                                         "kind": "audio",
                                         "audio": base64.b64encode(pcm_f32).decode()}))
            await self.q.put(json.dumps({"type": "response.done"}))


class FakeConnect:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSpeaker:
    def __init__(self, on_put=None):
        self.puts = []
        self.on_put = on_put

    def put(self, pcm, rate):
        self.puts.append((bytes(pcm), int(rate)))
        if self.on_put:
            self.on_put()

    def stop(self):
        pass


class FakeAudio:
    def __init__(self, on_put=None):
        self.cb = None
        self.speaker = FakeSpeaker(on_put)

    def start_speaker(self):
        return self.speaker

    def set_on_unit(self, fn):
        self.cb = fn

    def start_mic(self):
        self.cb(b"\x01\x00" * 16000, 0.0)

    def mic_healthy(self):
        return True

    def stop_mic(self):
        pass

    def stop_speaker(self):
        pass


def _wait_until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------- 配置 / URL
def test_dev_config_selects_local_omni_without_map_key(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    for key in ("KITCHEN_OMNI_URL", "KITCHEN_OMNI_PROTOCOL", "KITCHEN_OMNI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(omni_realtime.settings, "model_api_key", lambda: "")
    cfg = omni_realtime.OmniConfig.from_settings("dev")
    assert cfg.protocol == "local"
    assert cfg.ws_url == "ws://127.0.0.1:19080/backend"
    assert cfg.model == "MiniCPM-o-4.5-GGUF"
    assert cfg.api_key == ""
    assert omni_realtime.resolve_ws_url(cfg, "dev") == "ws://127.0.0.1:19080/backend"
    mode = omni_realtime.OmniMode(cfg, frame_fn=lambda: JPEG,
                                  audio_factory=lambda: FakeAudio())
    assert mode.inline_unavailable_reason() == ""   # local 不要求 MAP_API_KEY
    assert mode.available() and not mode.handoff_available()


def test_qa_config_still_uses_map_protocol(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    monkeypatch.delenv("KITCHEN_OMNI_PROTOCOL", raising=False)
    monkeypatch.delenv("KITCHEN_OMNI_URL", raising=False)
    monkeypatch.setenv("MAP_API_KEY", "k")
    cfg = omni_realtime.OmniConfig.from_settings("qa")
    assert cfg.protocol == "map"
    assert omni_realtime.resolve_ws_url(cfg, "qa").startswith("wss://")
    assert "realtime" in omni_realtime.resolve_ws_url(cfg, "qa")


# ---------------------------------------------------------------- 协议
def test_local_session_handshake_events_and_close():
    ws = SeqWS([{"type": "session.created", "session_id": "local-1"},
                {"type": "response.output.delta", "kind": "text", "text": "好"},
                {"type": "response.output.delta", "kind": "audio",
                 "audio": base64.b64encode(struct.pack("<4f", 0.5, 0, 0, 0)).decode()},
                {"type": "response.done"},
                {"type": "session.closed", "reason": "client_done"}])
    sess = omni_realtime.RealtimeSession(ws, "厨房提示", protocol="local")

    async def go():
        await sess.start()
        assert ws.sent[0] == {"type": "session.init", "payload": {
            "system_prompt": "厨房提示", "mode": "full_duplex", "use_tts": True}}
        assert (await sess.receive())["type"] == "ready"
        await sess.send_input(omni_realtime.pcm16_to_float16k(b"\x00\x00" * 16000), JPEG)
        assert ws.sent[1]["type"] == "input.append"
        assert (await sess.receive()) == {"type": "text", "text": "好"}
        ev = await sess.receive()
        assert ev["type"] == "audio" and len(ev["pcm_f32_24k"]) == 16
        assert (await sess.receive())["type"] == "ignored"   # response.done
        assert (await sess.receive()) == {"type": "closed", "reason": "client_done"}
        n = len(ws.sent)
        await sess.close()                                    # local 不发 session.close
        assert len(ws.sent) == n and sess.state == "closed"

    asyncio.run(go())


def test_local_ws_connect_allows_loopback_without_api_key(monkeypatch):
    seen = {}

    class FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    def connect(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return FakeWS()

    fake = __import__("types").ModuleType("websockets")
    fake.__version__ = "15.0"
    fake.connect = connect
    monkeypatch.setitem(sys.modules, "websockets", fake)

    async def go():
        async with omni_realtime.default_ws_connect("", "ws://127.0.0.1:19080/backend"):
            pass

    asyncio.run(go())
    assert seen["url"].endswith("/backend")
    assert "additional_headers" not in seen["kwargs"]
    assert seen["kwargs"].get("ping_interval") is None
    with pytest.raises(ValueError):
        async def bad():
            async with omni_realtime.default_ws_connect("", "wss://api.modelbest.cn/v1/realtime"):
                pass
        asyncio.run(bad())


def test_map_ws_connect_disables_client_keepalive(monkeypatch):
    """云端 MAP 不保证回 client ping；关闭默认 20s 心跳避免 1011 ping timeout 掐断会话。"""
    seen = {}

    class FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    def connect(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return FakeWS()

    fake = __import__("types").ModuleType("websockets")
    fake.__version__ = "15.0"
    fake.connect = connect
    monkeypatch.setitem(sys.modules, "websockets", fake)

    async def go():
        async with omni_realtime.default_ws_connect(
                "k", "wss://api.modelbest.cn/v1/realtime"):
            pass

    asyncio.run(go())
    assert seen["kwargs"].get("ping_interval") is None
    assert "additional_headers" in seen["kwargs"]


def test_local_engine_roundtrip_ready_text_audio(monkeypatch):
    monkeypatch.setenv("KITCHEN_DEV_AUTOSTART", "0")   # 单测不触发 lifecycle
    cfg = omni_realtime.OmniConfig(
        protocol="local", model="MiniCPM-o-4.5-GGUF",
        ws_url="ws://127.0.0.1:19080/backend", api_key="",
        ready_timeout_s=1.0, poll_s=0.01, audio_settle_s=0.0)
    ws = LocalScriptedWS()
    stop = threading.Event()
    events: list[tuple[str, dict]] = []
    audio = FakeAudio(on_put=lambda: stop.set())
    engine = omni_realtime.RealtimeEngine(
        config=cfg, frame_fn=lambda: JPEG, audio_factory=lambda: audio,
        ws_connect=lambda _k, _u: FakeConnect(ws),
        stop_event=stop, on_event=lambda k, p=None: events.append((k, p or {})))
    asyncio.run(engine.run())
    kinds = [k for k, _ in events]
    assert "ready" in kinds and "text" in kinds and "stopped" in kinds
    assert "error" not in kinds
    assert ws.sent[0]["type"] == "session.init"
    assert ws.sent[0]["payload"]["mode"] == "full_duplex"
    assert any(m.get("type") == "input.append" for m in ws.sent)
    assert audio.speaker.puts and audio.speaker.puts[0][1] == 24000
    texts = [p.get("text") for k, p in events if k == "text"]
    assert texts == ["先热锅"]
    assert omni_realtime._local_display_text("\n<think>\n鸡蛋煎出形") == "鸡蛋煎出形"
    assert omni_realtime._local_display_text("好</thi") == "好"


# ---------------------------------------------------------------- Mac helpers
def test_file_audio_loops_units_and_counts_playback(tmp_path):
    p = tmp_path / "a.wav"
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
        wf.writeframes(b"\x01\x00" * 16000)
    audio = local_omni.FileOmniAudio(p)
    got = []
    audio.set_on_unit(got.append)
    speaker = audio.start_speaker()
    audio.start_mic()
    assert _wait_until(lambda: len(got) >= 1, timeout=2.0)
    assert len(got[0]) == 32000 and audio.mic_healthy()
    speaker.put(b"\x00" * 4800, 24000)
    assert audio.play_chunks == 1 and audio.played_bytes == 4800
    audio.stop_mic()
    audio.stop_speaker()


def test_make_dev_frame_fn_falls_back_to_fixture():
    fn = local_omni.make_dev_frame_fn(lambda: None)
    data = fn()
    assert data and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")
    assert local_omni.make_dev_frame_fn(lambda: b"not-jpeg")() == data
    assert local_omni.make_dev_frame_fn(lambda: JPEG)() == JPEG


def test_make_local_audio_factory_wav_and_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("KITCHEN_OMNI_AUDIO_WAV", raising=False)
    assert callable(local_omni.make_local_audio_factory())
    monkeypatch.setenv("KITCHEN_OMNI_AUDIO_WAV", str(tmp_path / "missing.wav"))
    assert local_omni.make_local_audio_factory() is None


def test_ensure_service_respects_autostart_zero(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.setenv("KITCHEN_DEV_AUTOSTART", "0")
    assert local_omni.ensure_service() is True
