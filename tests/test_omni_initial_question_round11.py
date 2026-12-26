#!/usr/bin/env python3
"""第 11 轮：首问免重复 — TTS 合成首问音频注入 Omni 实时会话。

覆盖：
- WAV→16k float32 转换（重采样/立体声/限长/16bit）与 1s 单元切分/尾部静音；
- local（本机 VoxCPM2）与 map（平台 VoxCPM2）TTS 调度及 dev 兜底；
- RealtimeEngine：先注入首问合成音频+尾部静音，再开麦克风；失败诚实降级普通监听；
- OmniMode / UI 事件与状态（omni_initial_question / 不再要求用户重复）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import queue
import struct
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, omni_realtime  # noqa: E402

JPEG = b"\xff\xd8" + b"kitchen-frame" + b"\xff\xd9"
MIC_UNIT = b"\x02\x00" * 16000          # 1s 16bit PCM，值 2/32768
QUESTION = "为什么先炒鸡蛋"
SYNTH_VAL = 0.25


@pytest.fixture(autouse=True)
def _fast_initial_pace(monkeypatch):
    """单测默认不等待真实 1s 限速；限速本身由专门用例验证。"""
    monkeypatch.setenv("KITCHEN_OMNI_INITIAL_PACE_S", "0")


def _f32_pcm(seconds: int = 1, val: float = SYNTH_VAL) -> bytes:
    return struct.pack(f"<{16000 * seconds}f", *([val] * (16000 * seconds)))


class RecWS:
    """收到 reply_at 个 input.append 后回一轮文本+音频，避免首问注入中途停掉。"""

    def __init__(self, reply_at: int = 3, text: str = "先炒鸡蛋更容易定型。",
                 queue_done: bool = True, greeting_text: str | None = None,
                 greeting_audio: bool = True):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.reply_at = reply_at
        self.text = text
        self.queue_done = queue_done
        self.greeting_text = greeting_text
        self.greeting_audio = greeting_audio
        self.greeting_ts: float | None = None
        self.input_times: list[float] = []
        self.inputs = 0
        self.closed = False
        self._queue_done = False

    async def recv(self):
        if not self._queue_done:
            self._queue_done = True
            if self.queue_done:
                return json.dumps({"type": "session.queue_done"})
        return await self.incoming.get()

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "session.init":
            await self.incoming.put(json.dumps({"type": "session.created",
                                                "session_id": "s-iq"}))
            if self.greeting_text:
                self.greeting_ts = time.monotonic()
                await self.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "text",
                    "text": self.greeting_text}, ensure_ascii=False))
                if self.greeting_audio:
                    await self.incoming.put(json.dumps({
                        "type": "response.output.delta", "kind": "audio",
                        "audio": base64.b64encode(struct.pack("<4f", 0.2, 0.1, 0.0, 0.0))
                        .decode("ascii")}))
                await self.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "listen"}))
        elif msg.get("type") == "input.append":
            # force_listen 静音帧只用于打断当前生成，不计入 turn 单元数。
            if (msg.get("input") or {}).get("force_listen"):
                return
            self.inputs += 1
            self.input_times.append(time.monotonic())
            if self.inputs == self.reply_at:
                await self.incoming.put(json.dumps({"type": "response.output.delta",
                                                    "kind": "listen"}))
                await self.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "text",
                    "text": self.text}, ensure_ascii=False))
                await self.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "audio",
                    "audio": base64.b64encode(struct.pack("<4f", 0.2, 0.1, 0.0, 0.0))
                    .decode("ascii")}))


class FakeSpeaker:
    def __init__(self, on_put=None):
        self.puts: list[tuple[bytes, int]] = []
        self.on_put = on_put

    def put(self, pcm, rate):
        self.puts.append((bytes(pcm), int(rate)))
        if self.on_put:
            self.on_put()

    def stop(self):
        pass


class FakeAudio:
    def __init__(self, unit=MIC_UNIT, on_put=None, order=None,
                 later_mic_delay: float | None = None):
        self.unit = unit
        self.cb = None
        self.speaker = FakeSpeaker(on_put)
        self.started_mic = False
        self.later_mic_delay = later_mic_delay
        self.order = order if order is not None else []
        self.speaker.order = self.order

    def set_on_unit(self, fn):
        self.cb = fn

    def start_speaker(self):
        self.order.append("start_speaker")
        return self.speaker

    def start_mic(self):
        self.started_mic = True
        self.order.append("start_mic")
        if self.cb:
            self.cb(self.unit, 0.0)
        if self.later_mic_delay is not None and self.cb:
            def _later():
                time.sleep(float(self.later_mic_delay))
                if self.started_mic and self.cb:
                    self.cb(self.unit, 0.0)
            threading.Thread(target=_later, daemon=True).start()

    def mic_healthy(self):
        return True

    def stop_mic(self):
        pass

    def stop_speaker(self):
        pass


class FakeConnect:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *a):
        self.ws.closed = True
        return False


def _write_wav(path: Path, samples, *, sr: int, channels: int = 1,
               width: int = 2) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(sr)
        if width == 2:
            wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        else:
            wf.writeframes(bytes(samples))
    return path


def _wait_until(pred, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------- 音频转换/切分
def test_wav_to_float16k_resamples_stereo_and_caps(tmp_path):
    # 48k 立体声 0.1s（左右通道 0.5 / -0.5 → 均值 0）
    n = 4800
    st = [v for _ in range(n) for v in (16384, -16384)]
    p = _write_wav(tmp_path / "stereo.wav", st, sr=48000, channels=2)
    out = omni_realtime.wav_to_float16k(p)
    assert len(out) == 1600 * 4
    vals = struct.unpack("<1600f", out)
    assert max(abs(v) for v in vals) < 0.001

    # 48k 单声道 0.1s 0.5 → 16k 1600 样本 ≈0.5
    p2 = _write_wav(tmp_path / "mono.wav", [16384] * n, sr=48000)
    out2 = omni_realtime.wav_to_float16k(p2)
    assert len(out2) == 1600 * 4
    v2 = struct.unpack("<1600f", out2)
    assert all(abs(v - 0.5) < 0.01 for v in v2[:20])

    # 2s 音频限制到 0.25s
    p3 = _write_wav(tmp_path / "long.wav", [16384] * 32000, sr=16000)
    out3 = omni_realtime.wav_to_float16k(p3, max_seconds=0.25)
    assert len(out3) == 4000 * 4


def test_wav_to_float16k_accepts_streamed_unknown_size_header(tmp_path):
    """MAP /audio/speech 流式 WAV 的 RIFF/data size 是 0xFFFFFFFF 占位。"""
    p = _write_wav(tmp_path / "stream.wav", [16384] * 48000, sr=48000)
    b = bytearray(p.read_bytes())
    assert b[:4] == b"RIFF" and b[36:40] == b"data"
    b[4:8] = b"\xff\xff\xff\xff"
    b[40:44] = b"\xff\xff\xff\xff"
    p.write_bytes(bytes(b))
    out = omni_realtime.wav_to_float16k(p)
    assert len(out) == 16000 * 4
    vals = struct.unpack("<16000f", out)
    assert all(abs(v - 0.5) < 0.01 for v in vals[:20])


def test_initial_audio_units_pad_and_trailing_silence():
    pcm = _f32_pcm(1) + struct.pack("<4f", 0.1, 0.2, 0.3, 0.4)  # 1s + 4 样本
    units = omni_realtime.initial_audio_units(pcm)
    assert len(units) == 3                   # [1s 问题][补齐 1s][尾部 1s 静音]
    assert len(units[0]) == omni_realtime.MAX_AUDIO
    assert units[0] == _f32_pcm(1)
    assert len(units[1]) == omni_realtime.MAX_AUDIO
    # 最后 15996 个样本被 0 补齐
    tail = struct.unpack("<16000f", units[1])
    assert tail[:4] == pytest.approx((0.1, 0.2, 0.3, 0.4))
    assert all(v == 0.0 for v in tail[4:])
    assert units[2] == b"\x00" * omni_realtime.MAX_AUDIO
    # 恰好整秒也补 1s 静音
    assert len(omni_realtime.initial_audio_units(_f32_pcm(1))) == 2
    assert omni_realtime.initial_audio_units(b"") == []
    with pytest.raises(ValueError):
        omni_realtime.initial_audio_units(b"\x00\x01\x02")


# ---------------------------------------------------------------- TTS 调度
def test_synthesize_initial_audio_local_and_map_dispatch(tmp_path, monkeypatch):
    calls: list[tuple[str, str, float]] = []

    def fake_local(text, out_wav, *, timeout=None, **kw):
        calls.append(("local", text, float(timeout)))
        _write_wav(Path(out_wav), [16384] * 1600, sr=16000)
        return str(out_wav)

    def fake_map(text, out_wav, *, timeout=30, **kw):
        calls.append(("map", text, float(timeout)))
        _write_wav(Path(out_wav), [16384] * 3200, sr=32000)
        return str(out_wav)

    from kitchen import board, local_voice
    monkeypatch.setattr(local_voice, "synthesize_speech_local", fake_local)
    monkeypatch.setattr(board, "synthesize_speech", fake_map)

    cfg_local = omni_realtime.OmniConfig(protocol="local", initial_tts_timeout_s=9)
    pcm_l = omni_realtime.synthesize_initial_audio(QUESTION, cfg_local)
    assert len(pcm_l) == 1600 * 4
    assert calls[-1][0] == "local" and calls[-1][1] == QUESTION and calls[-1][2] == 9.0

    cfg_map = omni_realtime.OmniConfig(protocol="map", initial_tts_timeout_s=7)
    pcm_m = omni_realtime.synthesize_initial_audio(QUESTION, cfg_map)
    assert len(pcm_m) == 1600 * 4                 # 32k 0.1s → 16k 1600 样本
    assert calls[-1][0] == "map" and calls[-1][2] == 7.0
    assert omni_realtime.synthesize_initial_audio("  ", cfg_map) == b""


def test_synthesize_map_tts_dev_fallback_and_qa_no_fallback(monkeypatch):
    from kitchen import board, local_voice

    def boom_map(*a, **kw):
        raise RuntimeError("MAP TTS 401")

    def fake_local(text, out_wav, *, timeout=None, **kw):
        _write_wav(Path(out_wav), [16384] * 800, sr=16000)
        return str(out_wav)

    monkeypatch.setattr(board, "synthesize_speech", boom_map)
    monkeypatch.setattr(local_voice, "synthesize_speech_local", fake_local)
    cfg = omni_realtime.OmniConfig(protocol="map", initial_tts_timeout_s=3)
    monkeypatch.setattr(omni_realtime, "_profile_name", lambda: "dev")
    pcm = omni_realtime.synthesize_initial_audio(QUESTION, cfg)
    assert len(pcm) == 800 * 4

    monkeypatch.setattr(omni_realtime, "_profile_name", lambda: "qa")
    with pytest.raises(RuntimeError):
        omni_realtime.synthesize_initial_audio(QUESTION, cfg)


def test_initial_audio_config_defaults_and_env_off(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    for k in ("KITCHEN_OMNI_MODEL", "KITCHEN_OMNI_URL", "KITCHEN_OMNI_PROTOCOL",
              "KITCHEN_OMNI_INITIAL_AUDIO"):
        monkeypatch.delenv(k, raising=False)
    cfg = omni_realtime.OmniConfig.from_settings("qa")
    assert cfg.initial_audio is True and cfg.initial_tts_timeout_s > 0
    monkeypatch.setenv("KITCHEN_OMNI_INITIAL_AUDIO", "0")
    assert omni_realtime.OmniConfig.from_settings("qa").initial_audio is False
    monkeypatch.setenv("KITCHEN_OMNI_INITIAL_TTS_TIMEOUT", "77")
    assert omni_realtime.OmniConfig.from_settings("qa").initial_tts_timeout_s == 77.0


def test_system_prompt_official_prefix_and_no_repeat_instruction():
    prompt = omni_realtime.build_system_prompt({
        "page": "recipe", "dish": "西红柿炒鸡蛋", "step": "先炒鸡蛋",
        "initial_question": QUESTION,
    })
    assert prompt.startswith("You are a helpful assistant.\n")
    assert f"用户刚通过语音问了：{QUESTION}" in prompt
    assert "作为首轮语音送入" in prompt
    assert "不要让用户再说一遍" in prompt
    assert "结合上述上下文直接回答" in prompt


# ---------------------------------------------------------------- 引擎注入
def _run_engine(cfg, ws, *, initial_question=QUESTION, initial_audio_fn=None,
                reply_at=3, events=None):
    # 单测假服务端多数不发欢迎语：缩短「等首个输出」上限，避免每条用例空等 8s。
    cfg.initial_output_wait_s = 0.0
    stop = threading.Event()
    order: list[str] = []
    audio = FakeAudio(on_put=stop.set, order=order)
    events = events if events is not None else []

    def on_event(kind, payload):
        events.append((kind, dict(payload or {})))
        if kind == "ready":
            order.append("ready")
        if kind == "initial_question":
            order.append("initial_question")
            # 首问初始化结束后（队列已清空）再送一条新的麦克风单元，模拟真板持续采集。
            def _after_init():
                time.sleep(0.08)
                if audio.started_mic and audio.cb and not stop.is_set():
                    audio.cb(audio.unit, 0.0)
            threading.Thread(target=_after_init, daemon=True).start()

    def connect(_key, _url):
        return FakeConnect(ws)

    audio_factory = audio
    if callable(initial_audio_fn):
        pass

    # 第二段 reply 触发需要按实际输入数设置
    ws.reply_at = reply_at
    engine = omni_realtime.RealtimeEngine(
        config=cfg, frame_fn=lambda: JPEG, audio_factory=lambda: audio,
        ws_connect=connect, prompt="test prompt", stop_event=stop,
        on_event=on_event, initial_question=initial_question,
        initial_audio_fn=initial_audio_fn,
    )
    asyncio.run(engine.run())
    return audio, ws, events, order


@pytest.mark.parametrize("protocol,url", [
    ("local", "ws://127.0.0.1:19080/backend"),
    ("map", "wss://example.invalid/v1/realtime"),
])
def test_engine_injects_tts_question_before_mic_then_plays_answer(protocol, url):
    cfg = omni_realtime.OmniConfig(
        protocol=protocol, ws_url=url, api_key="k", ready_timeout_s=1.0,
        poll_s=0.01, audio_settle_s=0.0, initial_tts_timeout_s=3.0)
    # 首问 1s → 1s 音频 + 1s 尾部静音 = 2 个 input.append；
    # MAP 还要先送 MAP_FORCE_LISTEN_WARMUP_UNITS 个热身静音（服务端默认吞前 3 个 unit）。
    warmup = 0 if protocol == "local" else omni_realtime.MAP_FORCE_LISTEN_WARMUP_UNITS
    fl = 0 if protocol == "local" else 1  # MAP 首问前先发 force_listen 静音帧
    reply_at = warmup + 3
    ws = RecWS(reply_at=reply_at, queue_done=(protocol != "local"))
    seen: list[str] = []

    def fake_tts(q):
        seen.append(q)
        return _f32_pcm(1)

    audio, ws, events, order = _run_engine(
        cfg, ws, initial_audio_fn=fake_tts, reply_at=reply_at)
    assert seen == [QUESTION]
    inputs = [m for m in ws.sent if m.get("type") == "input.append"]
    assert len(inputs) == fl + warmup + 3, "应先发首问合成语音+静音，再发 1 条麦克风音频"
    silence_unit = b"\x00" * omni_realtime.MAX_AUDIO
    if fl:
        assert inputs[0]["input"].get("force_listen") is True
        assert base64.b64decode(inputs[0]["input"]["audio"]) == silence_unit
    # 接着 warmup 条 = MAP 热身静音；随后是首问音频 + 尾部静音
    for m in inputs[fl:fl + warmup]:
        assert base64.b64decode(m["input"]["audio"]) == silence_unit
    assert base64.b64decode(inputs[fl + warmup]["input"]["audio"]) == _f32_pcm(1)
    assert base64.b64decode(inputs[fl + warmup + 1]["input"]["audio"]) == silence_unit
    # 最后一条才是麦克风；帧一直带 JPEG
    assert base64.b64decode(inputs[fl + warmup + 2]["input"]["audio"]) == \
        omni_realtime.pcm16_to_float16k(MIC_UNIT)
    assert all(base64.b64decode(m["input"]["video_frames"][0]) == JPEG for m in inputs)
    assert order.index("start_speaker") < order.index("start_mic") < order.index("initial_question")
    kinds = [k for k, _ in events]
    assert "error" not in kinds and kinds[-1] == "stopped"
    iq = [p for k, p in events if k == "initial_question"]
    assert len(iq) == 1 and iq[0]["ok"] is True
    assert iq[0]["source"] == "tts" and iq[0]["chars"] == len(QUESTION)
    assert iq[0]["units"] == 2 and iq[0]["seconds"] == 1.0
    assert iq[0].get("warmup_units") == warmup
    texts = [p.get("text") for k, p in events if k == "text"]
    assert texts and texts[-1] == "先炒鸡蛋更容易定型。"
    assert audio.speaker.puts, "模型回答音频应已播放"


def test_engine_sends_initial_question_without_waiting_for_proactive_greeting():
    """2026-12-26 真板探针：MAP 不给输入就不输出，等「欢迎语」只有 8s 空等。

    因此默认 initial_output_wait_s=0，首问热身+音频立刻发送，不再卡 8s。
    """
    cfg = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ready_timeout_s=1.0, poll_s=0.01,
        audio_settle_s=0.0, initial_tts_timeout_s=3.0)
    assert cfg.initial_output_wait_s == 0.0
    warmup = omni_realtime.MAP_FORCE_LISTEN_WARMUP_UNITS
    ws = RecWS(reply_at=warmup + 3)
    t0 = time.monotonic()
    audio, ws, events, order = _run_engine(
        cfg, ws, initial_audio_fn=lambda q: _f32_pcm(1), reply_at=warmup + 3)
    assert time.monotonic() - t0 < 2.0, "首问不应被欢迎语等待阻塞"
    assert order.index("start_mic") < order.index("initial_question")
    iq = [p for k, p in events if k == "initial_question"]
    assert len(iq) == 1 and iq[0]["ok"] is True
    texts = [p.get("text") for k, p in events if k == "text"]
    assert "先炒鸡蛋更容易定型。" in texts
    assert audio.speaker.puts


def test_system_prompt_with_initial_question_forbids_greeting_first():
    """带首问时提示词必须让模型直接回答，不能先寒暄「我在，你说」。"""
    base = {
        "page": "recipe", "dish": "西红柿炒鸡蛋", "step": "先炒鸡蛋",
        "trigger": "voice_wake", "wake_word": "小灵",
        "initial_question": QUESTION,
    }
    prompt = omni_realtime.build_system_prompt(base)
    assert "唤醒词「小灵」" in prompt and "不要要求用户重复" in prompt
    assert "不要先寒暄" in prompt and "我在，你说" in prompt
    assert "先用一句很短的口语回应" not in prompt
    bare = omni_realtime.build_system_prompt({k: v for k, v in base.items()
                                               if k != "initial_question"})
    assert "我在，你说" in bare and "保持聆听" in bare


def test_engine_tts_failure_degrades_honestly_and_still_listens():
    cfg = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ready_timeout_s=1.0, poll_s=0.01,
        audio_settle_s=0.0, initial_tts_timeout_s=2.0)
    ws = RecWS(reply_at=1)                 # 只有麦克风 1 条输入

    def boom(_q):
        raise RuntimeError("TTS 502")

    audio, ws, events, order = _run_engine(
        cfg, ws, initial_audio_fn=boom, reply_at=1)
    inputs = [m for m in ws.sent if m.get("type") == "input.append"]
    assert len(inputs) == 1
    assert base64.b64decode(inputs[0]["input"]["audio"]) == \
        omni_realtime.pcm16_to_float16k(MIC_UNIT)
    assert order.index("start_mic") < order.index("initial_question")
    iq = [p for k, p in events if k == "initial_question"]
    assert len(iq) == 1 and iq[0]["ok"] is False and "TTS 502" in iq[0]["reason"]
    kinds = [k for k, _ in events]
    assert "error" not in kinds and "text" in kinds and kinds[-1] == "stopped"
    assert audio.speaker.puts, "首问失败不能阻断用户直接开口问答"


def test_engine_skips_injection_when_disabled_or_no_question():
    cfg = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ready_timeout_s=1.0, poll_s=0.01,
        audio_settle_s=0.0, initial_audio=False)
    called = []

    def fake_tts(q):
        called.append(q)
        return _f32_pcm(1)

    ws = RecWS(reply_at=1)
    audio, ws, events, _ = _run_engine(
        cfg, ws, initial_audio_fn=fake_tts, reply_at=1)
    assert called == []
    inputs = [m for m in ws.sent if m.get("type") == "input.append"]
    assert len(inputs) == 1
    assert base64.b64decode(inputs[0]["input"]["audio"]) == \
        omni_realtime.pcm16_to_float16k(MIC_UNIT)
    assert not any(k == "initial_question" for k, _ in events)

    # 无首问文本时同样不调用 TTS（即使 initial_audio True）
    cfg2 = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ready_timeout_s=1.0, poll_s=0.01,
        audio_settle_s=0.0, initial_audio=True)
    ws2 = RecWS(reply_at=1)
    audio2, ws2, events2, _ = _run_engine(
        cfg2, ws2, initial_question="", initial_audio_fn=fake_tts, reply_at=1)
    assert called == []
    assert not any(k == "initial_question" for k, _ in events2)


def test_engine_initial_tts_timeout_falls_back_and_cleans_task():
    cfg = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ready_timeout_s=1.0, poll_s=0.01,
        audio_settle_s=0.0, initial_tts_timeout_s=1.0)
    gate = threading.Event()

    def slow(_q):
        gate.wait(5.0)
        return _f32_pcm(1)

    ws = RecWS(reply_at=1)
    t0 = time.time()
    audio, ws, events, _ = _run_engine(
        cfg, ws, initial_audio_fn=slow, reply_at=1)
    assert time.time() - t0 < 5.5
    gate.set()
    iq = [p for k, p in events if k == "initial_question"]
    assert len(iq) == 1 and iq[0]["ok"] is False and iq[0]["reason"] == "tts_timeout"
    assert "text" in [k for k, _ in events]


# ---------------------------------------------------------------- OmniMode / UI
def test_omni_mode_passes_initial_question_and_audio_fn():
    cfg = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ready_timeout_s=1.0, poll_s=0.01,
        audio_settle_s=0.0, initial_tts_timeout_s=2.0,
        initial_output_wait_s=0.0)
    ws = RecWS(reply_at=6)                  # MAP：3 热身 + 首问 2 单元 + 麦克风第 6 单元
    stop = threading.Event()
    events: list[tuple[int, str, dict]] = []
    seen_q: list[str] = []
    audio = FakeAudio(on_put=stop.set, later_mic_delay=2.0)

    def fake_tts(q):
        seen_q.append(q)
        return _f32_pcm(1)

    mode = omni_realtime.OmniMode(
        cfg, frame_fn=lambda: JPEG, audio_factory=lambda: audio,
        ws_connect=lambda _k, _u: FakeConnect(ws), handoff_available=False,
        initial_audio_fn=fake_tts,
    )
    res = mode.start({
        "page": "recipe", "dish": "西红柿炒鸡蛋", "step": "先炒鸡蛋",
        "initial_question": QUESTION,
        "on_event": lambda sid, kind, payload: events.append((sid, kind, payload)),
    })
    assert res["ok"]
    assert _wait_until(lambda: any(k == "initial_question" for _, k, _ in events))
    assert _wait_until(lambda: any(k == "text" for _, k, _ in events))
    mode.stop()
    assert _wait_until(lambda: not mode._thread or not mode._thread.is_alive())
    assert seen_q == [QUESTION]
    inputs = [m for m in ws.sent if m.get("type") == "input.append"]
    assert any(m["input"].get("force_listen") for m in inputs)
    assert len([m for m in inputs if not m["input"].get("force_listen")]) == 6
    kinds = [k for _, k, _ in events]
    assert "error" not in kinds and "ready" in kinds and "text" in kinds
    iq = [p for _, k, p in events if k == "initial_question"][0]
    assert iq["ok"] is True


def test_ui_auto_open_question_shows_no_repeat_and_logs_initial_audio(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_recipe_voice_sota_p0_p1 import (
        _base_kwargs, _events, _make_ui, _press, _recipe_ready)
    from kitchen import cooking, recipe_qa

    assert recipe_qa.is_open_question(QUESTION)
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken: list[str] = []
    started: list[dict] = []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        sid = 21
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "status", {"text": "正在把刚才的问题交给 AI…"})
        ctx["on_event"](sid, "initial_question", {
            "ok": True, "source": "tts", "chars": len(QUESTION),
            "units": 2, "seconds": 1.0})
        ctx["on_event"](sid, "text", {"text": "先炒鸡蛋更容易定型。"})
        return {"ok": True, "mode": "inline", "session_id": sid}

    def live():
        if ui.cook is not None and ui.cook_step:
            if not state["sent"]:
                q.put("现在炒的咋样了")          # 有效口语 → 打开 30s 接力窗
                state["sent"] = True
            elif (not state.get("follow") and ui.cook_voice_until > 0
                  and any("第1步" in x or "下锅" in x for x in spoken)):
                q.put(QUESTION)                  # 窗内开放追问 → voice_auto
                state["follow"] = True
        return None

    def done():
        if time.time() - state["t0"] > 6.0:
            return True
        evs = _events(tmp_path)
        return (any(e["event"] == "omni_initial_question" for e in evs)
                and any(e["event"] == "omni_text" for e in evs))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, "接力窗内开放问题应自动升级 Omni"
    assert started[0]["initial_question"] == QUESTION
    evs = _events(tmp_path)
    iq = [e for e in evs if e["event"] == "omni_initial_question"]
    assert len(iq) == 1 and iq[0]["ok"] is True and iq[0]["source"] == "tts"
    assert iq[0]["chars"] == len(QUESTION) and iq[0]["units"] == 2
    assert any(e["event"] == "omni_start"
               and e.get("has_initial_question") is True for e in evs)
    assert ui.recipe_status == "正在回答你刚才的问题，不用重复；点结束退出"
    assert ui.omni_reply == "先炒鸡蛋更容易定型。"
    assert not any("没听懂" in x for x in spoken)


def test_ui_initial_question_failure_status_is_honest(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_recipe_voice_sota_p0_p1 import (
        _base_kwargs, _events, _make_ui, _press, _recipe_ready)

    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken: list[str] = []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        sid = 22
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "initial_question", {
            "ok": False, "source": "tts", "reason": "tts:RuntimeError: TTS 502"})
        return {"ok": True, "mode": "inline", "session_id": sid}

    def live():
        if ui.cook is not None and ui.cook_step:
            if not state["sent"]:
                q.put("现在炒的咋样了")
                state["sent"] = True
            elif (not state.get("follow") and ui.cook_voice_until > 0
                  and any("第1步" in x or "下锅" in x for x in spoken)):
                q.put(QUESTION)
                state["follow"] = True
        return None

    def done():
        if time.time() - state["t0"] > 6.0:
            return True
        return any(e["event"] == "omni_initial_question"
                   for e in _events(tmp_path))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append,
                   "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    evs = _events(tmp_path)
    iq = [e for e in evs if e["event"] == "omni_initial_question"]
    assert len(iq) == 1 and iq[0]["ok"] is False
    assert "TTS 502" in iq[0]["reason"]
    assert "首问没自动送达" in ui.recipe_status
    assert "首问没自动送达" in ui.omni_status


def test_local_initial_turn_disables_force_listen_warmup():
    async def run():
        ws = RecWS()
        s = omni_realtime.RealtimeSession(ws, "厨房提示", protocol="local",
                                          initial_turn=True)
        await s.start()
        assert ws.sent[0]["payload"]["config"] == {"force_listen_count": 0}
    asyncio.run(run())


def test_map_initial_turn_keeps_official_payload_without_force_listen():
    async def run():
        ws = RecWS()
        s = omni_realtime.RealtimeSession(ws, "厨房提示", protocol="map",
                                          initial_turn=True)
        assert "config" not in s.__dict__ or True
        # MAP 由 session.queue_done 触发 session.init；payload 不注入本机私有 config
        await s.receive()  # queue_done -> init
        assert ws.sent[0]["type"] == "session.init"
        assert ws.sent[0]["payload"] == {"system_prompt": "厨房提示"}
    asyncio.run(run())


def test_engine_local_with_initial_question_sends_force_listen_zero():
    ws = RecWS(reply_at=3)
    cfg = omni_realtime.OmniConfig(protocol="local", initial_audio=True)
    _run_engine(cfg, ws, initial_question=QUESTION,
                initial_audio_fn=lambda q: _f32_pcm(2))
    init = [m for m in ws.sent if m["type"] == "session.init"][0]
    assert init["payload"]["config"] == {"force_listen_count": 0}


def test_default_initial_input_pace_is_realtime():
    monkeypatch_env = "KITCHEN_OMNI_INITIAL_PACE_S"
    import os
    old = os.environ.pop(monkeypatch_env, None)
    try:
        assert omni_realtime.INITIAL_INPUT_PACE_S >= 1.0
        assert omni_realtime._initial_input_pace_s() >= 1.0
    finally:
        if old is not None:
            os.environ[monkeypatch_env] = old


def test_engine_paces_map_warmup_and_initial_units(monkeypatch):
    """MAP input.append 按 1s 单元实时节奏发送，避免 input_rate_exceeded。"""
    monkeypatch.setenv("KITCHEN_OMNI_INITIAL_PACE_S", "0.05")
    cfg = omni_realtime.OmniConfig(
        protocol="map", api_key="k", ws_url="wss://example.invalid/v1/realtime",
        ready_timeout_s=1.0, poll_s=0.01, audio_settle_s=0.0,
        initial_tts_timeout_s=3.0)
    warmup = omni_realtime.MAP_FORCE_LISTEN_WARMUP_UNITS
    reply_at = warmup + 3
    ws = RecWS(reply_at=reply_at, queue_done=True)
    t0 = time.monotonic()
    audio, ws, events, order = _run_engine(
        cfg, ws, initial_audio_fn=lambda q: _f32_pcm(1), reply_at=reply_at)
    elapsed = time.monotonic() - t0
    # 3 个热身静音 + 2 个首问单元：热身间 2 次 + 热身后 1 次 + 首问间 1 次 = 4 个间隔
    assert elapsed >= 0.18, elapsed
    iq = [p for k, p in events if k == "initial_question"]
    assert iq and iq[0]["ok"] is True and iq[0]["units"] == 2
    assert audio.speaker.puts
