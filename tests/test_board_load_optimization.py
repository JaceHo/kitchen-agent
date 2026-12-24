#!/usr/bin/env python3
"""板端高负载回归：持续隐患边沿告警 + 省电可休眠 + 语音 VAD 门控 + 审计增量刷新。"""
from __future__ import annotations

import json
import math
import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from kitchen import audit_log, board, board_ui, patrol as patrol_mod  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402

from test_power_sleep import _events, _make_ui  # noqa: E402


def _hazard_verdict(_path):
    return {"normal": False, "summary": "电线杂乱",
            "hazards": [{"item": "电线杂乱", "confidence": "高", "score": 0.95}],
            "confidence": "高", "person_present": True}


def test_patrol_alert_gate_suppresses_same_hazard_and_reopens_on_change():
    calls = []

    def sink(name):
        return lambda msg: calls.append((name, msg)) or True

    sinks = {k: sink(k) for k in
             ("screen_alert", "voice_callout", "manual_confirm", "push")}
    gate = {"repeat_sec": 600.0}
    targets = [{"id": "stove", "label": "灶台"}]
    for _ in range(3):
        patrol_mod.patrol(lambda t: "/tmp/x.jpg", _hazard_verdict, sinks,
                          targets=targets, alert_gate=gate)
    assert len([c for c in calls if c[0] == "screen_alert"]) == 1, calls
    assert len([c for c in calls if c[0] == "voice_callout"]) == 1, calls
    assert len([c for c in calls if c[0] == "push"]) == 1, calls

    changed = lambda _p: {  # noqa: E731
        "normal": False, "summary": "明火",
        "hazards": [{"item": "明火", "confidence": "高", "score": 0.95}],
        "confidence": "高", "person_present": True}
    patrol_mod.patrol(lambda t: "/tmp/x.jpg", changed, sinks,
                      targets=targets, alert_gate=gate)
    assert len([c for c in calls if c[0] == "screen_alert"]) == 2, calls

    safe = lambda _p: {"normal": True, "hazards": [], "summary": "正常",  # noqa: E731
                       "confidence": "高", "person_present": True}
    patrol_mod.patrol(lambda t: "/tmp/x.jpg", safe, sinks,
                      targets=targets, alert_gate=gate)
    patrol_mod.patrol(lambda t: "/tmp/x.jpg", changed, sinks,
                      targets=targets, alert_gate=gate)
    assert len([c for c in calls if c[0] == "screen_alert"]) == 3, calls


def test_set_report_keeps_ack_on_identical_report_but_resets_on_change(tmp_path):
    ui, _disp, _touch = _make_ui()
    ui.set_report({"risk": "danger", "summary": "电线", "ts": time.time()})
    ui.acknowledged = True
    ui.set_report({"risk": "danger", "summary": "电线", "ts": time.time()})
    assert ui.acknowledged is True
    ui.set_report({"risk": "safe", "summary": "正常", "ts": time.time()})
    assert ui.acknowledged is False
    ui.acknowledged = True
    ui.set_report({"risk": "danger", "summary": "明火", "ts": time.time()})
    assert ui.acknowledged is False


def test_persistent_hazard_alerts_once_then_screen_still_sleeps(tmp_path):
    ui, _disp, _touch = _make_ui()
    ui.page = "patrol"
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    calls = []
    st = {"t0": time.time(), "sleep_at": None, "patrols": 0}

    def voice(msg, **kwargs):
        calls.append(msg)
        return True

    def analyze(path):
        st["patrols"] += 1
        return _hazard_verdict(path)

    def need_exit():
        if ui.power_state == "sleep":
            if st["sleep_at"] is None:
                st["sleep_at"] = time.time()
            return time.time() - st["sleep_at"] > 0.45
        return time.time() - st["t0"] > 5.0

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=0.12, rounds=0,
        live_interval=0, sinks={"screen_alert": ui.alert_sink,
                                "manual_confirm": ui.alert_sink,
                                "voice_callout": voice,
                                "log_only": lambda m: None},
        need_exit=need_exit, idle_dim_sec=0.12, idle_sleep_sec=0.28,
    )
    ev = _events(tmp_path / "ui_events.jsonl")
    assert any(e["event"] == "power_sleep" for e in ev), ev
    # 持续同一风险：告警/语音只首轮一次，睡眠后不会被后续轮次反复叫醒。
    assert len([c for c in calls if "电线" in c]) == 1, calls
    wakes = [e for e in ev if e["event"] == "power_wake"
             and e.get("reason") in ("patrol_alert", "patrol_risk")]
    assert len(wakes) <= 1, wakes
    assert st["patrols"] >= 2


