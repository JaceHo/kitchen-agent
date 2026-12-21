"""dev 本机语音链路单测：模型状态检查、常驻 worker 协议、sink/输入适配与配置选择。

不加载真实 VoxCPM2（首载 20s+）；真实模型冒烟由
`python3 -m kitchen.local_voice selftest` 负责。
"""
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board, local_voice as lv, settings  # noqa: E402


def _touch(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_dev_yaml_declares_local_voice_and_keeps_console_compat():
    assert settings.get("voice.asr", profile_name="dev") == "local_sensevoice"
    assert settings.get("voice.tts", profile_name="dev") == "local_voxcpm2"
    assert settings.get("voice.timesteps", profile_name="dev") == 4
    assert settings.get("voice.device", profile_name="dev") == "auto"
    # 既有契约：sinks.voice 仍为 console（高层兜底语义，不破坏旧测试/文档）
    assert settings.get("sinks.voice", profile_name="dev") == "console"


def test_voice_config_env_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.setenv("KITCHEN_VOICE_PYTHON", str(tmp_path / "py"))
    monkeypatch.setenv("KITCHEN_SENSEVOICE_DIR", str(tmp_path / "sv"))
    monkeypatch.setenv("KITCHEN_VOXCPM2_DIR", str(tmp_path / "vx"))
    monkeypatch.setenv("KITCHEN_VOXCPM_TIMESTEPS", "7")
    monkeypatch.setenv("KITCHEN_VOXCPM_DEVICE", "cpu")
    cfg = lv.voice_config()
    assert cfg.python == tmp_path / "py"
    assert cfg.sensevoice_dir == tmp_path / "sv"
    assert cfg.voxcpm2_dir == tmp_path / "vx"
    assert cfg.timesteps == 7 and cfg.device == "cpu"


def test_status_detects_missing_and_ready(tmp_path):
    cfg = lv.VoiceConfig(python=tmp_path / "venv/bin/python",
                         sensevoice_dir=tmp_path / "sv",
                         voxcpm2_dir=tmp_path / "vx")
    ok, detail = lv.sensevoice_status(cfg)
    assert not ok and "缺" in detail
    ok2, _ = lv.voxcpm2_status(cfg)
    assert not ok2

    _touch(cfg.python, b"#!/bin/sh\n")
    os.chmod(cfg.python, 0o755)
    _touch(cfg.sensevoice_dir / "model.int8.onnx")
    _touch(cfg.sensevoice_dir / "tokens.txt")
    _touch(cfg.voxcpm2_dir / "model.safetensors")
    _touch(cfg.voxcpm2_dir / "audiovae.pth")
    _touch(cfg.voxcpm2_dir / "tokenizer.json")
    ok, detail = lv.sensevoice_status(cfg)
    assert ok and "model.int8.onnx" in detail
    ok, detail = lv.voxcpm2_status(cfg)
    assert ok and "timesteps=4" in detail


def test_persistent_worker_protocol_and_error(tmp_path):
    script = tmp_path / "fake_worker.py"
    script.write_text(
        "import sys, json, time\n"
        "out = sys.stdout\n"
        "out.write('non-json boot log\\n'); out.flush()\n"
        "out.write(json.dumps({'event':'ready','ok':True})+'\\n'); out.flush()\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line); cmd = req.get('cmd')\n"
        "    if cmd == 'quit': break\n"
        "    if cmd == 'ping': resp = {'id': req.get('id'), 'ok': True, 'pong': True}\n"
        "    elif cmd == 'echo': resp = {'id': req.get('id'), 'ok': True, 'text': req.get('text')}\n"
        "    else: resp = {'id': req.get('id'), 'ok': False, 'error': 'boom'}\n"
        "    out.write(json.dumps(resp)+'\\n'); out.flush()\n",
        encoding="utf-8")
    w = lv.PersistentWorker([sys.executable, "-u", str(script)],
                            name="fake", log_dir=tmp_path / "logs")
    try:
        assert w.start(timeout=10).alive
        assert w.request({"cmd": "ping"}, timeout=5)["pong"] is True
        assert w.request({"cmd": "echo", "text": "你好"}, timeout=5)["text"] == "你好"
        with pytest.raises(lv.WorkerError, match="boom"):
            w.request({"cmd": "fail"}, timeout=5)
    finally:
        w.close()
    assert not w.alive


def test_persistent_worker_bad_executable_is_worker_error(tmp_path):
    w = lv.PersistentWorker([str(tmp_path / "missing-python")],
                            name="bad", log_dir=tmp_path / "logs")
    with pytest.raises(lv.WorkerError):
        w.start(timeout=2)


def test_make_local_voice_sink_injected(tmp_path):
    played = []

    def synth(msg, out):
        Path(out).write_bytes(b"RIFF" + b"\0" * 64)
        return str(out)

    sink = lv.make_local_voice_sink(tmp_dir=str(tmp_path),
                                    synth=synth,
                                    player=lambda p: (played.append(p), True)[1])
    assert sink("灶台冒烟") is True
    assert len(played) == 1 and not Path(played[0]).exists()  # VoiceSink 清理临时文件


def test_board_make_voice_sink_selects_dev_local_and_qa_map(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.setenv("KITCHEN_VOICE_TTS", "local_voxcpm2")
    sink = board.make_voice_sink(tmp_dir=str(tmp_path))
    assert sink._synth is lv.synthesize_speech_local
    assert sink._player is lv.play_wav_mac

    monkeypatch.setenv("KITCHEN_VOICE_TTS", "console")
    sink2 = board.make_voice_sink(tmp_dir=str(tmp_path))
    assert sink2._synth is board.synthesize_speech

    monkeypatch.setenv("KITCHEN_ENV", "qa")
    monkeypatch.delenv("KITCHEN_VOICE_TTS", raising=False)
    sink3 = board.make_voice_sink(tmp_dir=str(tmp_path))
    assert sink3._synth is board.synthesize_speech


def test_local_voice_input_wav_injection_and_ticks(tmp_path, monkeypatch):
    cfg = lv.voice_config()
    monkeypatch.setattr(lv, "sensevoice_status", lambda c=None: (True, "ok"))
    class _FakeWorker:
        def start(self, timeout=60.0):
            return self
    monkeypatch.setattr(lv, "_get_worker", lambda kind, c=None: _FakeWorker())
    monkeypatch.setattr(lv, "asr_transcribe_wav",
                        lambda path, cfg=None, timeout=60.0: "还有西红柿和鸡蛋")
    v = lv.LocalVoiceInput(preload=False)
    ticks = []
    assert v.listen(ticks.append, wav_path=tmp_path / "a.wav") == "还有西红柿和鸡蛋"
    assert v.ready and not v.error
    assert any("识别音频" in t for t in ticks)


def test_local_voice_input_short_pcm_and_long_pcm(monkeypatch):
    monkeypatch.setattr(lv, "sensevoice_status", lambda c=None: (True, "ok"))
    class _FakeWorker:
        def start(self, timeout=60.0):
            return self
    monkeypatch.setattr(lv, "_get_worker", lambda kind, c=None: _FakeWorker())
    monkeypatch.setattr(lv, "asr_transcribe_pcm",
                        lambda pcm, cfg=None, sample_rate=16000, timeout=60.0:
                        f"len={len(pcm)}")
    v = lv.LocalVoiceInput(preload=True)
    assert v.transcribe(b"123") == ""
    assert v.transcribe(b"x" * 6400) == "len=6400"


def test_local_voice_input_watch_calls_on_text(monkeypatch):
    monkeypatch.setattr(lv, "sensevoice_status", lambda c=None: (True, "ok"))
    class _FakeWorker:
        def start(self, timeout=60.0):
            return self
    monkeypatch.setattr(lv, "_get_worker", lambda kind, c=None: _FakeWorker())
    monkeypatch.setattr(lv, "asr_record_pcm", lambda seconds, cfg=None, timeout=None: b"\0" * 32000)
    monkeypatch.setattr(lv, "asr_transcribe_pcm",
                        lambda pcm, cfg=None, sample_rate=16000, timeout=60.0: "我出门了")
    v = lv.LocalVoiceInput(preload=True)
    got = []
    assert v.start_watch(got.append, seconds=1.5) is True
    deadline = time.time() + 2.0
    while time.time() < deadline and not got:
        time.sleep(0.05)
    v.stop_watch(timeout=2.0)
    assert got == ["我出门了"]
    assert not v.watch_active()
    v.pause_watch()
    v.resume_watch()
    v.close()


def test_cli_status_runs_and_reports_json():
    r = __import__("subprocess").run(
        [sys.executable, "-m", "kitchen.local_voice", "status"],
        cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["sensevoice"]["ready"] is True
    assert data["voxcpm2"]["ready"] is True

def test_record_pcm_forwards_input_device_env_and_arg(monkeypatch):
    import base64
    monkeypatch.setattr(lv, "sensevoice_status", lambda c=None: (True, "ok"))
    monkeypatch.setattr(lv, "_service_base_or_autostart", lambda c=None: "")
    monkeypatch.setenv("KITCHEN_VOICE_INPUT_DEVICE", "UGREEN USB MIC-CM564")
    reqs = []

    class _W:
        def request(self, req, timeout=60.0):
            reqs.append(dict(req))
            return {"pcm16_b64": base64.b64encode(b"\0" * 3200).decode()}

    monkeypatch.setattr(lv, "_get_worker", lambda kind, c=None: _W())
    assert len(lv.asr_record_pcm(1.0)) == 3200
    assert reqs[-1]["cmd"] == "record" and reqs[-1]["device"] == "UGREEN USB MIC-CM564"
    # 显式参数优先于环境变量（按索引指定）
    lv.asr_record_pcm(1.0, device=2)
    assert reqs[-1]["device"] == 2


def test_play_wav_mac_explicit_output_device_uses_dev_audio_loop(tmp_path, monkeypatch):
    # 本用例专测物理声道路由：显式退出虚拟扬声器捕获（dev pytest 默认全 mimic 会设该 env）
    monkeypatch.delenv("KITCHEN_VOICE_OUTPUT_CAPTURE_DIR", raising=False)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 64)
    calls = []

    class _P:
        returncode = 0
        stderr = b""

    def fake_run(cmd, **kw):
        calls.append((list(cmd), kw))
        return _P()

    monkeypatch.setattr(lv.subprocess, "run", fake_run)
    monkeypatch.setenv("KITCHEN_VOICE_OUTPUT_DEVICE", "Mac Mini Speakers")
    assert lv.play_wav_mac(wav, timeout=7) is True
    cmd, kw = calls[-1]
    assert cmd[1].endswith("scripts/dev_audio_loop.py"), cmd
    assert cmd[2:] == ["play", "--wav", str(wav), "--out-device", "Mac Mini Speakers"]
    assert kw.get("timeout") == 7

    # 未指定设备时保持旧 afplay 行为
    monkeypatch.delenv("KITCHEN_VOICE_OUTPUT_DEVICE", raising=False)
    calls.clear()
    # 重新调用真实函数（它读取 env 后走 afplay）
    assert lv.play_wav_mac(wav, timeout=7) is True
    assert calls[-1][0] == ["afplay", str(wav)]
