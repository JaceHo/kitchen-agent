"""板端 SenseVoice 心跳超时卸载后的自愈回归（2026-12-23 实机事故）。

官方 SenseVoice 服务 30s 没收到 /heartbeat 会释放模型，之后 /asr 全 500；
旧板端语音监听只反复请求，听不到「巡检模式 / 烹饪模式」且 UI 无反馈。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.board import BoardVoiceInput  # noqa: E402


class _FakeAsr:
    def __init__(self, state):
        self.state = state
        self.refer_calls = 0

    def refer(self, audio_data=b""):
        self.refer_calls += 1
        return "巡检模式" if self.state["loaded"] else ""


def _stub_server(monkeypatch, state, calls):
    v = BoardVoiceInput(preload=False)
    v._asr = _FakeAsr(state)

    def fake_http(path, *, method="GET", body=None, timeout=1.5):
        calls.append((path, method, body))
        if path == "/heartbeat":
            return '{"satus":"ok"}'
        if path == "/status":
            return json.dumps({"status": "loaded" if state["loaded"] else "not loaded"})
        if path == "/start_model":
            payload = json.loads((body or b"{}").decode("utf-8"))
            assert payload["model_path"] == v.model_path
            assert payload["stream"] is False
            state["loaded"] = True
            return '{"status":"loaded"}'
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(v, "_local_http", fake_http)
    return v


def test_transcribe_reloads_unloaded_model_then_recognizes(monkeypatch):
    state = {"loaded": False}
    calls = []
    v = _stub_server(monkeypatch, state, calls)
    out = v.transcribe(b"x" * 6400)
    assert out == "巡检模式"
    assert state["loaded"] is True
    assert v._reload_count == 1
    assert any(p == "/start_model" and m == "POST" for p, m, _ in calls)


def test_keepalive_heartbeat_and_status_reload(monkeypatch):
    state = {"loaded": False}
    calls = []
    v = _stub_server(monkeypatch, state, calls)
    v._keepalive_once(check_status=True)
    paths = [p for p, _, _ in calls]
    assert "/heartbeat" in paths
    assert "/status" in paths
    assert "/start_model" in paths
    assert state["loaded"] is True and v._reload_count == 1


def test_transcribe_does_not_reload_when_loaded_or_silent(monkeypatch):
    state = {"loaded": True}
    calls = []
    v = _stub_server(monkeypatch, state, calls)
    # 已加载时静音返回空串：只查状态，不重载
    v._asr.state["loaded"] = True
    orig_refer = v._asr.refer

    def silent_refer(audio_data=b""):
        v._asr.refer_calls += 1
        return ""

    v._asr.refer = silent_refer
    out = v.transcribe(b"x" * 6400)
    assert out == ""
    assert not any(p == "/start_model" for p, _, _ in calls)
    assert v._reload_count == 0