def _pcm(pattern):
    vals = []
    for i in range(16000):
        t = i / 16000
        vals.append(max(-32768, min(32767, int(pattern(t)))))
    return b"".join(struct.pack("<h", v) for v in vals)


def test_pcm_speech_gate_rejects_silence_and_steady_noise_but_keeps_speech():
    silence = _pcm(lambda t: 0)
    hum = _pcm(lambda t: 100 * math.sin(2 * math.pi * 50 * t))
    fan = _pcm(lambda t: 800 * math.sin(2 * math.pi * 120 * t))
    speech = _pcm(lambda t: (3000 * math.sin(2 * math.pi * 220 * t)
                             if 0.35 < t < 0.75 else 20 * math.sin(2 * math.pi * 50 * t)))
    assert board.pcm_is_speech_like(silence)[0] is False
    assert board.pcm_is_speech_like(hum)[0] is False
    assert board.pcm_is_speech_like(fan)[0] is False
    assert board.pcm_is_speech_like(speech)[0] is True


def test_watch_loop_skips_asr_for_silence_and_runs_for_speech():
    silence = _pcm(lambda t: 0)
    speech = _pcm(lambda t: (3000 * math.sin(2 * math.pi * 220 * t)
                             if 0.35 < t < 0.75 else 20 * math.sin(2 * math.pi * 50 * t)))
    for pcm, expect in ((silence, 0), (speech, 1)):
        v = board.BoardVoiceInput(preload=False)
        v._watch_window_bytes = len(pcm)
        with v._ring_lock:
            v._watch_ring.extend(pcm)
        calls = []
        done = threading.Event()

        def fake_transcribe(data, _calls=calls, _done=done):
            _calls.append(len(data))
            _done.set()
            return ""

        v.transcribe = fake_transcribe
        t = threading.Thread(target=v._watch_loop,
                             args=(lambda _txt: None, 0.05), daemon=True)
        t.start()
        if expect:
            assert done.wait(1.5), "speech window should reach ASR"
        else:
            time.sleep(0.25)
        v._watch_stop.set()
        t.join(1.0)
        assert len(calls) == expect, (expect, calls)


def test_audit_tail_incremental_and_reload_does_not_reparse_old(tmp_path):
    path = tmp_path / "audit.jsonl"
    audit = audit_log.AuditLog(path)
    audit.record("patrol", "round", title="一", summary="a")
    entries, off = audit_log.read_audit_tail(path, 0)
    assert len(entries) == 1 and off == path.stat().st_size
    entries2, off2 = audit_log.read_audit_tail(path, off)
    assert entries2 == [] and off2 == off
    audit.record("patrol", "round", title="二", summary="b")
    entries3, off3 = audit_log.read_audit_tail(path, off)
    assert [e["title"] for e in entries3] == ["二"] and off3 > off


def test_realtime_camera_defaults_throttle_isp_and_eco():
    cam = board.RealtimeCamera()
    assert cam.frame_sleep >= 0.25
    assert cam.eco_interval >= 1.5
    assert cam.eco_frame_sleep >= 0.6


def test_realtime_camera_requests_low_fps_and_falls_back():
    class _Cam:
        def __init__(self, w, h, fmt, fps=None):
            self.args = (w, h, fmt, fps)
        def read(self, wait=True):
            return self
        def close(self):
            pass
    class _Mod:
        class camera:
            @staticmethod
            def Camera(w, h, fmt, fps=None):
                return _Cam(w, h, fmt, fps)
        class image:
            class Format:
                FMT_RGB888 = "rgb"
    mod = _Mod()
    cam = board.RealtimeCamera(out_dir="/tmp", _maix=(mod.camera, mod.image), fps=4)
    c = cam._open_cam()
    assert c.args[3] == 4, c.args
    # 只有 3 参的 fake/老固件必须自动退回
    class _Old:
        class camera:
            @staticmethod
            def Camera(w, h, fmt):
                return _Cam(w, h, fmt)
        image = _Mod.image
    old = board.RealtimeCamera(out_dir="/tmp", _maix=(_Old.camera, _Old.image), fps=4)
    assert old._open_cam().args[3] is None


