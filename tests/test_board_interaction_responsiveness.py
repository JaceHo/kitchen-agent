#!/usr/bin/env python3
"""板端菜单/语音命令响应性回归（2026-12-24 真机验收）。

覆盖：
- 进入「记录」页不再全量重验 2400+ 行哈希链（增量链缓存，语义与全量一致）；
- 录音「说完即停」：按钮语音不再固定傻等 4s；
- 暂停常驻监听时等待录音线程释放麦克风锁，避免 TTS 命中缓存时 aplay Busy。
"""
from __future__ import annotations

import os
import struct
import sys
import threading
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import board  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402


def _tone_chunk(seconds: float, amp: int) -> bytes:
    n = int(16000 * seconds)
    return struct.pack("<h", amp) * n


def _silence_chunk(seconds: float) -> bytes:
    return b"\x00\x00" * int(16000 * seconds)


def test_verify_audit_chain_cached_matches_full_on_append_and_tamper(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = audit_mod.AuditLog(path)
    log.record("patrol", "round", title="一", summary="a")
    log.record("patrol", "round", title="二", summary="b")
    want = audit_mod.verify_audit_chain(path)
    res, cache = audit_mod.verify_audit_chain_cached(path)
    assert res == want and res["ok"] and res["count"] == 2
    assert cache is not None and cache["offset"] == path.stat().st_size

    # 只追加：走增量尾部校验，结果仍与全量逐字节一致
    log.record("patrol", "round", title="三", summary="c")
    res2, cache2 = audit_mod.verify_audit_chain_cached(path, cache)
    assert res2 == audit_mod.verify_audit_chain(path)
    assert res2["ok"] and res2["count"] == 3
    assert cache2["offset"] == path.stat().st_size

    # 文件内容未变：直接复用缓存结果
    res3, cache3 = audit_mod.verify_audit_chain_cached(path, cache2)
    assert res3 == res2 and cache3 is cache2

    # 旧前缀原地篡改：前缀 SHA 不匹配 → 回退全量并如实报错
    raw = bytearray(path.read_bytes())
    idx = raw.find("一".encode("utf-8"))
    assert idx > 0
    raw[idx:idx + 3] = "九".encode("utf-8")
    path.write_bytes(bytes(raw))
    res4, _ = audit_mod.verify_audit_chain_cached(path, cache2)
    full = audit_mod.verify_audit_chain(path)
    assert res4 == full and res4["ok"] is False and res4["broken_at"] == 1


def test_ui_audit_tab_reuses_incremental_chain_cache(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = audit_mod.AuditLog(path)
    log.record("patrol", "round", title="一", summary="a")
    ui, _touch = _make_ui(tmp_path)
    ui.set_audit_store(path)
    assert ui.audit_chain["ok"] and ui.audit_chain["count"] == 1

    # 进入记录页前的追加只应增量校验；若还调全量 verify 就直接失败
    log.record("patrol", "round", title="二", summary="b")
    monkeypatch.setattr(
        audit_mod, "verify_audit_chain",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("full verify called")))
    ui.page = "audit"
    ui.reload_audit()
    assert ui.audit_chain["ok"] and ui.audit_chain["count"] == 2
    assert len(ui.audit_entries) == 2


def test_record_stops_after_speech_tail_silence(monkeypatch):
    chunks = [
        _silence_chunk(0.2),
        *[_tone_chunk(0.2, 2000) for _ in range(5)],   # 1.0s 说话
        *[_silence_chunk(0.2) for _ in range(5)],      # 1.0s 尾部静音
    ]
    state = {"i": 0}

    class _FakeRecorder:
        def __init__(self, **_kw):
            pass

        def volume(self, _v):
            pass

        def record(self, _n):
            i = state["i"]
            state["i"] += 1
            return chunks[i] if i < len(chunks) else b""

    fake_audio = types.ModuleType("maix.audio")
    fake_audio.Recorder = _FakeRecorder
    fake_maix = types.ModuleType("maix")
    fake_maix.audio = fake_audio
    monkeypatch.setitem(sys.modules, "maix", fake_maix)
    monkeypatch.setitem(sys.modules, "maix.audio", fake_audio)

    v = board.BoardVoiceInput(preload=False)
    t0 = time.time()
    pcm = v._record(4.0, early_stop_silence=0.55)
    elapsed = time.time() - t0
    # 0.2s 静音 + 1.0s 说话 + 0.6s 静音 ≈ 1.8s 即停，远短于固定 4s
    assert 1.5 <= len(pcm) / 32000.0 <= 2.2
    assert elapsed < 1.5


def test_pause_watch_waits_for_recorder_release():
    v = board.BoardVoiceInput(preload=False)
    v._mic_lock.acquire()
    release = threading.Timer(0.12, v._mic_lock.release)
    release.start()
    t0 = time.time()
    v.pause_watch(timeout=1.0)
    elapsed = time.time() - t0
    release.join(1.0)
    assert v._watch_pause.is_set()
    assert elapsed >= 0.08


def test_play_wav_serializes_feedback_tone_and_tts(tmp_path, monkeypatch):
    active = {"now": 0, "max": 0}
    guard = threading.Lock()

    class _Proc:
        returncode = 0
        stderr = b""

    def fake_run(*_a, **_kw):
        with guard:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.05)
        with guard:
            active["now"] -= 1
        return _Proc()

    monkeypatch.setattr(board.subprocess, "run", fake_run)
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"RIFF")
    results = []
    threads = [threading.Thread(target=lambda: results.append(board.play_wav(wav)))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(2.0)
    assert results == [True, True, True]
    assert active["max"] == 1

def test_audit_preview_and_thumbnails_reuse_decoded_image(tmp_path):
    ui, _touch = _make_ui(tmp_path)
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"one")

    class _FakeImage:
        loads = 0

        def load(self, _path):
            self.loads += 1
            return self

        def resize(self, w, h):
            return ("resized", w, h)

    img = _FakeImage()
    # 模拟同一帧里先画主图（368×276）再画缩略图（44×44），以及按压缩放渲染
    a1 = ui._preview_resized(img, photo, 368, 276)
    a2 = ui._preview_resized(img, photo, 368, 276)
    assert a1 == a2 == ("resized", 368, 276) and img.loads == 1
    assert ui._preview_resized(img, photo, 44, 44) == ("resized", 44, 44)
    assert img.loads == 2
    # 文件被替换后缓存失效
    photo.write_bytes(b"two-changed")
    os.utime(photo, ns=(time.time_ns(), time.time_ns()))
    ui._preview_resized(img, photo, 368, 276)
    assert img.loads == 3


