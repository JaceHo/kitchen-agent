#!/usr/bin/env python3
"""松果CAM 板端适配层测试（dev 宿主用 fake maix 验证时序与故障降级）。

对应 2026-12-20 真机实测坑：
- 相机刚开前几帧过曝 → 必须预热 warmup_frames 帧；
- JPEG 必须在 cam.close() 之后才写盘/交给模型（AX_POOL）；
- TTS 走 MAP SSE，播放必须指定 plughw:0,1；
- busy 锁只删自己的进程号；
- 任一 sink 失败返回 False → actions 不记为已执行。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from kitchen import actions, board  # noqa: E402
from kitchen.events import Event  # noqa: E402


# ------------------------------------------------------------ fakes
class _FakeJpeg:
    def __init__(self, b: bytes):
        self._b = b

    def to_bytes(self):
        return self._b


class _FakeImg:
    def __init__(self, tracker):
        self.t = tracker

    def to_jpeg(self, q):
        self.t["jpeg_q"] = q
        return _FakeJpeg(b"\xff\xd8JPEGDATA")


class _FakeCam:
    def __init__(self, tracker):
        self.t = tracker

    def read(self, block=True):
        self.t["reads"] += 1
        return _FakeImg(self.t)

    def close(self):
        self.t["closed"] = True


class _FakeFormat:
    FMT_RGB888 = "RGB888"


class _FakeCameraModule:
    def __init__(self, tracker, fail_read=False):
        self._t = tracker
        self._fail = fail_read

    def Camera(self, w, h, fmt):
        self._t.update(w=w, h=h, fmt=fmt)
        if self._fail:
            raise RuntimeError("no camera")
        return _FakeCam(self._t)


class _FakeImageModule:
    Format = _FakeFormat


def _fake_maix(tracker, fail_read=False):
    return _FakeCameraModule(tracker, fail_read), _FakeImageModule()


# ------------------------------------------------------------ camera
def test_board_camera_warms_up_then_captures_and_closes(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(board.time, "sleep", lambda s: sleeps.append(s))
    t = {"reads": 0, "closed": False}
    cam = board.BoardCamera(width=640, height=480, jpeg_quality=77,
                            warmup_frames=5, warmup_interval=0.3,
                            _maix=_fake_maix(t))
    out = cam.capture(tmp_path / "a.jpg")
    assert Path(out).read_bytes() == b"\xff\xd8JPEGDATA"
    assert t["reads"] == 6                     # 5 预热 + 1 正式
    assert sleeps == [0.3] * 5
    assert t["closed"] is True                 # 先 close 再交模型
    assert t["jpeg_q"] == 77
    assert (t["w"], t["h"], t["fmt"]) == (640, 480, "RGB888")


def test_board_camera_closes_even_if_read_fails(tmp_path):
    t = {"reads": 0, "closed": False}
    cam = board.BoardCamera(warmup_frames=1, warmup_interval=0, _maix=_fake_maix(t))
    # 让第 2 次 read 抛错
    orig = _FakeCam.read

    def boom(self, block=True):
        t["reads"] += 1
        if t["reads"] >= 2:
            raise RuntimeError("sensor fail")
        return _FakeImg(t)

    _FakeCam.read = boom
    try:
        with pytest.raises(RuntimeError):
            cam.capture(tmp_path / "b.jpg")
        assert t["closed"] is True
        assert not (tmp_path / "b.jpg").exists()
    finally:
        _FakeCam.read = orig


def test_make_capture_fn_names_by_target(tmp_path):
    class C:
        def __init__(self):
            self.paths = []

        def capture(self, p):
            self.paths.append(str(p))
            Path(p).write_bytes(b"x")
            return str(p)

    c = C()
    fn = board.make_capture_fn(tmp_path, camera=c)
    p = fn({"id": "stove", "label": "灶台"})
    assert Path(p).name.startswith("stove_") and p.endswith(".jpg")
    assert Path(p).exists()
    fn("not-a-dict")
    assert Path(c.paths[1]).name.startswith("frame_")


# ------------------------------------------------------------ busy lock
def test_busy_lock_writes_pid_and_only_removes_own(tmp_path):
    lock = tmp_path / "run" / "busy"
    with board.busy_lock(lock):
        assert lock.read_text().strip().isdigit()
    assert not lock.exists()

    lock.write_text("999999")
    with board.busy_lock(lock):
        assert lock.read_text().strip() != "999999"
    assert not lock.exists()

    # 别人的锁：退出时不留自己的进程号，也不误删
    lock.write_text("12345")
    import os
    old = os.getpid
    try:
        os.getpid = lambda: 54321
        # 模拟写入后被别的进程改写
        orig_write = Path.write_text
        Path.write_text = lambda self, s, **kw: orig_write(self, "12345", **kw)
        with board.busy_lock(lock):
            pass
    finally:
        os.getpid = old
        Path.write_text = orig_write
    assert lock.read_text() == "12345"


def test_busy_lock_none_is_noop():
    with board.busy_lock(None):
        pass


# ------------------------------------------------------------ SSE / TTS
def _sse(*chunks: bytes) -> bytes:
    out = []
    for c in chunks:
        ev = {"type": "speech.audio.delta", "audio": base64.b64encode(c).decode(),
              "response_format": "wav"}
        out.append(f"event: speech.audio.delta\ndata: {json.dumps(ev)}\n")
    out.append("data: [DONE]\n")
    return "\n".join(out).encode()


def test_parse_sse_audio_joins_chunks_and_skips_junk():
    raw = b"event: speech.audio.delta\n" + _sse(b"RIFF", b"WAVE", b"junk\x00data") + b"\ndata: not-json\n"
    assert board._parse_sse_audio(raw) == b"RIFFWAVEjunk\x00data"


def test_synthesize_speech_uses_map_and_writes_wav(tmp_path):
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return _sse(b"RIFF" + b"\x00" * 40 + b"WAVE")

    def opener(req, timeout=0):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data)
        seen["timeout"] = timeout
        return Resp()

    out = tmp_path / "t.wav"
    p = board.synthesize_speech("灶台冒烟", out, opener=opener,
                                api_base="https://api.modelbest.cn/v1",
                                api_key="k-test")
    assert p == str(out) and out.read_bytes().startswith(b"RIFF")
    assert seen["url"].endswith("/v1/audio/speech")
    assert seen["auth"] == "Bearer k-test"
    assert seen["body"]["model"] == "VoxCPM2"
    assert seen["body"]["input"] == "灶台冒烟"


def test_synthesize_speech_attaches_reference_audio_data_uri(tmp_path):
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return _sse(b"RIFF" + b"\x00" * 40 + b"WAVE")

    def opener(req, timeout=0):
        seen["body"] = json.loads(req.data)
        return Resp()

    ref = tmp_path / "ref.wav"
    ref.write_bytes(b"RIFF" + b"\x00" * 20 + b"WAVE")
    out = tmp_path / "t.wav"
    board.synthesize_speech("巡检提醒", out, opener=opener,
                            api_base="https://api.modelbest.cn/v1",
                            api_key="k-test", reference_audio=ref)
    uri = seen["body"].get("ref_audio", "")
    assert uri.startswith("data:audio/wav;base64,")
    import base64
    assert base64.b64decode(uri.split(",", 1)[1]).startswith(b"RIFF")


def test_synthesize_speech_requires_config():
    with pytest.raises(RuntimeError):
        board.synthesize_speech("x", "/tmp/never.wav", opener=lambda *a, **k: None,
                                api_base="", api_key="")


def test_voice_sink_success_and_failure_paths(tmp_path):
    made = []

    def synth(msg, out):
        Path(out).write_bytes(b"RIFF" + b"0" * 60)
        made.append(msg)
        return str(out)

    played = []
    v = board.VoiceSink(synth=synth, player=lambda p: (played.append(p), True)[1],
                        tmp_dir=tmp_path)
    assert v("hello") is True
    assert made == ["hello"] and len(played) == 1
    assert not Path(played[0]).exists()           # 播完清理临时 WAV

    def bad_synth(msg, out):
        raise RuntimeError("tts down")

    v2 = board.VoiceSink(synth=bad_synth, player=lambda p: True, tmp_dir=tmp_path)
    assert v2("x") is False                        # 失败不抛、不记已执行

    v3 = board.VoiceSink(synth=synth, player=lambda p: False, tmp_dir=tmp_path)
    assert v3("x") is False


# ------------------------------------------------------------ 屏幕 / sinks
def test_board_screen_draws_and_falls_back(capsys):
    calls = {}

    class Img:
        def __init__(self, w, h, bg=None):
            calls["size"] = (w, h)

        def draw_rect(self, *a, **k): calls["rect"] = True

        def draw_string(self, x, y, text, color, scale=1):
            calls.setdefault("texts", []).append(text)

    class Disp:
        def width(self): return 320
        def height(self): return 240
        def show(self, c): calls["shown"] = True

    class Image:
        Image = Img

        class Color:
            @staticmethod
            def from_rgb(*a): return a

    class Display:
        Display = Disp

    scr = board.BoardScreen(_maix=(Display, Image))
    assert scr.show("灶台 明火离人 请立即查看") is True
    assert calls["shown"] is True and calls["rect"] is True
    assert any("灶台" in t for t in calls["texts"])

    class Boom:
        @staticmethod
        def Display(): raise RuntimeError("no display")

    scr2 = board.BoardScreen(_maix=(Boom, None), _fallback=True)
    assert scr2.show("x") is False            # 未真正显示 → 不能记为已执行
    assert "屏幕显示失败" in capsys.readouterr().err


def test_make_sinks_and_actions_skip_false_push():
    class S:
        def __init__(self): self.msgs = []
        def show(self, msg): self.msgs.append(msg); return True

    class V:
        def __init__(self): self.msgs = []
        def __call__(self, msg): self.msgs.append(msg); return True

    s, v = S(), V()
    sinks = board.make_sinks(screen=s, voice=v, push=False)
    assert set(sinks) >= {"screen_alert", "voice_callout", "manual_confirm", "log_only"}
    # push 存在但未配置 WX_SENDKEY → 返回 False
    sinks["push"] = lambda msg: False
    ev = Event(ts=1, source="patrol", position="kitchen", scene="灶台",
               hazard="明火离人", confidence="高", score=0.9)
    done = actions.run(ev, sinks)
    assert done == ["screen_alert", "voice_callout"]    # push False 不记已执行
    assert len(s.msgs) == 1 and len(v.msgs) == 1


# ------------------------------------------------------------ board_run helpers
def test_board_run_env_targets_and_state(tmp_path):
    import board_run

    envf = tmp_path / ".env"
    envf.write_text("# c\nMAP_API_BASE=https://x/v1\nBAD LINE\nFOO='bar'\n", encoding="utf-8")
    old = {k: board_run.os.environ.pop(k, None) for k in ("MAP_API_BASE", "FOO")}
    try:
        board_run.load_env_file(envf)
        assert board_run.os.environ["MAP_API_BASE"] == "https://x/v1"
        assert board_run.os.environ["FOO"] == "bar"
    finally:
        for k, val in old.items():
            if val is None:
                board_run.os.environ.pop(k, None)
            else:
                board_run.os.environ[k] = val

    tg = board_run.parse_targets("stove,person")
    assert [t["id"] for t in tg] == ["stove", "person"]
    assert [t["id"] for t in board_run.parse_targets("")] == ["stove", "sink", "person"]
    with pytest.raises(SystemExit):
        board_run.parse_targets("nope")

    st = board_run.KitchenState(mode="home", stove_hot=0.4, person_present=False)
    sf = tmp_path / "state.json"
    board_run.save_state(str(sf), st)
    loaded = board_run.load_state(str(sf), "away")
    assert loaded.stove_hot == 0.4 and loaded.person_present is False
    assert loaded.mode == "away"                    # 显式 mode 覆盖存档
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert board_run.load_state(str(bad), "home").mode == "home"

def test_qa_profile_wires_maix_adapter_and_deploy_install():
    import yaml
    cfg = yaml.safe_load((ROOT / "env" / "qa.yaml").read_text(encoding="utf-8"))
    assert cfg["camera"]["kind"] == "maix"
    assert cfg["camera"]["close_before_call"] is True
    assert cfg["camera"]["warmup_frames"] >= 3
    assert cfg["device"]["ssh"].endswith("root@10.8.161.1}")
    assert cfg["sinks"]["audio_device"] == "plughw:0,1"
    sh = (ROOT / "scripts" / "deploy_zaoling.sh").read_text(encoding="utf-8")
    assert "board_app" in sh and "gen_app_info.py" in sh
    qa = (ROOT / "scripts" / "deploy_qa.sh").read_text(encoding="utf-8")
    assert "deploy_zaoling.sh" in qa
    assert (ROOT / "board_app" / "main.py").exists()
    assert (ROOT / "board_app" / "app.yaml").exists()


def test_deploy_app_id_and_icon_match_launcher_contract():
    import struct
    import yaml
    app_dir = ROOT / "board_app"
    cfg = (app_dir / "app.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(cfg)               # 设备端 gen_app_info.py 依赖合法 YAML
    assert parsed["id"] == "kitchen_agent" and parsed["icon"] == "icon.json"
    assert "id: kitchen_agent" in cfg and "icon: icon.json" in cfg
    assert "icon.json" in parsed["files"] and "icon.png" in parsed["files"]
    # 身份是「灶灵 ZaoLing」双技能厨房智能体，不是单一「厨房安全」巡检器
    assert parsed["name"] == "ZaoLing"
    assert parsed["name[zh]"] == "灶灵"
    assert "安全" in cfg and "料理" in cfg
    icon = (app_dir / "icon.png").read_bytes()
    assert icon[:8] == b"\x89PNG\r\n\x1a\n"
    w, h, depth, ctype = struct.unpack(">IIBB", icon[16:26])
    assert (w, h, depth, ctype) == (160, 160, 8, 6)   # RGBA，透明底（不再是深色方块）
    lottie = json.loads((app_dir / "icon.json").read_text(encoding="utf-8"))
    assert lottie["fr"] >= 24 and lottie["w"] == lottie["h"] > 0
    assert lottie["op"] > lottie["ip"] and lottie["layers"]
    assert lottie.get("assets", []) == []             # rlottie 纯 shape，不依赖位图 image layer
    assert all(layer.get("ty") == 4 for layer in lottie["layers"])
    sh = (ROOT / "scripts" / "deploy_zaoling.sh").read_text(encoding="utf-8")
    assert 'APP_ID="kitchen_agent"' in sh       # 目录名必须等于 app id，launcher 才能找到图标/入口


def test_board_app_main_uses_ui_mode_and_docs_cover_it():
    main = (ROOT / "board_app" / "main.py").read_text(encoding="utf-8")
    assert '"--ui"' in main
    run = (ROOT / "scripts" / "board_run.py").read_text(encoding="utf-8")
    assert "--ui" in run and "--snapshot" in run
    dep = (ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
    assert "640×480" in dep and "立即巡检" in dep and "我在这里" in dep