def test_pcm_speech_gate_rejects_short_transient():
    # 20ms 短促噪声（<180ms 持续）即使峰值很高也不应触发 ASR
    short = bytearray()
    for _ in range(20):
        short += b"\x00\x00"
    for _ in range(6):
        short += (3000).to_bytes(2, "little", signed=True) * 320
    for _ in range(40):
        short += b"\x00\x00"
    ok, peak, _med, active = board.pcm_is_speech_like(bytes(short))
    assert peak > 1000 and active < 180 and ok is False


def test_transcribe_prefers_raw_pcm_endpoint_and_falls_back(monkeypatch):
    class _Asr:
        def __init__(self):
            self.refer_calls = 0
        def refer(self, audio_data=None):
            self.refer_calls += 1
            return "旧接口"

    v = board.BoardVoiceInput(preload=False)
    v._asr = _Asr()
    monkeypatch.setattr(v, "_sense_status", lambda: "loaded")
    monkeypatch.setattr(v, "_transcribe_pcm", lambda pcm: "巡检模式")
    assert v.transcribe(b"\0" * 3200) == "巡检模式"
    assert v._pcm_endpoint is True
    assert v._asr.refer_calls == 0

    class _Http404(Exception):
        code = 404

    v2 = board.BoardVoiceInput(preload=False)
    v2._asr = _Asr()
    monkeypatch.setattr(v2, "_sense_status", lambda: "loaded")
    def _missing(_pcm):
        raise _Http404("no endpoint")
    monkeypatch.setattr(v2, "_transcribe_pcm", _missing)
    assert v2.transcribe(b"\0" * 3200) == "旧接口"
    assert v2._pcm_endpoint is False
    assert v2._asr.refer_calls == 1

    class _Http503(Exception):
        code = 503

    v3 = board.BoardVoiceInput(preload=False)
    v3._asr = _Asr()
    monkeypatch.setattr(v3, "_sense_status", lambda: "loaded")
    def _unloaded(_pcm):
        raise _Http503("model not loaded")
    monkeypatch.setattr(v3, "_transcribe_pcm", _unloaded)
    assert v3.transcribe(b"\0" * 3200) == "旧接口"
    assert v3._asr.refer_calls == 1
    assert v3._pcm_endpoint is None


def test_transcribe_pcm_parses_list_response(monkeypatch):
    class _Resp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return b'{"text": ["\\u5c0f\\u7075"]}'
    class _Opener:
        def __init__(self):
            self.req = None
        def open(self, req, timeout=None):
            self.req = req
            return _Resp()
    op = _Opener()
    monkeypatch.setattr(board.urllib.request, "build_opener", lambda *_a: op)
    v = board.BoardVoiceInput(preload=False)
    v._asr = object()
    assert v._transcribe_pcm(b"\1\0" * 3200) == "小灵"
    assert op.req.full_url.endswith("/asr_pcm")
    assert op.req.data == b"\1\0" * 3200
    assert op.req.headers.get("Content-type") == "application/octet-stream"


def test_patrol_multi_target_same_hazard_alerts_once_with_spoken_chinese():
    calls = []

    def sink(name):
        return lambda msg: calls.append((name, msg)) or True

    sinks = {k: sink(k) for k in
             ("screen_alert", "voice_callout", "manual_confirm", "push")}
    gate = {"repeat_sec": 600.0}
    targets = [
        {"id": "stove", "label": "灶台"},
        {"id": "sink", "label": "水槽"},
        {"id": "person", "label": "人在场"},
    ]
    patrol_mod.patrol(lambda t: "/tmp/same.jpg", _hazard_verdict, sinks,
                      targets=targets, alert_gate=gate)
    voice = [m for n, m in calls if n == "voice_callout"]
    assert len(voice) == 1, calls
    assert "电线杂乱" in voice[0] and voice[0].startswith("巡检提醒"), voice
    assert "kitchen" not in voice[0].lower() and "高" not in voice[0], voice
