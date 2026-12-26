#!/usr/bin/env python3
"""MiniCPM-o 实时问答（P0 交接 + P1 进程内会话）契约与反脆弱测试。"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import board, board_ui, omni_realtime  # noqa: E402

JPEG = b"\xff\xd8" + b"kitchen-frame" + b"\xff\xd9"


# ---------------------------------------------------------------- fakes
class SeqWS:
    """按列表返回事件的假 WebSocket（协议单测用）。"""

    def __init__(self, incoming=None):
        self.incoming = list(incoming or [])
        self.sent: list[dict] = []

    async def recv(self):
        if not self.incoming:
            raise asyncio.QueueEmpty()
        return json.dumps(self.incoming.pop(0), ensure_ascii=False)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


class ScriptedWS:
    """收到 session.init / input.append 后自动回事件的假 WebSocket（引擎测试用）。"""

    def __init__(self, reply=True, text=("可以", "翻面"), send_audio=True):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.reply = reply
        self.text = text
        self.send_audio = send_audio
        self.closed = False
        self._queue_done_sent = False

    async def recv(self):
        if not self._queue_done_sent:
            self._queue_done_sent = True
            return json.dumps({"type": "session.queue_done"})
        return await self.incoming.get()

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "session.init":
            await self.incoming.put(json.dumps({"type": "session.created",
                                                "session_id": "s-1"}))
        elif msg.get("type") == "input.append" and self.reply:
            await self.incoming.put(json.dumps({"type": "response.output.delta",
                                                "kind": "listen"}))
            for chunk in self.text:
                await self.incoming.put(json.dumps({"type": "response.output.delta",
                                                    "kind": "text", "text": chunk},
                                                   ensure_ascii=False))
            if self.send_audio:
                pcm_f32 = struct.pack("<4f", 0.5, -0.5, 0.0, 1.2)
                await self.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "audio",
                    "audio": base64.b64encode(pcm_f32).decode("ascii"),
                }))


class HangingWS:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def recv(self):
        await asyncio.sleep(30)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


class FakeConnect:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, exc_type, exc, tb):
        self.ws.closed = True
        return False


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
    def __init__(self, unit=b"\x01\x00" * 16000, healthy=True, on_put=None):
        self.unit = unit
        self.healthy = healthy
        self.cb = None
        self.speaker = FakeSpeaker(on_put)
        self.started_speaker = False
        self.started_mic = False
        self.stopped_mic = False
        self.stopped_speaker = False

    def set_on_unit(self, fn):
        self.cb = fn

    def start_speaker(self):
        self.started_speaker = True
        return self.speaker

    def start_mic(self):
        self.started_mic = True
        if self.cb:
            self.cb(self.unit, 0.0)

    def mic_healthy(self):
        return self.healthy

    def stop_mic(self):
        self.stopped_mic = True

    def stop_speaker(self):
        self.stopped_speaker = True


def _engine(cfg, ws, *, audio=None, factory=None, events=None, stop=None,
            frame_fn=lambda: JPEG, before=None, after=None):
    def connect(_key, _url):
        return FakeConnect(ws)
    a = audio if audio is not None else FakeAudio(on_put=(stop.set if stop else None))

    def on_event(kind, payload):
        if events is not None:
            events.append((kind, payload))

    return omni_realtime.RealtimeEngine(
        config=cfg, frame_fn=frame_fn, audio_factory=factory or (lambda: a),
        ws_connect=connect, prompt="test prompt", stop_event=stop,
        on_event=on_event, before_audio=before, after_audio=after,
    ), a


def _wait_until(pred, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------- 协议 / 工具
def test_pcm_helpers_roundtrip_validation_and_clip():
    pcm = struct.pack("<4h", 0, 32767, -32768, 16384)
    f32 = omni_realtime.pcm16_to_float16k(pcm)
    assert len(f32) == len(pcm) * 2
    vals = struct.unpack("<4f", f32)
    assert vals[0] == 0.0 and vals[1] == pytest.approx(32767 / 32768)
    assert vals[2] == pytest.approx(-1.0) and vals[3] == pytest.approx(0.5)
    with pytest.raises(ValueError):
        omni_realtime.pcm16_to_float16k(b"\x00")

    raw = struct.pack("<5f", 0.5, -0.5, 1.9, -1.9, float("nan"))
    out = omni_realtime.float24_to_cam2(raw)
    assert len(out) == 10
    got = struct.unpack("<5h", out)
    assert got[0] in (16383, 16384) and got[1] in (-16384, -16383)
    assert got[2] == 32767 and got[3] == -32767 and got[4] == 0
    with pytest.raises(ValueError):
        omni_realtime.float24_to_cam2(b"\x00\x00")


def test_realtime_url_derivation_and_override():
    default = omni_realtime.build_realtime_url()
    assert default.startswith("wss://api.modelbest.cn/v1/realtime?")
    assert "mode=video" in default and "MiniCPM-o-5.5" in default
    from_https = omni_realtime.build_realtime_url(
        api_base="https://api.modelbest.cn/v1", model="minicpm-o5-realtime")
    assert from_https.startswith("wss://api.modelbest.cn/v1/realtime?")
    assert "minicpm-o5-realtime" in from_https
    from_chat = omni_realtime.build_realtime_url(
        api_base="http://127.0.0.1:9000/v1/chat/completions")
    assert from_chat.startswith("ws://127.0.0.1:9000/v1/realtime?")
    assert omni_realtime.build_realtime_url(
        override="wss://example.test/rt?x=1") == "wss://example.test/rt?x=1"
    # 非法/裸 base 不拼坏，回落官方端点
    assert omni_realtime.build_realtime_url(api_base="not a url").startswith(
        "wss://api.modelbest.cn/v1/realtime?")


def test_build_system_prompt_contains_context_and_action_boundary():
    prompt = omni_realtime.build_system_prompt({
        "page": "recipe", "dish": "西红柿炒鸡蛋",
        "step": "先炒鸡蛋", "ingredients": ["西红柿", "鸡蛋", "小葱"],
    }, extra="不要提及其他设备。")
    assert "西红柿炒鸡蛋" in prompt and "先炒鸡蛋" in prompt
    assert "西红柿、鸡蛋" in prompt
    assert "不能直接控制灶台" in prompt and "安全风险" in prompt
    # 脏上下文不炸
    assert "你是灶灵的实时语音伙伴" in omni_realtime.build_system_prompt({"ingredients": "oops"})
    assert "你是灶灵的实时语音伙伴" in omni_realtime.build_system_prompt(None)


def test_realtime_session_state_machine_and_validation():
    async def scenario():
        ws = SeqWS([
            {"type": "session.queued", "position": 2},
            {"type": "session.queue_done"},
            {"type": "session.created", "session_id": "abc"},
            {"type": "response.output.delta", "kind": "text", "text": "先热锅"},
            {"type": "response.output.delta", "kind": "listen"},
            {"type": "response.output.delta", "kind": "audio",
             "audio": base64.b64encode(struct.pack("<f", 0.5)).decode()},
            {"type": "session.closed", "reason": "done"},
        ])
        sess = omni_realtime.RealtimeSession(ws, "厨房提示")
        assert await sess.receive() == {"type": "queued", "position": 2}
        assert (await sess.receive())["type"] == "initializing"
        init = ws.sent[0]
        assert init["type"] == "session.init"
        assert init["payload"]["system_prompt"] == "厨房提示"
        assert await sess.receive() == {"type": "ready", "session_id": "abc"}
        assert await sess.receive() == {"type": "text", "text": "先热锅"}
        assert await sess.receive() == {"type": "listen"}
        audio = await sess.receive()
        assert audio["type"] == "audio" and len(audio["pcm_f32_24k"]) == 4

        # send_input 校验 + 正确负载
        pcm = struct.pack("<4f", 0.1, 0.2, 0.3, 0.4)
        await sess.send_input(pcm, JPEG)
        msg = ws.sent[-1]
        assert msg["type"] == "input.append"
        assert base64.b64decode(msg["input"]["audio"]) == pcm
        assert base64.b64decode(msg["input"]["video_frames"][0]) == JPEG
        assert msg["input"]["max_slice_nums"] == 1
        for bad_pcm, bad_jpg in (
                (b"", JPEG), (b"\x00\x00", JPEG), (pcm, b"not-jpeg"),
                (pcm, b"\xff\xd8" + b"x" * (omni_realtime.MAX_JPEG)),):
            with pytest.raises(ValueError):
                await sess.send_input(bad_pcm, bad_jpg)

        # 收尾：closed 后 close 幂等；send_input 在非 ready 下拒绝
        assert (await sess.receive())["type"] == "closed"
        assert sess.state == "closed"
        with pytest.raises(RuntimeError):
            await sess.send_input(pcm, JPEG)
        await sess.close()          # 已 closed，不再发包
        assert len(ws.sent) == 2

    asyncio.run(scenario())


def test_realtime_session_rejects_output_before_ready_and_bad_audio():
    async def scenario():
        sess = omni_realtime.RealtimeSession(SeqWS([
            {"type": "response.output.delta", "kind": "text", "text": "x"}]))
        with pytest.raises(ValueError):
            await sess.receive()

        sess2 = omni_realtime.RealtimeSession(SeqWS([
            {"type": "session.queue_done"},
            {"type": "session.created", "session_id": "s"},
            {"type": "response.output.delta", "kind": "audio", "audio": "!!!"},
        ]))
        await sess2.receive()
        await sess2.receive()
        with pytest.raises(ValueError):
            await sess2.receive()

        sess3 = omni_realtime.RealtimeSession(SeqWS([
            {"type": "error", "error": {"code": "invalid_api_key", "message": "bad"}}]))
        assert await sess3.receive() == {
            "type": "error", "code": "invalid_api_key", "message": "bad"}
        assert sess3.state == "closed"

    asyncio.run(scenario())


# ---------------------------------------------------------------- 引擎
def test_engine_full_turn_sends_media_plays_audio_and_cleans_up(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    cfg = omni_realtime.OmniConfig(api_key="k", ready_timeout_s=1.0,
                                   poll_s=0.01, audio_settle_s=0.0)
    ws = ScriptedWS()
    stop = threading.Event()
    events: list[tuple[str, dict]] = []
    calls: list[str] = []
    audio = FakeAudio(on_put=stop.set)
    engine, _ = _engine(cfg, ws, audio=audio, events=events, stop=stop,
                        before=lambda: calls.append("before"),
                        after=lambda: calls.append("after"))
    asyncio.run(engine.run())
    kinds = [k for k, _ in events]
    assert "ready" in kinds and "text" in kinds and "listen" in kinds
    assert "error" not in kinds and kinds[-1] == "stopped"
    assert calls == ["before", "after"]
    assert audio.started_speaker and audio.started_mic
    assert audio.stopped_mic and audio.stopped_speaker
    # 一条 unit 已发送（1s PCM + JPEG）
    inputs = [m for m in ws.sent if m.get("type") == "input.append"]
    assert len(inputs) == 1
    sent = inputs[0]["input"]
    assert base64.b64decode(sent["audio"]) == omni_realtime.pcm16_to_float16k(audio.unit)
    assert base64.b64decode(sent["video_frames"][0]) == JPEG
    # 回复文本累计 + 音频转 S16 交给播放器
    texts = [p.get("text") for k, p in events if k == "text"]
    assert texts and texts[-1] == "可以翻面"
    assert len(audio.speaker.puts) == 1
    pcm, rate = audio.speaker.puts[0]
    assert rate == 24000 and len(pcm) == 8
    assert struct.unpack("<4h", pcm) == (16383, -16383, 0, 32767)
    assert any(m.get("type") == "session.close" for m in ws.sent)
    assert ws.closed


def test_engine_ready_timeout_reports_error_without_starting_audio():
    cfg = omni_realtime.OmniConfig(api_key="k", ready_timeout_s=0.05,
                                   poll_s=0.01, audio_settle_s=0.0)
    ws = HangingWS()
    events: list[tuple[str, dict]] = []
    made = []
    engine, _ = _engine(cfg, ws, factory=lambda: made.append(1), events=events)
    asyncio.run(engine.run())
    kinds = [k for k, _ in events]
    assert "error" in kinds and kinds[-1] == "stopped"
    err = dict(events)["error"]["error"]
    assert "TimeoutError" in err
    assert made == []


def test_engine_mic_unhealthy_reports_error_and_cleans_up():
    cfg = omni_realtime.OmniConfig(api_key="k", ready_timeout_s=1.0,
                                   poll_s=0.01, audio_settle_s=0.0)
    ws = ScriptedWS(reply=False)
    events: list[tuple[str, dict]] = []
    calls: list[str] = []
    audio = FakeAudio(healthy=False)
    stop = threading.Event()
    engine, _ = _engine(cfg, ws, audio=audio, events=events, stop=stop,
                        before=lambda: calls.append("before"),
                        after=lambda: calls.append("after"))
    asyncio.run(engine.run())
    err = dict(events).get("error", {}).get("error", "")
    assert "麦克风无数据" in err
    assert calls == ["before", "after"]
    assert audio.stopped_mic and audio.stopped_speaker
    assert [k for k, _ in events][-1] == "stopped"


def test_engine_invalid_frame_is_skipped_then_usable():
    """摄像头首帧缺失/坏 JPEG 不发送、不崩；后续好帧照常发。"""
    cfg = omni_realtime.OmniConfig(api_key="k", ready_timeout_s=1.0,
                                   poll_s=0.01, audio_settle_s=0.0)
    ws = ScriptedWS(text=("好",), send_audio=True)
    stop = threading.Event()
    frames = [None, b"bad", JPEG]

    def frame_fn():
        return frames.pop(0) if frames else JPEG

    events: list[tuple[str, dict]] = []
    audio = FakeAudio(on_put=stop.set)
    # 输入 unit 需要两次：第一次坏帧被跳过，第二次好帧发送并收到回复
    engine, _ = _engine(cfg, ws, audio=audio, events=events, stop=stop,
                        frame_fn=frame_fn)
    # 连续给 3 个 unit：None / 坏 JPEG 被跳过，第 3 个用真 JPEG 发送并收到回复
    def burst():
        audio.cb(audio.unit, 0.0)
        audio.cb(audio.unit, 1.0)
        audio.cb(audio.unit, 2.0)
    audio.start_mic = lambda: (setattr(audio, "started_mic", True), burst())
    asyncio.run(engine.run())
    inputs = [m for m in ws.sent if m.get("type") == "input.append"]
    assert len(inputs) >= 1
    assert [k for k, _ in events].count("status") >= 1
    assert "error" not in [k for k, _ in events]


# ---------------------------------------------------------------- OmniMode
def test_omni_mode_preflight_handoff_and_disabled():
    cfg = omni_realtime.OmniConfig(api_key="", handoff_app="map_omni_cam2")
    mode = omni_realtime.OmniMode(cfg, frame_fn=lambda: JPEG,
                                  audio_factory=lambda: FakeAudio(),
                                  handoff_available=True)
    assert mode.available()
    assert "MAP_API_KEY" in mode.inline_unavailable_reason()
    res = mode.start({})
    assert res == {"ok": False, "handoff": "map_omni_cam2", "reason": "未配置 MAP_API_KEY"}

    no_handoff = omni_realtime.OmniMode(cfg, frame_fn=lambda: JPEG,
                                        audio_factory=lambda: FakeAudio(),
                                        handoff_available=False)
    assert not no_handoff.available()
    res2 = no_handoff.start({})
    assert res2["ok"] is False and "未配置 MAP_API_KEY" in res2["error"]

    off = omni_realtime.OmniConfig(enabled=False, api_key="k")
    disabled = omni_realtime.OmniMode(off, frame_fn=lambda: JPEG,
                                      audio_factory=lambda: FakeAudio(),
                                      handoff_available=True)
    assert not disabled.available()
    assert disabled.inline_unavailable_reason() == "实时问答已关闭"
    res3 = disabled.start({})
    assert res3["ok"] is False and "已关闭" in res3["error"]
    assert not disabled.handoff_available()   # 用户显式关闭时不能被交接绕过


def test_omni_mode_inline_lifecycle_pauses_and_resumes_watch():
    cfg = omni_realtime.OmniConfig(api_key="k", ready_timeout_s=1.0,
                                   poll_s=0.01, audio_settle_s=0.0)
    events: list[tuple[int, str, dict]] = []
    calls: list[str] = []
    audio = FakeAudio()
    ws = ScriptedWS(send_audio=True)
    mode = omni_realtime.OmniMode(
        cfg, frame_fn=lambda: JPEG, audio_factory=lambda: audio,
        ws_connect=lambda _k, _u: FakeConnect(ws),
        before_audio=lambda: calls.append("pause_watch"),
        after_audio=lambda: calls.append("resume_watch"),
        handoff_available=False,
    )
    assert mode.available()
    res = mode.start({"page": "recipe", "dish": "西红柿炒鸡蛋",
                      "on_event": lambda sid, kind, payload: events.append((sid, kind, payload))})
    assert res["ok"] and res["mode"] == "inline" and res["session_id"] == 1
    assert _wait_until(lambda: any(k == "ready" for _, k, _ in events))
    # 等一轮回合并结束
    _wait_until(lambda: any(k == "text" for _, k, _ in events))
    mode.stop()
    assert _wait_until(lambda: not mode._thread or not mode._thread.is_alive())
    kinds = [k for _, k, _ in events]
    assert "ready" in kinds and "text" in kinds and "stopped" in kinds
    assert kinds.count("stopped") == 1      # 引擎与 OmniMode 不重复上报 stopped
    assert calls == ["pause_watch", "resume_watch"]
    assert audio.stopped_mic and audio.stopped_speaker


def test_omni_mode_failure_before_ready_offers_handoff():
    cfg = omni_realtime.OmniConfig(api_key="k", ready_timeout_s=0.2,
                                   poll_s=0.01, audio_settle_s=0.0)

    class BoomConnect:
        def __init__(self):
            pass

        async def __aenter__(self):
            raise RuntimeError("401 invalid_api_key")

        async def __aexit__(self, *a):
            return False

    events: list[tuple[int, str, dict]] = []
    calls: list[str] = []
    mode = omni_realtime.OmniMode(
        cfg, frame_fn=lambda: JPEG, audio_factory=lambda: FakeAudio(),
        ws_connect=lambda _k, _u: BoomConnect(),
        before_audio=lambda: calls.append("before"),
        after_audio=lambda: calls.append("after"),
        handoff_available=True,
    )
    res = mode.start({"on_event": lambda sid, kind, payload: events.append((sid, kind, payload))})
    assert res["ok"]
    assert _wait_until(lambda: any(k == "error" for _, k, _ in events))
    err = [p for _, k, p in events if k == "error"][0]
    assert "401" in err["error"]
    assert err.get("handoff") == "map_omni_cam2"   # 连接前失败 → UI 可交接 P0
    # 进模式即暂停本地监听；建连失败必须恢复，不能把本地语音永久挂起
    assert calls == ["before", "after"]
    mode.stop()
    assert _wait_until(lambda: not mode._thread or not mode._thread.is_alive())


# ---------------------------------------------------------------- UI / 相机集成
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
        return None


class _Disp:
    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        self.last = c


class _Touch:
    def __init__(self, events=None):
        self.events = list(events or [])

    def read(self):
        if self.events:
            return self.events.pop(0)
        return (0, 0, False)


class _DisplayMod:
    @staticmethod
    def Display():
        return _Disp()


class _TouchMod:
    def __init__(self, touch):
        self._t = touch

    def TouchScreen(self):
        return self._t


def _make_ui(touch_events=None):
    touch = _Touch(touch_events)
    ui = board_ui.KitchenUI(_maix=(_DisplayMod, _ImageMod, _TouchMod(touch), None))
    ui._ensure()
    ui._touch = touch
    return ui, touch


def test_ui_single_voice_entry_and_active_layout():
    ui, _ = _make_ui()
    ui.omni_available = True
    rects = ui.button_rects()
    # 单入口：顶栏只保留「语音」，不再有并列的「问AI」按钮
    assert "voice_btn" in rects and "omni_btn" not in rects
    assert rects["voice_btn"][2] >= 44 and rects["voice_btn"][3] >= 44
    assert ui.hit((rects["voice_btn"][0] + 2, rects["voice_btn"][1] + 2)) == "voice_btn"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "语音" in texts and "问AI" not in texts

    ui.omni_state = "active"
    ui.omni_reply = "先热锅再倒油。"
    ui.omni_status = "正在回答…"
    ui.omni_user_text = "为什么先炒鸡蛋？"
    rects2 = ui.button_rects()
    # 语音模式留在主界面：顶栏结构不变（语音高亮 ON），底部只新增结束实时问答
    assert {"tab_patrol", "tab_recipe", "voice_btn", "exit", "omni_stop"} <= set(rects2)
    assert rects2["omni_stop"][3] >= 74
    assert ui.hit((rects2["voice_btn"][0] + 2, rects2["voice_btn"][1] + 2)) == "voice_btn"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    # 用户语言标题，不暴露内部模型名；右侧上下分栏同时显示用户话语与 AI 回答
    assert "边做边问" in texts and "结束实时问答" in texts
    assert "AI 回答" in texts and "你" in texts
    assert any("为什么先炒鸡蛋" in t for t in texts)
    assert "语音" in texts and "ON" in texts
    assert not any("MiniCPM" in t for t in texts)
    assert any("直接说话" in t for t in texts)
    assert any("先热锅" in t for t in texts)


def test_run_ui_loop_omni_inline_lifecycle(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"             # 避免首轮巡检占用 busy 而挡住实时问答入口
    ui.omni_available = False      # 由 omni_start_fn 推出可用
    ui.render()
    ui._ensure()
    vb = ui.button_rects()["voice_btn"]
    touch.events = [(vb[0] + 2, vb[1] + 2, True), (vb[0] + 2, vb[1] + 2, False)]
    started = {}
    stopped = {}

    def start_fn(ctx):
        started.update(ctx)
        sid = 7
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "listen", {})
        ctx["on_event"](sid, "text", {"text": "先热锅再倒油。"})
        # 先补上本次松手，再点结束按钮（omni_stop 热区中心）
        touch.events = [(500, 20, False), (100, 420, True), (100, 420, False)]
        return {"ok": True, "mode": "inline", "session_id": sid}

    def stop_fn():
        stopped["state"] = ui.omni_state
        stopped["reply"] = ui.omni_reply
        stopped["done"] = True

    rep = board_ui.run_ui_loop(
        ui, lambda t: str(ROOT / "tests" / "fixtures" / "ingredients3.jpg"),
        lambda f: {"normal": True}, targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"), interval=999, rounds=0,
        sinks={"screen_alert": ui.alert_sink, "log_only": lambda m: None},
        listen_fn=lambda on_tick=None: "问AI",
        need_exit=lambda: bool(stopped.get("done")),
        omni_start_fn=start_fn, omni_stop_fn=stop_fn,
    )
    assert started["page"] == "recipe"
    assert stopped["state"] == "active" and stopped["reply"] == "先热锅再倒油。"
    events = [json.loads(x) for x in
              (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8").splitlines()]
    ev_names = [e["event"] for e in events]
    assert "omni_start" in ev_names and "omni_ready" in ev_names
    assert "omni_text" in ev_names and "omni_stop" in ev_names
    assert ui.omni_state == ""
    assert isinstance(rep, dict)


def test_run_ui_loop_omni_handoff_returns_app(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.render()
    vb = ui.button_rects()["voice_btn"]
    touch.events = [(vb[0] + 2, vb[1] + 2, True), (vb[0] + 2, vb[1] + 2, False)]

    def start_fn(ctx):
        return {"ok": False, "handoff": "map_omni_cam2", "reason": "未配置 MAP_API_KEY"}

    rep = board_ui.run_ui_loop(
        ui, lambda t: str(ROOT / "tests" / "fixtures" / "ingredients3.jpg"),
        lambda f: {"normal": True}, targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"), interval=999, rounds=0,
        sinks={"screen_alert": ui.alert_sink, "log_only": lambda m: None},
        listen_fn=lambda on_tick=None: "问AI",
        omni_start_fn=start_fn, omni_stop_fn=lambda: None,
    )
    assert rep.get("handoff_app") == "map_omni_cam2"
    events = [json.loads(x) for x in
              (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e["event"] == "omni_fallback_handoff"
               and e["app"] == "map_omni_cam2" for e in events)


def test_run_ui_loop_omni_inline_error_before_ready_hands_off(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.render()
    vb = ui.button_rects()["voice_btn"]
    touch.events = [(vb[0] + 2, vb[1] + 2, True), (vb[0] + 2, vb[1] + 2, False)]
    stopped = []

    def start_fn(ctx):
        ctx["on_event"](3, "error", {"error": "RuntimeError: 401 invalid_api_key",
                                     "handoff": "map_omni_cam2"})
        return {"ok": True, "mode": "inline", "session_id": 3}

    rep = board_ui.run_ui_loop(
        ui, lambda t: str(ROOT / "tests" / "fixtures" / "ingredients3.jpg"),
        lambda f: {"normal": True}, targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"), interval=999, rounds=0,
        sinks={"screen_alert": ui.alert_sink, "log_only": lambda m: None},
        listen_fn=lambda on_tick=None: "问AI",
        omni_start_fn=start_fn, omni_stop_fn=lambda: stopped.append(1),
    )
    assert rep.get("handoff_app") == "map_omni_cam2"
    assert stopped, "退出前应调用 stop 清理会话"
    events = [json.loads(x) for x in
              (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8").splitlines()]
    names = [e["event"] for e in events]
    assert "omni_error" in names and "omni_fallback_handoff" in names


def test_realtime_camera_latest_jpeg_returns_copy_or_none():
    cam = board.RealtimeCamera()
    assert cam.latest_jpeg() is None
    cam._jpeg = b"\xff\xd8abc\xff\xd9"
    got = cam.latest_jpeg()
    assert got == b"\xff\xd8abc\xff\xd9"
    got += b"x"
    assert cam.latest_jpeg() == b"\xff\xd8abc\xff\xd9"   # 返回副本


def test_omni_config_from_settings_qa_profile(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    # dev pytest 默认套全 mimic env；qa 用例必须清掉本机 omni 覆盖（含 protocol=local）
    for key in ("KITCHEN_OMNI_MODEL", "KITCHEN_OMNI_URL", "KITCHEN_OMNI_PROTOCOL"):
        monkeypatch.delenv(key, raising=False)
    cfg = omni_realtime.OmniConfig.from_settings("qa")
    assert cfg.enabled is True
    assert cfg.model == "MiniCPM-o-5.5"
    assert cfg.handoff_app == ""  # 4.5 已下线，qa 明确关闭交接到预装应用
    assert cfg.aec_mode == "subband" and 0 < cfg.mic_duck < 1
    url = omni_realtime.resolve_ws_url(cfg, profile_name="qa")
    assert url.startswith(("wss://", "ws://")) and "realtime" in url

def test_switch_app_bridges_personal_key_via_kitchen_agent_start_param(tmp_path, monkeypatch):
    import types
    calls = []

    class FakeMaixApp:
        @staticmethod
        def switch_app(*args, **kwargs):
            calls.append((args, kwargs))
            return None

    fake_maix = types.ModuleType("maix")
    fake_maix.app = FakeMaixApp
    monkeypatch.setitem(sys.modules, "maix", fake_maix)
    monkeypatch.setattr(omni_realtime.settings, "model_api_key", lambda: "sk-personal")
    monkeypatch.setenv("KITCHEN_OMNI_APPS_DIR", str(tmp_path))
    monkeypatch.delenv("KITCHEN_HANDOFF_BRIDGE_APP", raising=False)
    monkeypatch.setenv("MODELBEST_API_KEY", "")
    bridge = tmp_path / "kitchen_agent"
    bridge.mkdir()
    (bridge / "main.py").write_text("pass\n", encoding="utf-8")

    assert omni_realtime.switch_app("map_omni_cam2") is True
    assert calls == [(("kitchen_agent",),
                      {"start_param": "omni_handoff:map_omni_cam2"})]


def test_switch_app_falls_back_to_official_when_bridge_missing(tmp_path, monkeypatch):
    import types
    calls = []

    class FakeMaixApp:
        @staticmethod
        def switch_app(*args, **kwargs):
            calls.append((args, kwargs))
            return None

    fake_maix = types.ModuleType("maix")
    fake_maix.app = FakeMaixApp
    monkeypatch.setitem(sys.modules, "maix", fake_maix)
    monkeypatch.setattr(omni_realtime.settings, "model_api_key", lambda: "sk-personal")
    monkeypatch.setenv("KITCHEN_OMNI_APPS_DIR", str(tmp_path))
    monkeypatch.setenv("MODELBEST_API_KEY", "")

    assert omni_realtime.switch_app("map_omni_cam2") is True
    assert calls == [(("map_omni_cam2",), {})]
    # 直连时仍尽力设置环境变量（供同进程/调试场景）
    assert __import__("os").environ.get("MODELBEST_API_KEY") == "sk-personal"


def test_board_app_handoff_start_param_runs_official_main_with_modelbest_key(tmp_path, monkeypatch):
    import importlib.util
    import os
    import types

    apps = tmp_path / "apps"
    target = apps / "map_omni_cam2"
    target.mkdir(parents=True)
    out = tmp_path / "bridge_out.txt"
    (target / "main.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['BRIDGE_OUT']).write_text("
        "os.environ.get('MODELBEST_API_KEY', '') + '|' + "
        "os.environ.get('MAP_API_KEY', ''), encoding='utf-8')\n",
        encoding="utf-8",
    )
    env_file = tmp_path / "map.env"
    env_file.write_text("MAP_API_KEY=sk-personal\n", encoding="utf-8")

    class FakeMaixApp:
        @staticmethod
        def get_start_param():
            return "omni_handoff:map_omni_cam2"

    fake_maix = types.ModuleType("maix")
    fake_maix.app = FakeMaixApp
    monkeypatch.setitem(sys.modules, "maix", fake_maix)
    monkeypatch.setenv("KITCHEN_OMNI_APPS_DIR", str(apps))
    monkeypatch.setenv("BRIDGE_OUT", str(out))
    monkeypatch.delenv("MAP_API_KEY", raising=False)
    monkeypatch.setenv("MODELBEST_API_KEY", "")        # 空值等价未设，monkeypatch teardown 会删除
    monkeypatch.setenv("KITCHEN_ENV", "dev")           # main() 会改写 qa，teardown 恢复删除

    spec = importlib.util.spec_from_file_location(
        "board_app_main_under_test", ROOT / "board_app" / "main.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ENV_FILE", env_file)
    assert mod.main() == 0
    assert out.read_text(encoding="utf-8") == "sk-personal|sk-personal"
    assert os.environ.get("MODELBEST_API_KEY") == "sk-personal"


# ---------------------------------------------------------------- AEC 锁定窗 / 节流播放
def test_aec_patch_source_transform_is_minimal_and_version_guarded():
    from kitchen import omni_aec
    src = "class S:\n    def _env_xcorr(self, near_end):\n" \
          "        tip = min(self._far_n, near_end)\n        return tip\n"
    out = omni_aec.patch_subband_source(src)
    assert out is not None and "max(0, near_end - self._maxlag)" in out
    assert "min(self._far_n, near_end)" not in out
    assert omni_aec.patch_subband_source(out) == out       # 幂等
    assert omni_aec.patch_subband_source("class Changed:\n") is None
    resync_src = ("        n = int(gap_seconds * self.sample_rate)\n"
                  "        if n <= 0:\n"
                  "            return\n"
                  "        with self._lock():\n"
                  "            self._ring_write(self._near_ring, self._near_n,\n"
                  "                             np.zeros(n, np.float32))\n"
                  "            self._near_n += n\n")
    fixed = omni_aec.patch_subband_source(src + resync_src)
    assert "max(0, self._far_n - self._near_n)" in fixed


def test_aec_fixed_delay_is_reapplied_after_reset():
    """固定延迟不能只在 __init__ 设置：AudioIO.start_mic() 会 reset() 清零。"""
    from kitchen import omni_aec
    src = (
        "class S:\n"
        "    def __init__(self):\n"
        "        sr = 16000\n"
        "        self._jump = []                              # 锁定后大跳变投票缓存\n"
        "\n"
        "        # STFT 流式状态\n"
        "        self._in_buf = None\n"
        "    def _env_xcorr(self, near_end):\n"
        "        tip = min(self._far_n, near_end)\n"
        "        return tip\n"
        "    def _maybe_lock(self) -> None:\n"
        "        near_end = self._near_n\n"
        "        if not self._locked:\n"
        "            return\n"
    )
    out = omni_aec.patch_subband_source(src)
    assert out is not None
    assert "_fixed_delay_samples" in out
    # reset() 后 _maybe_lock 每帧重新钉住固定延迟
    i = out.index("def _maybe_lock")
    assert 'getattr(self, "_fixed_delay_samples", 0) > 0' in out[i:]
    assert "self._delay = self._fixed_delay_samples" in out[i:]


def test_aec_patch_apply_is_idempotent_and_can_be_disabled(tmp_path, monkeypatch):
    import importlib
    from kitchen import omni_aec
    root = tmp_path / "aecpatchtest"
    pkg = root / "pkg_aec_fake" / "o5_vendor"
    pkg.mkdir(parents=True)
    (root / "pkg_aec_fake" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    target = pkg / "subband_aec.py"
    target.write_text(
        "class SubbandSuppressor:\n"
        "    def _env_xcorr(self, near_end):\n"
        "        tip = min(self._far_n, near_end)\n"
        "        return tip\n")
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setenv("KITCHEN_OMNI_AEC_FIX", "1")
    assert omni_aec.apply_lock_window_fix(target, root) is True
    mod = importlib.import_module("pkg_aec_fake.o5_vendor.subband_aec")
    assert getattr(mod, "_kitchen_lock_window_fixed", False) is True
    # 二次调用走幂等快路径
    assert omni_aec.apply_lock_window_fix(target, root) is True
    # 开关关闭时不打补丁
    monkeypatch.setenv("KITCHEN_OMNI_AEC_FIX", "0")
    assert omni_aec.aec_fix_enabled() is False
    monkeypatch.delenv("KITCHEN_OMNI_AEC_FIX", raising=False)
    import sys
    for name in list(sys.modules):
        if name.startswith("pkg_aec_fake"):
            sys.modules.pop(name, None)


def test_paced_speaker_first_chunk_immediate_and_later_chunks_spaced():
    class Collect:
        def __init__(self):
            self.puts: list[tuple[float, bytes, int]] = []
        def put(self, pcm, rate):
            self.puts.append((time.monotonic(), bytes(pcm), int(rate)))
    sp = Collect()
    player = omni_realtime.PacedSpeaker(sp)
    chunk = b"\x01\x00" * 2400          # 50ms @ 24k
    t0 = time.monotonic()
    for _ in range(1):
        player.put(chunk, 24000)
    assert _wait_until(lambda: len(sp.puts) >= 1, 0.3)
    assert sp.puts[0][0] - t0 < 0.15
    player.put(chunk, 24000)
    player.put(chunk, 24000)
    assert _wait_until(lambda: len(sp.puts) >= 3, 0.5)
    gaps = [sp.puts[i + 1][0] - sp.puts[i][0] for i in range(len(sp.puts) - 1)]
    assert gaps[0] >= 0.03 and gaps[1] >= 0.03
    player.stop()
    assert not player._thread.is_alive()


def test_paced_speaker_stop_drops_queued_audio_quickly():
    class Collect:
        def __init__(self):
            self.puts = 0
        def put(self, pcm, rate):
            self.puts += 1
    sp = Collect()
    player = omni_realtime.PacedSpeaker(sp)
    long_chunk = b"\x00\x00" * 12000    # 0.5s @ 24k
    for _ in range(6):
        player.put(long_chunk, 24000)
    assert _wait_until(lambda: sp.puts >= 1, 0.3)
    t0 = time.monotonic()
    player.stop()
    assert time.monotonic() - t0 < 0.3
    assert sp.puts <= 2                 # 未播分片立刻丢弃


def test_board_audio_factory_decoupled_from_disabled_handoff(tmp_path, monkeypatch):
    """关闭 handoff_app 后，Omni 仍应加载预装 map_omni_cam2 的 AudioIO。"""
    root = tmp_path / "map_omni_cam2"
    pkg = root / "device" / "o5_vendor"
    pkg.mkdir(parents=True)
    (root / "device" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "audio_io.py").write_text(
        "class AudioIO:\n"
        "    def __init__(self, **kw):\n"
        "        self.kw = kw\n", encoding="utf-8")
    for key in list(sys.modules):
        if key == "device" or key.startswith("device."):
            monkeypatch.delitem(sys.modules, key, raising=False)
    monkeypatch.delenv("KITCHEN_OMNI_APP_DIR", raising=False)
    cfg = omni_realtime.OmniConfig(apps_dir=str(tmp_path), handoff_app="")
    factory = omni_realtime.try_load_board_audio_factory(cfg)
    assert factory is not None
    audio = factory()
    assert audio.kw["aec_mode"] == "subband"
