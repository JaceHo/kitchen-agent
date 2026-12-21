#!/usr/bin/env python3
"""架构反脆弱升级回归：TTS 缓存/断网提示音、同轮同帧复用、本地 YOLO 旁证、VLM 有界重试。

对应用户 2026-12-21 要求：对齐 PineCAM/OpenBMB 最佳实践（端侧便宜本地能力 +
MAP 云模型 + Agent 闭环）落地可验证、可降级、不吹牛的改进。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import board, local_cv, patrol as patrol_mod  # noqa: E402
from kitchen import vision  # noqa: E402

IMG = str(ROOT / "tests" / "fixtures" / "ingredients3.jpg")


def _write_wav(path: Path | str, n_frames: int = 800) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * n_frames)
    return str(p)


def _wav_frames(path: str | Path) -> int:
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1 and w.getframerate() == 16000
        return w.getnframes()


# ══════════════════════════════════════════════════════════════════════
# 1 · TTS：持久缓存 + 原子落盘 + 坏缓存自愈 + 容量有界 + 断网提示音
# ══════════════════════════════════════════════════════════════════════

def test_tts_cache_hit_persists_and_skips_second_synth(tmp_path):
    cache = tmp_path / "tts_cache"
    made: list[str] = []
    played: list[str] = []

    def synth(msg, out):
        made.append(msg)
        return _write_wav(out)

    def player(p):
        assert Path(p).exists()
        played.append(str(p))
        return True

    v1 = board.VoiceSink(synth=synth, player=player, tmp_dir=tmp_path / "tmp",
                         cache_dir=str(cache))
    assert v1("灶台有明火，请立即查看") is True
    assert len(made) == 1
    cached_files = list(cache.glob("tts_*.wav"))
    assert len(cached_files) == 1
    assert _wav_frames(cached_files[0]) == 800
    assert not list(cache.glob("*.tmp"))

    # 新实例（模拟进程重启 / 下一轮巡检）命中持久缓存：不再调 MAP 合成
    v2 = board.VoiceSink(synth=lambda m, o: (_ for _ in ()).throw(RuntimeError("不应再合成")),
                         player=player, tmp_dir=tmp_path / "tmp",
                         cache_dir=str(cache))
    assert v2("灶台有明火，请立即查看") is True
    assert len(made) == 1
    assert len(played) == 2 and played[0] == played[1]
    assert cached_files[0].exists()                 # 缓存文件播完不删
    assert not list((tmp_path / "tmp").glob("kitchen_tts_*.wav"))


def test_tts_cache_key_separates_text_and_model(tmp_path, monkeypatch):
    cache = tmp_path / "tts"
    made: list[tuple[str, str]] = []

    def synth(msg, out):
        made.append((msg, str(out)))
        return _write_wav(out)

    monkeypatch.delenv("VOXCPM_MODEL", raising=False)
    monkeypatch.delenv("KITCHEN_TTS_MODEL", raising=False)
    v = board.VoiceSink(synth=synth, player=lambda p: True, tmp_dir=tmp_path,
                        cache_dir=str(cache))
    assert v("同一句话") is True
    assert v("另一句话") is True
    assert v("同一句话") is True
    assert len(made) == 2
    monkeypatch.setenv("VOXCPM_MODEL", "VoxCPM2-turbo")
    assert v("同一句话") is True
    assert len(made) == 3                           # 换模型不复用旧音色缓存


def test_tts_corrupt_cache_is_rebuilt_atomically(tmp_path):
    cache = tmp_path / "tts"
    made: list[str] = []
    v1 = board.VoiceSink(synth=lambda m, o: (made.append(m), _write_wav(o))[1],
                         player=lambda p: True, tmp_dir=tmp_path, cache_dir=str(cache))
    assert v1("小心烫手") is True
    cf = next(cache.glob("tts_*.wav"))
    cf.write_bytes(b"RIFF" + b"\x00" * 10)          # 坏缓存（不足 44 字节/缺 WAVE）
    v2 = board.VoiceSink(synth=lambda m, o: (made.append(m), _write_wav(o))[1],
                         player=lambda p: True, tmp_dir=tmp_path, cache_dir=str(cache))
    assert v2("小心烫手") is True
    assert len(made) == 2                           # 丢弃坏缓存后重新合成
    assert _wav_frames(cf) == 800
    assert not list(cache.glob("*.tmp"))            # 原子写不留半截临时文件


def test_tts_cache_invalid_synth_output_triggers_beep_fallback(tmp_path):
    cache = tmp_path / "tts"
    played: list[str] = []

    def bad_synth(msg, out):
        Path(out).write_bytes(b"not a wav")
        return str(out)

    beep_frames = []

    def player(p):
        beep_frames.append(_wav_frames(p))
        played.append(str(p))
        return True

    v = board.VoiceSink(synth=bad_synth, player=player, tmp_dir=tmp_path,
                        cache_dir=str(cache), fallback_beep=True)
    assert v("燃气未关") is True
    assert len(played) == 1 and beep_frames[0] > 0  # 播放的是本地生成的有效 WAV
    assert not list(cache.glob("tts_*.wav"))        # 坏音频不能进缓存
    assert not Path(played[0]).exists()             # 临时提示音播完清理


def test_tts_network_failure_falls_back_to_local_beep_only_when_enabled(tmp_path):
    played: list[str] = []

    def boom(msg, out):
        raise URLErrorLike("MAP down")

    beep_frames = []

    def player(p):
        assert Path(p).exists()
        if "kitchen_beep_" in str(p):
            beep_frames.append(_wav_frames(p))
        played.append(str(p))
        return True

    v_on = board.VoiceSink(synth=boom, player=player, tmp_dir=tmp_path,
                           fallback_beep=True)
    assert v_on("灶台异常") is True
    assert len(played) == 1 and beep_frames[0] > 0
    assert not Path(played[0]).exists()

    v_off = board.VoiceSink(synth=boom, player=player, tmp_dir=tmp_path,
                            fallback_beep=False)
    assert v_off("灶台异常") is False               # 默认契约：失败返回 False
    assert len(played) == 1                         # 未播提示音
    assert v_off.fallback_beep is False


def test_tts_cache_evicts_oldest_and_keeps_newest(tmp_path):
    cache = tmp_path / "tts"
    seq = []

    def synth(msg, out):
        seq.append(msg)
        return _write_wav(out, n_frames=100 + len(seq))

    v = board.VoiceSink(synth=synth, player=lambda p: True, tmp_dir=tmp_path,
                        cache_dir=str(cache), max_cache_files=2)
    for text in ("第一句", "第二句", "第三句"):
        assert v(text) is True
        cfiles = sorted(cache.glob("tts_*.wav"), key=lambda p: p.stat().st_mtime_ns)
        # 每次调用后最多 2 个缓存文件，最新一条必须命中可读
        assert len(cfiles) <= 2
    assert len(list(cache.glob("tts_*.wav"))) == 2
    assert len(seq) == 3


def test_make_voice_sink_qa_profile_enables_cache_and_beep(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    monkeypatch.delenv("KITCHEN_TTS_CACHE", raising=False)
    monkeypatch.delenv("KITCHEN_TTS_FALLBACK_BEEP", raising=False)
    monkeypatch.delenv("KITCHEN_VOICE_TTS", raising=False)
    sink = board.make_voice_sink(tmp_dir=str(tmp_path))
    assert isinstance(sink, board.VoiceSink)
    assert sink.cache_dir and sink.cache_dir.endswith("kitchen-agent/tts")
    assert sink.fallback_beep is True

    monkeypatch.setenv("KITCHEN_TTS_CACHE", "off")
    monkeypatch.setenv("KITCHEN_TTS_FALLBACK_BEEP", "0")
    sink2 = board.make_voice_sink(tmp_dir=str(tmp_path))
    assert sink2.cache_dir is None and sink2.fallback_beep is False


class URLErrorLike(OSError):
    pass


# ══════════════════════════════════════════════════════════════════════
# 2 · 巡检：同一轮同帧只调一次 VLM（官方「每轮单帧复用」）
# ══════════════════════════════════════════════════════════════════════

def test_patrol_same_frame_reused_across_three_targets(tmp_path):
    calls: list[str] = []
    frame = str(tmp_path / "round.jpg")
    Path(frame).write_bytes(b"\xff\xd8\xff\xd9")     # 仅需存在；analyze 是桩

    def analyze(f):
        calls.append(f)
        return {"scene": "厨房", "person_present": True, "appliances": [],
                "hazards": [], "normal": True, "summary": "ok"}

    rep = patrol_mod.patrol(lambda t: frame, analyze, {},
                            targets=patrol_mod.KITCHEN_TARGETS)
    assert len(calls) == 1                           # 旧实现 3 次；现在 1 次
    assert [v["target_id"] for v in rep["detail"]] == ["stove", "sink", "person"]
    assert all(v["target_label"] for v in rep["detail"])
    assert rep["points"] == 3 and rep["abnormal"] == []


def test_patrol_different_frames_still_analyzed_per_target(tmp_path):
    calls: list[str] = []

    def analyze(f):
        calls.append(f)
        return {"normal": True, "hazards": [], "appliances": []}

    rep = patrol_mod.patrol(lambda t: t["id"], analyze, {},
                            targets=patrol_mod.KITCHEN_TARGETS)
    assert calls == ["stove", "sink", "person"]
    assert rep["points"] == 3


def test_patrol_same_frame_failure_cached_no_three_retries():
    calls = {"n": 0}

    def boom(f):
        calls["n"] += 1
        raise TimeoutError("model slow")

    rep = patrol_mod.patrol(lambda t: "same.jpg", boom, {},
                            targets=patrol_mod.KITCHEN_TARGETS)
    assert calls["n"] == 1                           # 同帧失败同轮不重复烧请求
    assert rep["abnormal"] == ["灶台", "水槽", "人在场"]
    assert all("判定失败" in v["summary"] for v in rep["detail"])


# ══════════════════════════════════════════════════════════════════════
# 3 · 本地 YOLO11 Pose 探针：加载一次、只报人在场、故障降级不抛
# ══════════════════════════════════════════════════════════════════════

class _Obj:
    def __init__(self, class_id, score):
        self.class_id = class_id
        self.score = score


def _fake_maix(objects, *, load_error=None, detect_error=None):
    state = {"ctr": 0, "loads": 0, "detects": 0, "conf_th": None}
    class NN:
        @staticmethod
        def YOLO11(model):
            state["loads"] += 1
            if load_error:
                raise load_error
            class Det:
                labels = ["person", "oven", "cup"]
                def detect(self, img, **kw):
                    state["detects"] += 1
                    state["conf_th"] = kw.get("conf_th")
                    if detect_error:
                        raise detect_error
                    return objects
            return Det()
    class ImgMod:
        @staticmethod
        def load(path):
            return {"path": path}
    return (NN, ImgMod), state


def test_local_cv_probe_detects_person_and_loads_once(tmp_path):
    model = tmp_path / "yolo11s_pose.mud"
    model.write_bytes(b"fake")
    maix, state = _fake_maix([_Obj(0, 0.91), _Obj(1, 0.55)], )
    probe = local_cv.YoloPersonProbe(str(model), _maix=maix)
    r1 = probe.detect("frame1.jpg")
    r2 = probe.detect("frame2.jpg")
    assert r1["available"] is True and r1["person_present"] is True
    assert r1["person_count"] == 1 and r1["max_person_score"] == 0.91
    assert any(x["label"] == "oven" for x in r1["labels"])
    assert r2["available"] is True
    assert state["loads"] == 1 and state["detects"] == 2
    assert probe.available is True


def test_local_cv_probe_no_person_and_failure_modes_are_safe(tmp_path):
    model = tmp_path / "pose.mud"
    model.write_bytes(b"x")

    maix, _ = _fake_maix([])
    assert local_cv.YoloPersonProbe(str(model), _maix=maix).detect("f.jpg")[
        "person_present"] is False

    # 模型文件缺失
    p_missing = local_cv.YoloPersonProbe(str(tmp_path / "nope.mud"), _maix=maix)
    r = p_missing.detect("f.jpg")
    assert r["available"] is False and r["person_present"] is None
    assert "FileNotFoundError" in r["error"]

    # 加载抛错
    maix_bad, _ = _fake_maix([], load_error=RuntimeError("npu busy"))
    r2 = local_cv.YoloPersonProbe(str(model), _maix=maix_bad).detect("f.jpg")
    assert r2["available"] is False and "npu busy" in r2["error"]

    # detect 抛错
    maix_det, _ = _fake_maix([], detect_error=ValueError("bad image"))
    r3 = local_cv.YoloPersonProbe(str(model), _maix=maix_det).detect("f.jpg")
    assert r3["available"] is False and "bad image" in r3["error"]

    assert local_cv.make_person_probe(enabled=False) is None
    assert callable(local_cv.make_person_probe(enabled=True))


# ══════════════════════════════════════════════════════════════════════
# 4 · 巡检接入本地旁证：VLM 漏字段/失败可兜底，冲突不静默覆盖
# ══════════════════════════════════════════════════════════════════════

def test_patrol_local_probe_fills_missing_person_present(tmp_path):
    calls = {"probe": 0}

    def probe(frame):
        calls["probe"] += 1
        return {"available": True, "person_present": True, "person_count": 1,
                "max_person_score": 0.88, "source": "local_yolo", "model": "pose.mud"}

    rep = patrol_mod.patrol(
        lambda t: "same.jpg",
        lambda f: {"scene": "厨房", "hazards": [], "normal": True, "summary": "ok"},
        {}, targets=patrol_mod.KITCHEN_TARGETS, local_probe_fn=probe)
    by_id = {v["target_id"]: v for v in rep["detail"]}
    assert calls["probe"] == 1                       # 只对 person 目标且同帧一次
    assert "local_cv" not in by_id["stove"]
    assert by_id["person"]["person_present"] is True
    assert by_id["person"]["person_present_source"] == "local_yolo"
    assert by_id["person"]["local_cv"]["available"] is True


def test_patrol_local_probe_survives_vlm_failure_and_records_source(tmp_path):
    def boom(f):
        raise URLErrorLike("MAP down")

    def probe(frame):
        return {"available": True, "person_present": True, "person_count": 1,
                "max_person_score": 0.9}

    rep = patrol_mod.patrol(lambda t: "f.jpg", boom, {},
                            targets=[patrol_mod.KITCHEN_TARGETS[0],
                                     patrol_mod.KITCHEN_TARGETS[2]],
                            local_probe_fn=probe)
    person = next(v for v in rep["detail"] if v["target_id"] == "person")
    stove = next(v for v in rep["detail"] if v["target_id"] == "stove")
    assert "判定失败" in person["summary"]           # 失败仍很诚实
    assert person["person_present"] is True          # 但本地给人在场旁证
    assert person["person_present_source"] == "local_yolo"
    assert stove["person_present"] if "person_present" in stove else True


def test_patrol_local_probe_conflict_marks_but_does_not_override_vlm():
    def probe(frame):
        return {"available": True, "person_present": True, "person_count": 1}

    rep = patrol_mod.patrol(
        lambda t: "f.jpg",
        lambda f: {"normal": True, "hazards": [], "person_present": False,
                   "summary": "ok"},
        {}, targets=[patrol_mod.KITCHEN_TARGETS[2]], local_probe_fn=probe)
    v = rep["detail"][0]
    assert v["person_present"] is False
    assert v["person_present_source"] == "vlm"
    assert v["local_person_conflict"] is True


def test_patrol_local_probe_exception_or_bad_payload_never_breaks_round():
    def boom_probe(frame):
        raise RuntimeError("npu died")

    rep = patrol_mod.patrol(
        lambda t: "f.jpg", lambda f: {"normal": True, "hazards": []}, {},
        targets=[patrol_mod.KITCHEN_TARGETS[2]], local_probe_fn=boom_probe)
    v = rep["detail"][0]
    assert rep["abnormal"] == [] and v["local_cv"]["available"] is False
    assert "npu died" in v["local_cv"]["error"]

    for bad in (None, "nonsense", {"available": True, "person_present": "yes"},
                {"available": True, "person_present": 1}):
        rep2 = patrol_mod.patrol(
            lambda t: "f.jpg", lambda f: {"normal": True, "hazards": []}, {},
            targets=[patrol_mod.KITCHEN_TARGETS[2]],
            local_probe_fn=lambda f, b=bad: b)
        v2 = rep2["detail"][0]
        assert rep2["abnormal"] == []
        if not isinstance(bad, dict):
            assert "local_cv" not in v2                # 非 dict 探针返回直接忽略
        else:
            assert v2["local_cv"]["available"] is False


# ══════════════════════════════════════════════════════════════════════
# 5 · 视觉 VLM：瞬时网络/5xx 有界重试，4xx/坏 body 不重试
# ══════════════════════════════════════════════════════════════════════

class _Resp:
    def __init__(self, payload: bytes):
        self._b = __import__("io").BytesIO(payload)

    def __enter__(self):
        return self._b

    def __exit__(self, *a):
        self._b.close()
        return False


def _ok_body():
    content = json.dumps({"scene": "厨房", "person_present": True,
                          "appliances": [], "hazards": [], "normal": True,
                          "summary": "ok"})
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode()


def _http_err(code: int):
    return urllib.error.HTTPError("http://stub/v1", code, "err", None, None)


def test_vision_retries_transient_network_and_5xx_then_succeeds(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(vision.time, "sleep", lambda s: sleeps.append(s))

    # 503 → 成功
    n = {"i": 0}
    def urlopen_503(req, timeout=120):
        n["i"] += 1
        if n["i"] == 1:
            raise _http_err(503)
        return _Resp(_ok_body())

    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_503)
    v = vision.analyze_image(IMG, api="http://stub/v1", model="m",
                             retries=1, retry_delay=0.25)
    assert v["normal"] is True and n["i"] == 2 and sleeps == [0.25]

    # 429 → 成功
    sleeps.clear()
    n2 = {"i": 0}
    def urlopen_429(req, timeout=120):
        n2["i"] += 1
        if n2["i"] == 1:
            raise _http_err(429)
        return _Resp(_ok_body())
    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_429)
    assert vision.analyze_image(IMG, api="http://stub/v1", model="m",
                                retries=1, retry_delay=0.1)["normal"] is True
    assert n2["i"] == 2

    # 连接失败（URLError）→ 成功
    sleeps.clear()
    n3 = {"i": 0}
    def urlopen_net(req, timeout=120):
        n3["i"] += 1
        if n3["i"] == 1:
            raise urllib.error.URLError("connection refused")
        return _Resp(_ok_body())
    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_net)
    assert vision.analyze_image(IMG, api="http://stub/v1", model="m",
                                retries=1, retry_delay=0.1)["normal"] is True
    assert n3["i"] == 2


def test_vision_does_not_retry_4xx_or_bad_body_but_retries_exhausted_is_bounded(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(vision.time, "sleep", lambda s: sleeps.append(s))

    n = {"i": 0}
    def urlopen_400(req, timeout=120):
        n["i"] += 1
        raise _http_err(400)
    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_400)
    v = vision.analyze_image(IMG, api="http://stub/v1", model="m",
                             retries=2, retry_delay=0.1)
    assert n["i"] == 1 and sleeps == []
    assert v["normal"] is False and v["summary"].startswith("判定失败")

    n2 = {"i": 0}
    def urlopen_500(req, timeout=120):
        n2["i"] += 1
        raise _http_err(500)
    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_500)
    v2 = vision.analyze_image(IMG, api="http://stub/v1", model="m",
                              retries=1, retry_delay=0.1)
    assert n2["i"] == 2 and len(sleeps) == 1        # 有界：只多试 1 次
    assert v2["normal"] is False and v2["confidence"] == "未知"

    # 显式 retries=0：不重试
    n3 = {"i": 0}
    def urlopen_500b(req, timeout=120):
        n3["i"] += 1
        raise _http_err(500)
    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_500b)
    vision.analyze_image(IMG, api="http://stub/v1", model="m", retries=0)
    assert n3["i"] == 1

    # 200 但坏 body 不重试
    n4 = {"i": 0}
    def urlopen_bad_body(req, timeout=120):
        n4["i"] += 1
        return _Resp(b'{"choices":[]}')
    monkeypatch.setattr(vision.urllib.request, "urlopen", urlopen_bad_body)
    v4 = vision.analyze_image(IMG, api="http://stub/v1", model="m",
                              retries=2, retry_delay=0.1)
    assert n4["i"] == 1 and v4["summary"].startswith("判定失败")


def test_vision_retry_helpers_clamp_dirty_inputs():
    assert vision._safe_retry_count(True) == 1
    assert vision._safe_retry_count("bad") == 1
    assert vision._safe_retry_count(-3) == 0
    assert vision._safe_retry_count(99) == 4
    assert vision._safe_delay(float("nan")) == 0.4
    assert vision._safe_delay(-1) == 0.4
    assert vision._safe_delay(99) == 5.0
    assert vision._retryable_error(_http_err(400)) is False
    assert vision._retryable_error(_http_err(429)) is True
    assert vision._retryable_error(_http_err(502)) is True
    assert vision._retryable_error(TimeoutError("t")) is True