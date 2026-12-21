"""dev 本机语音生命周期脚本/常驻服务测试（不加载真实模型）。

覆盖：
- scripts/voice_dev.sh env --json/--shell 与 qa/prod 拒绝；
- 常驻服务 HTTP /health 与 ASR/TTS 端点（fake worker）；
- local_voice 服务优先路由 + 服务不可用回落本地 worker；
- voice_service 直接以 qa profile 启动时拒绝。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import local_voice as lv  # noqa: E402
from kitchen import voice_service as vs  # noqa: E402


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _json(url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=data, headers=headers,
        method="GET" if payload is None else "POST")
    with _opener().open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_voice_dev_script_env_and_qa_reject(tmp_path):
    env = os.environ.copy()
    env["KITCHEN_ENV"] = "dev"
    env["KITCHEN_AI_DIR"] = str(tmp_path)
    r = subprocess.run(
        [str(ROOT / "scripts" / "voice_dev.sh"), "env", "--json"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["env"]["KITCHEN_ENV"] == "dev"
    assert data["env"]["KITCHEN_VOICE_SERVICE_URL"].startswith("http://127.0.0.1:")
    assert data["state_file"] == str(tmp_path / "run" / "voice-service.json")

    r2 = subprocess.run(
        [str(ROOT / "scripts" / "voice_dev.sh"), "env", "--shell"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30)
    assert r2.returncode == 0
    assert "export KITCHEN_ENV=dev" in r2.stdout
    assert "export KITCHEN_VOICE_SERVICE_URL=http://127.0.0.1:" in r2.stdout

    env_qa = dict(env, KITCHEN_ENV="qa")
    r3 = subprocess.run(
        [str(ROOT / "scripts" / "voice_dev.sh"), "env"],
        cwd=str(ROOT), env=env_qa, capture_output=True, text=True, timeout=30)
    assert r3.returncode == 2
    assert "仅支持 dev" in r3.stderr


def test_voice_service_refuses_non_dev_profile(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    monkeypatch.setattr(vs.settings, "profile", lambda: "qa")
    assert vs.serve("127.0.0.1", 0, preload=False) == 2


def test_voice_service_health_and_endpoints_with_fake_workers(tmp_path, monkeypatch):
    class _FakeProc:
        pid = 4321

    class _FakeWorker:
        def __init__(self, kind):
            self.kind = kind
            self.alive = False
            self._proc = _FakeProc()

        def start(self, timeout=60.0):
            self.alive = True
            return self

        def _log_path(self):
            return tmp_path / f"{self.kind}.log"

    calls = {}

    def fake_wav(wav, cfg=None, timeout=60.0):
        calls["wav"] = wav
        return "开饭时间到了"

    def fake_pcm(pcm, cfg=None, sample_rate=16000, timeout=60.0):
        calls["pcm"] = (pcm, sample_rate)
        return "西红柿炒鸡蛋"

    def fake_record(seconds, cfg=None, timeout=None):
        calls["record"] = seconds
        return b"\x00" * 3200

    def fake_speak(text, out_wav, *, timesteps=None, timeout=None, cfg=None):
        calls["speak"] = (text, timesteps)
        p = Path(out_wav)
        p.write_bytes(b"RIFF" + b"\0" * 64)
        return str(p)

    monkeypatch.setattr(lv, "_get_worker",
                        lambda kind, cfg=None: _FakeWorker(kind))
    monkeypatch.setattr(lv, "asr_transcribe_wav", fake_wav)
    monkeypatch.setattr(lv, "asr_transcribe_pcm", fake_pcm)
    monkeypatch.setattr(lv, "asr_record_pcm", fake_record)
    monkeypatch.setattr(lv, "synthesize_speech_local", fake_speak)

    cfg = lv.VoiceConfig(python=tmp_path / "py",
                         sensevoice_dir=tmp_path / "sv",
                         voxcpm2_dir=tmp_path / "vx")
    httpd = vs.create_server("127.0.0.1", 0, cfg=cfg)
    vs._preload_workers(httpd.state)
    health = httpd.state.health()
    assert health["ok"] is True
    assert health["asr"]["ready"] and health["tts"]["ready"]
    assert health["asr"]["pid"] == 4321

    t = threading.Thread(target=httpd.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        assert _json(f"{base}/health")["ok"] is True
        r = _json(f"{base}/asr/transcribe_wav", {"wav": "/tmp/a.wav"})
        assert r == {"ok": True, "text": "开饭时间到了"}
        import base64
        r2 = _json(f"{base}/asr/transcribe_pcm",
                   {"pcm16_b64": base64.b64encode(b"x" * 3200).decode(),
                    "sample_rate": 16000})
        assert r2["text"] == "西红柿炒鸡蛋"
        r3 = _json(f"{base}/asr/record", {"seconds": 1.5})
        assert r3["ok"] and base64.b64decode(r3["pcm16_b64"])
        out = tmp_path / "speak.wav"
        r4 = _json(f"{base}/tts/speak",
                   {"text": "好的", "out_wav": str(out), "timesteps": 6})
        assert r4["ok"] and out.exists() and r4["bytes"] > 44
        assert calls["wav"] == "/tmp/a.wav"
        assert calls["pcm"] == (b"x" * 3200, 16000)
        assert calls["record"] == 1.5
        assert calls["speak"] == ("好的", 6)
        assert _json(f"{base}/shutdown", {})["stopping"] is True
    finally:
        # 若测试中途失败也要停掉 server 线程
        try:
            _json(f"http://127.0.0.1:{httpd.server_address[1]}/shutdown", {})
        except Exception:
            httpd.shutdown()
        t.join(timeout=3.0)
        httpd.server_close()
    assert not t.is_alive()


def test_local_voice_routes_to_service_and_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(lv, "sensevoice_status", lambda cfg=None: (True, "ok"))
    monkeypatch.setattr(lv, "voxcpm2_status", lambda cfg=None: (True, "ok"))
    monkeypatch.setattr(lv, "_service_base", lambda cfg=None: "http://127.0.0.1:9")

    seen = {}

    def fake_service(path, payload=None, *, timeout=5.0, base=""):
        seen[path] = payload
        return {"ok": True, "text": "来自服务", "wav": str(payload.get("out_wav"))}

    monkeypatch.setattr(lv, "_service_json", fake_service)

    def no_worker(*a, **k):
        raise AssertionError("服务可用时不应启动本地 worker")

    monkeypatch.setattr(lv, "_get_worker", no_worker)
    assert lv.asr_transcribe_wav("/tmp/a.wav") == "来自服务"
    assert lv.asr_transcribe_pcm(b"x" * 6400) == "来自服务"
    assert seen["/asr/transcribe_wav"]["wav"] == "/tmp/a.wav"
    assert seen["/asr/transcribe_pcm"]["sample_rate"] == 16000

    out = tmp_path / "o.wav"
    out.write_bytes(b"RIFF" + b"\0" * 64)
    assert lv.synthesize_speech_local("你好", out) == str(out)
    assert seen["/tts/speak"]["text"] == "你好"

    # 服务不可达 -> 回落本地 worker
    def down(path, payload=None, *, timeout=5.0, base=""):
        raise lv.ServiceUnavailable("connection refused")

    monkeypatch.setattr(lv, "_service_json", down)

    class _FakeWorker:
        def request(self, payload, timeout=60.0):
            return {"text": "来自本地"}

    monkeypatch.setattr(lv, "_get_worker", lambda kind, cfg=None: _FakeWorker())
    assert lv.asr_transcribe_wav("/tmp/a.wav") == "来自本地"
    assert lv.asr_transcribe_pcm(b"x" * 6400) == "来自本地"

def test_voice_service_accepting_before_tts_ready():
    """ASR 就绪即可接单（accepting），TTS 加载中不阻塞 start；有模型报错则不再 accepting。"""
    from kitchen import local_voice as lv
    from kitchen import voice_service as vs

    cfg = lv.VoiceConfig(python=Path("/tmp/py"), sensevoice_dir=Path("/tmp/sv"),
                         voxcpm2_dir=Path("/tmp/vx"))
    st = vs.VoiceServiceState(cfg)
    st.set_worker("asr", state="ready", ready=True, pid=1)
    st.set_worker("tts", state="loading", ready=False)
    h = st.health()
    assert h["ok"] is False and h["accepting"] is True
    st.set_worker("tts", state="ready", ready=True, pid=2)
    h2 = st.health()
    assert h2["ok"] is True and h2["accepting"] is True
    st.set_worker("tts", state="error", ready=False, error="boom")
    assert st.health()["accepting"] is False