def test_record_early_stops_with_large_chunk_trailing_silence(monkeypatch):
    # 模拟板端 rec.record(-1) 返回 1s 大块：第 3 块尾部 0.95s 是静音，应按 20ms 小帧识别并提前结束
    chunks = [
        _silence_chunk(0.2),
        _tone_chunk(1.0, 2000),
        _tone_chunk(0.05, 2000) + _silence_chunk(0.95),
        _silence_chunk(1.0),
    ]
    state = {"i": 0}

    class _FakeRecorder:
        def __init__(self, **_kw):
            pass

        def volume(self, _v):
            pass

        def record(self, _n):
            i = state["i"]
            state["i"] += 1
            return chunks[i] if i < len(chunks) else b""

    fake_audio = types.ModuleType("maix.audio")
    fake_audio.Recorder = _FakeRecorder
    fake_maix = types.ModuleType("maix")
    fake_maix.audio = fake_audio
    monkeypatch.setitem(sys.modules, "maix", fake_maix)
    monkeypatch.setitem(sys.modules, "maix.audio", fake_audio)

    v = board.BoardVoiceInput(preload=False)
    pcm = v._record(4.0, early_stop_silence=0.55)
    assert abs(len(pcm) / 32000.0 - 2.2) < 0.01
    assert v._last_record_stats["early_stopped"] is True
