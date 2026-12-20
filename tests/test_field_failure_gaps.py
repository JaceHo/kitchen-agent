#!/usr/bin/env python3
"""现场失效刁钻测试（FF1–FF6）：管线畸形输出、时钟脏值、坏图、配置 URL、麦克风与晨报。

V1 菜谱抓取：模型把 steps 写成字符串/混 None、mins=inf/bool、tags 标量、
   salvage 收到 None、pick_texts 遇脏行——旧实现逐字拆步骤或 OverflowError 崩
V2 做菜会话：调度器传 now="bad"/NaN/Inf，按钮传字符串步骤号，sinks=None——
   start/next/handle/status/tick/switch 不得 TypeError/ValueError
V3 坏图/丢图：手机补拍文件被删或坏 JPEG，vision.analyze_image 与
   cooking.recognize_ingredients 直接穿透 FileNotFoundError/UnidentifiedImageError
V4 部署配置：带 ?query/#fragment 的网关 base 拼出 /v1?x=1/v1/chat；嵌套
   ${A:-${B:-x}} 默认值不展开；load(" dev ") 带空白找不到配置
V5 音频兜底：麦克风缓冲混入 None/字符串/NaN 或非序列，detect_from_spectrum 崩
V6 每日简报：OTA/外置 summary 的 top_hazards 是字符串/None/数字，旧实现
   把「明火」拆成「明、火」或 join 崩；total/high 脏值同理
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import audio, briefing, cooking, settings, vision  # noqa: E402
from kitchen.audio import detect_from_spectrum  # noqa: E402
from kitchen.briefing import render_briefing  # noqa: E402
from kitchen.cooking import (  # noqa: E402
    CookSession,
    recognize_ingredients,
)
from kitchen.settings import chat_completions_url, models_url  # noqa: E402


def _load_fetch():
    spec = importlib.util.spec_from_file_location(
        "fr_field_failure", ROOT / "scripts/fetch_recipes.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ---------- V1 fetch_recipes 畸形模型输出 ----------

def test_ff1_salvage_non_string_returns_none():
    fr = _load_fetch()
    for dirty in (None, 123, ["{}"], b"{}", {"a": 1}):
        assert fr.salvage(dirty) is None


def test_ff1_pick_texts_skips_dirty_rows_and_keeps_good():
    fr = _load_fetch()
    rows = [None, 5, ["只有一列"], ["菜A", None], ["菜A", 123],
            ["菜A", "切丁下锅加盐"], ["菜A", "鸡腿2个焯3分钟"]]
    assert fr.pick_texts(rows) == {"菜A": "鸡腿2个焯3分钟"}


def test_ff1_structure_rejects_string_steps_and_null_elements(monkeypatch):
    fr = _load_fetch()
    good_text = "西红柿切块下锅翻炒出锅装盘"
    replies = iter([
        json.dumps({"name": "x", "steps": "切块下锅装盘", "mins": 5}),
        json.dumps({"name": "x", "steps": ["西红柿切块", None, "出锅装盘"]}),
        json.dumps({"name": "x", "steps": ["西红柿切块", "下锅翻炒", "出锅装盘"],
                    "mins": float("inf"), "tags": "快手"}, allow_nan=True),
    ])
    monkeypatch.setattr(fr, "ask", lambda *a, **k: next(replies))
    d = fr.structure("x", good_text)
    assert d is not None and d["steps"] == ["西红柿切块", "下锅翻炒", "出锅装盘"]
    assert d["mins"] == 15                    # inf 回落默认，不崩
    assert d["tags"] == ["家常"]              # “快手”不在白名单 → 兜底


def test_ff1_structure_bool_mins_and_valid_string_tag(monkeypatch):
    fr = _load_fetch()
    monkeypatch.setattr(fr, "ask", lambda *a, **k: json.dumps({
        "name": " x ", "steps": ["西红柿切块", "下锅翻炒", "出锅装盘"],
        "mins": True, "tags": "辣"}))
    d = fr.structure("x", "西红柿切块下锅翻炒出锅装盘")
    assert d is not None
    assert d["name"] == "x" and d["mins"] == 15
    assert d["tags"] == ["辣"]                # 单标签字符串不再逐字拆没


def test_ff1_structure_all_invalid_returns_none_after_retries(monkeypatch):
    fr = _load_fetch()
    calls = []
    monkeypatch.setattr(fr, "ask", lambda *a, **k: calls.append(1) or json.dumps(
        {"name": "x", "steps": "西红柿切块下锅翻炒出锅装盘"}))
    assert fr.structure("x", "西红柿切块下锅翻炒出锅装盘") is None
    assert len(calls) == 3                    # 三轮都拒收但不抛异常
    assert fr.structure(None, "text") is None
    assert fr.structure("x", None) is None


# ---------- V2 CookSession 脏时钟 / 字符串步骤号 / 空 sinks ----------

def test_ff2_dirty_clock_values_never_crash_session(monkeypatch):
    dish = {"name": "x", "steps": ["aa", "bb"], "mins": 10,
            "timers": [{"at": 1, "sec": 60}]}
    s = CookSession(dish, {})
    for bad in ("bad", float("nan"), float("inf"), float("-inf"), True):
        s.start(now=bad)
        assert s._t0 is not None and math.isfinite(s._t0)
        assert s.next(now=bad)["voice"].startswith("第1步")
        assert math.isfinite(s.status(now=bad) and s._t0)
        assert s.handle("下一步", now=bad)["voice"]
    # 脏 tick 不猜、不误触发
    s.start(now=1000.0)
    s.next(now=1000.0)
    for bad in ("bad", float("nan"), float("inf")):
        assert s.tick(now=bad) == []
    assert len(s.tick(now=1060.0)) == 1


def test_ff2_numeric_string_clock_still_works():
    dish = {"name": "x", "steps": ["aa", "bb"], "mins": 10,
            "timers": [{"at": 1, "sec": 60}]}
    s = CookSession(dish, {})
    s.start(now="1000")
    assert s._t0 == 1000.0
    s.next(now="1000")
    assert s.tick(now="1059") == []
    assert len(s.tick(now="1060")) == 1


def test_ff2_switch_accepts_string_step_and_rejects_dirty():
    dish = {"name": "x", "steps": ["aa", "bb", "cc"], "mins": 10,
            "timers": [{"at": 2, "sec": 30}]}
    s = CookSession(dish, {})
    s.start(now=1000.0)
    out = s.switch("2", now=1001.0)
    assert out["voice"].startswith("第2步，bb")
    assert "没有第abc步" in s.switch("abc")["voice"]
    assert "没有第True步" in s.switch(True)["voice"]
    assert "没有第999步" in s.switch(999)["voice"]
    # 脏 now 的 switch 也不崩（重做带计时步）
    s.tick(now=1031.0)
    out2 = s.switch(2, now="bad")
    assert out2["voice"].startswith("第2步，bb")


def test_ff2_none_or_bad_sinks_do_not_crash():
    for sinks in (None, [], "voice"):
        s = CookSession({"name": "x", "steps": ["aa", "bb"], "mins": 10}, sinks)
        out = s.start(now=1000.0)
        assert "x" in out["voice"]
        assert s.next(now=1001.0)["voice"].startswith("第1步")
        assert s.handle("重复", now=1002.0)["voice"]


# ---------- V3 坏图/丢图：结构化失败而不是异常穿透 ----------

def test_ff3_vision_missing_and_corrupt_image_return_failure(tmp_path):
    missing = tmp_path / "gone.jpg"
    v = vision.analyze_image(str(missing))
    assert v["normal"] is False and v["confidence"] == "未知"
    assert v["summary"].startswith("判定失败") and v["hazards"] == []

    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"not a real jpeg")
    v2 = vision.analyze_image(str(bad))
    assert v2["normal"] is False and v2["confidence"] == "未知"
    assert v2["summary"].startswith("判定失败")


def test_ff3_recognize_ingredients_bad_photo_is_honest_parse_failure(tmp_path, capsys):
    missing = tmp_path / "gone.jpg"
    out = recognize_ingredients(str(missing), api="http://127.0.0.1:9/v1", model="m")
    assert out["ingredients"] == [] and out["notes"] == "解析失败"

    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"\xff\xd8\xff\xe0broken")
    out2 = recognize_ingredients(str(bad), api="http://127.0.0.1:9/v1", model="m")
    assert out2["ingredients"] == [] and out2["notes"] == "解析失败"
    assert "视觉请求失败" in capsys.readouterr().err


# ---------- V4 配置 URL query/fragment、嵌套展开、profile 空白 ----------

def test_ff4_url_preserves_query_and_fragment():
    assert chat_completions_url("https://api.modelbest.cn/v1?x=1") == \
        "https://api.modelbest.cn/v1/chat/completions?x=1"
    assert models_url("https://api.modelbest.cn/v1?x=1") == \
        "https://api.modelbest.cn/v1/models?x=1"
    assert chat_completions_url(
        "https://api.modelbest.cn/v1/chat/completions?foo=bar") == \
        "https://api.modelbest.cn/v1/chat/completions?foo=bar"
    assert models_url(
        "https://api.modelbest.cn/v1/chat/completions?foo=bar") == \
        "https://api.modelbest.cn/v1/models?foo=bar"
    assert chat_completions_url("https://api.modelbest.cn/v1#frag") == \
        "https://api.modelbest.cn/v1/chat/completions#frag"
    assert models_url("https://gw.example/openai?api-version=2024") == \
        "https://gw.example/openai/v1/models?api-version=2024"
    # 原有口径保持
    assert chat_completions_url("https://api.modelbest.cn/v1/") == \
        "https://api.modelbest.cn/v1/chat/completions"
    assert models_url("") == "/v1/models"


def test_ff4_expand_nested_defaults(monkeypatch):
    monkeypatch.delenv("AA_X", raising=False)
    monkeypatch.delenv("AA_Y", raising=False)
    assert settings._expand("${AA_X:-${AA_Y:-fallback}}") == "fallback"
    monkeypatch.setenv("AA_Y", "y-val")
    assert settings._expand("${AA_X:-${AA_Y:-fallback}}") == "y-val"
    monkeypatch.setenv("AA_X", "x-val")
    assert settings._expand("${AA_X:-${AA_Y:-fallback}}") == "x-val"
    assert settings._expand("prefix-${AA_X}-suffix") == "prefix-x-val-suffix"
    assert settings._expand("${AA_X") == "${AA_X"      # 未闭合原样保留
    assert settings._expand(123) == 123


def test_ff4_load_profile_strips_and_lowercases(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    assert settings.load(" dev ")["profile"] == "dev"
    assert settings.load("DEV")["profile"] == "dev"
    assert settings.load("")["profile"] == "dev"
    assert settings.load(None)["profile"] == "dev"


# ---------- V5 音频兜底：脏采样不崩 ----------

@pytest.mark.parametrize("dirty", [None, 5, "abc", {}, [None], ["a"], [True],
                                  [float("nan")], [float("inf")]])
def test_ff5_audio_dirty_samples_return_empty(dirty):
    assert detect_from_spectrum(dirty) == []


def test_ff5_audio_mixed_dirty_samples_keep_valid_signal():
    # 交变有效样本 → speech；混入 None/坏字符串不得改变结论
    alt = [1.0, -1.0] * 80
    mixed = [None, "bad", *alt, "0.5"]
    assert detect_from_spectrum(alt) == [{"kind": "speech", "confidence": "低"}]
    assert detect_from_spectrum(mixed) == [{"kind": "speech", "confidence": "低"}]
    hum = [0.5] * 80
    assert detect_from_spectrum([None, *hum]) == [{"kind": "hum", "confidence": "低"}]
    assert detect_from_spectrum([0.0] * 80) == []      # 静音仍安静


# ---------- V6 简报 summary 字段形状漂移 ----------

def test_ff6_top_hazards_string_is_not_split_per_char():
    voice, _ = render_briefing({"total": 2, "high": 1, "top_hazards": "明火"},
                               risk="safe")
    assert "明火" in voice and "明、火" not in voice


@pytest.mark.parametrize("bad", [None, 123, {"明火": 1}, [], [None, "   "]])
def test_ff6_dirty_top_hazards_falls_back_to_generic(bad):
    voice, _ = render_briefing({"total": 2, "high": 1, "top_hazards": bad},
                               risk="safe")
    assert "有小状况" in voice


def test_ff6_dirty_counts_and_non_dict_summary_never_crash():
    voice, screen = render_briefing(
        {"total": "3", "high": "1", "top_hazards": ["明火"]}, risk="safe")
    assert "巡检3次" in voice and "有1次需要留意" in voice
    assert "巡检 3 次" in screen and "高置信留意 1 次" in screen

    voice2, _ = render_briefing(
        {"total": float("nan"), "high": float("inf"), "top_hazards": None},
        risk="safe")
    assert "还没有巡检记录" in voice2

    for bad_summary in (None, [], "x", 5, {}):
        v, _ = render_briefing(bad_summary, risk="safe")
        assert "还没有巡检记录" in v
    v_unknown, _ = render_briefing(
        {"total": "2", "high": "1", "top_hazards": None}, risk="unknown")
    assert "当前状态未知" in v_unknown and "有小状况" in v_unknown


def test_ff6_warn_path_with_dirty_summary_still_reports_warn():
    v, s = render_briefing({"total": 2, "high": 1, "top_hazards": None},
                           risk="warn")
    assert "当前有预警" in v and "有小状况" in v and "一切正常" not in v
    assert s.splitlines()[-1] == "状态：warn"