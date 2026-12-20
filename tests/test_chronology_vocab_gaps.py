#!/usr/bin/env python3
"""时序 · 词汇漂移 · 配置最小化刁钻测试（CH1–CH6），dev mode。

CH1 厨房模式词归一："AWAY"/" away "/"离家" 旧实现未清 ack 窗、按 home 60s 宽限
CH2 系统时序回拨：延迟旧帧把 updated_ts 拨回过去，灶温被重复衰减到假 safe
CH3 模型状态词漂移：state="on"/"加热中" 旧实现 0 分判低置信，音频 kind 大小写
CH4 用户时序：时钟回拨后 ASR 防抖把之后所有「下一步」当成复读吞掉
CH5 点位配置最小化：扩展位只写 id 或只写 label，patrol 在 target["label"] KeyError
CH6 菜谱守门：steps 内层 null/数字/字典被 str(s) 包装放行，mins=Infinity OverflowError
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import patrol as patrol_mod  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.state import (AWAY_RETURN_GRACE_SEC, KitchenState,  # noqa: E402
                           risk_level, update_state)

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


def _load_validate():
    spec = importlib.util.spec_from_file_location(
        "validate_recipes_ch", ROOT / "scripts/validate_recipes.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ---------- CH1 模式输入归一 ----------

def test_ch1_uppercase_away_clears_ack_and_uses_away_grace():
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      person_absent_since=1000.0, updated_ts=1000.0,
                      acked_until=1050.0)
    out = update_state(st, 0.9, False, ts=1001.0, mode="AWAY")
    assert out.mode == "away"
    assert out.acked_until == 0.0            # 出门必须立即作废旧确认窗
    assert out.away_since == 1001.0
    assert risk_level(out, ts=1010.0) == "warn"
    assert risk_level(out, ts=1001.0 + AWAY_RETURN_GRACE_SEC + 1) == "danger"


@pytest.mark.parametrize("raw,expected", [
    ("away", "away"), (" AWAY ", "away"), ("Away\t", "away"),
    ("离家", "away"), ("出门", "away"), ("外出", "away"),
    (" home ", "home"), ("HOME", "home"), ("在家", "home"), ("回家", "home"),
])
def test_ch1_mode_aliases_switch_cleanly(raw, expected):
    base = KitchenState(mode="home" if expected == "away" else "away",
                        stove_hot=0.9, person_present=False,
                        away_since=1000.0, updated_ts=1000.0)
    out = update_state(base, 0.9, False, ts=1001.0, mode=raw)
    assert out.mode == expected
    if expected == "away":
        assert out.away_since == 1001.0
    else:
        assert out.away_since is None


@pytest.mark.parametrize("bad", ["vacation", "awya", "", "离家了", 123, [], {}])
def test_ch1_invalid_mode_does_not_corrupt_current_mode(bad):
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      updated_ts=1000.0)
    out = update_state(st, 0.9, False, ts=1001.0, mode=bad)
    assert out.mode == "home"
    assert risk_level(out, ts=1001.0) in ("safe", "warn", "danger")


def test_ch1_direct_state_with_padded_away_uses_away_grace():
    st = KitchenState(mode=" away ", stove_hot=0.9, person_present=False,
                      away_since=1000.0, updated_ts=1000.0)
    assert risk_level(st, ts=1031.0) == "danger"   # 旧实现走 home 宽限仍 warn


# ---------- CH2 延迟/乱序旧时间戳不得拨回衰减锚点 ----------

def test_ch2_stale_frame_does_not_rewind_decay_anchor():
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000.0, updated_ts=1000.0)
    cur = update_state(st, 0.9, False, ts=1010.0)
    stale = update_state(cur, 0.9, False, ts=500.0)   # 迟到旧帧
    assert stale.updated_ts == 1010.0                 # 旧实现被拨回 500
    assert risk_level(stale, ts=1101.0) == "danger"   # 旧实现热度假降到 safe
    assert stale.evolved(1101.0).stove_hot > 0.5


def test_ch2_clock_real_advance_still_decays_after_stale_frame():
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000.0, updated_ts=1000.0)
    cur = update_state(st, 0.9, False, ts=1010.0)
    for old in (500.0, 100.0, -50.0):
        cur = update_state(cur, -1, False, ts=old)    # 连续乱序旧帧
        assert cur.updated_ts == 1010.0
    later = update_state(cur, -1, False, ts=1070.0)
    assert later.updated_ts == 1070.0
    assert later.stove_hot == pytest.approx(0.9 - 0.04, abs=0.002)


# ---------- CH3 模型状态词漂移 + none 大小写 + 音频 kind ----------

@pytest.mark.parametrize("raw_state,want", [
    ("on", "running"), ("ON", "running"), (" heating ", "running"),
    ("加热中", "running"), ("开", "running"),
    ("warm", "warm"), ("HOT", "warm"), ("余温", "warm"),
    ("关", "off"), ("CLOSED", "off"), ("熄火", "off"),
    ("unknown", "unknown"), ("???", "unknown"), (None, "unknown"),
    ([], "unknown"), (5, "unknown"),
])
def test_ch3_state_aliases_and_unknown_are_conservative(raw_state, want):
    fused = fuse([{"appliance": "燃气灶", "state": raw_state,
                   "confidence": "高"}], [])
    assert fused["states"]["燃气灶"]["state"] == want
    hot, _ = to_state_inputs(fused, False)
    if want == "running":
        assert fused["hot"] == pytest.approx(0.95) and fused["cooking"] is True
        assert hot == pytest.approx(0.95)
    elif want == "warm":
        assert fused["hot"] == pytest.approx(0.70)
    elif want == "off":
        assert fused["hot"] == 0.0 and hot == 0.0
    else:
        assert fused["confidence"] == "unknown" and hot == -1.0


def test_ch3_unknown_state_does_not_false_safe_patrol():
    fused = fuse([{"appliance": "燃气灶", "state": "weird",
                   "confidence": "高"}], [])
    assert fused["confidence"] == "unknown"
    assert to_state_inputs(fused, False)[0] == -1.0


@pytest.mark.parametrize("name", ["None", " none ", "NONE"])
def test_ch3_none_appliance_name_case_insensitive(name):
    fused = fuse([{"appliance": name, "state": "running",
                   "confidence": "高"}], [])
    assert fused["states"] == {} and fused["confidence"] == "unknown"


def test_ch3_audio_kind_case_and_whitespace_normalized():
    fused = fuse([], [{"kind": " Sizzle ", "confidence": "HIGH"},
                      {"kind": "WHISTLE", "confidence": "中"}])
    kinds = [h["kind"] for h in fused["heard"]]
    assert kinds == ["sizzle", "whistle"]
    assert fused["cooking"] is True
    assert fused["heard"][0]["confidence"] == "高"


# ---------- CH4 时钟回拨后 ASR 防抖不得吞后续真指令 ----------

def test_ch4_clock_rollback_does_not_swallow_next_commands():
    s = CookSession({"name": "快菜", "steps": ["一", "二", "三"], "mins": 3},
                    SINKS)
    s.start(now=1000.0)
    a = s.handle("下一步", now=1000.0)
    assert "第1步" in a["voice"] and s.idx == 1
    b = s.handle("下一步", now=999.0)        # NTP 回拨/乱序时间戳
    assert b.get("deduped") is not True and "第2步" in b["voice"]
    assert s.idx == 2
    dup = s.handle("下一步", now=999.2)      # 回拨后同一新时间线内仍防抖
    assert dup.get("deduped") is True and s.idx == 2
    c = s.handle("下一步", now=1001.0)
    assert "第3步" in c["voice"] and s.idx == 3


# ---------- CH5 点位只写 id / 只写 label / 脏值 / 非 dict ----------

def _stove_person_analyzer(frame):
    if frame == "stove":
        return {"scene": "厨房",
                "appliances": [{"name": "燃气灶", "state": "running",
                                "confidence": "高"}],
                "hazards": [], "normal": True, "confidence": "高"}
    return {"scene": "厨房", "person_present": False, "appliances": [],
            "hazards": [], "normal": True, "confidence": "高"}


def test_ch5_id_only_targets_run_state_machine_and_alert():
    now = time.time()
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=now - 120, updated_ts=now)
    targets = [{"id": "stove"}, {"id": "person"}]
    rep = patrol_mod.patrol(lambda t: t["id"], _stove_person_analyzer, SINKS,
                            targets=targets, state=state, mode="away")
    assert rep["points"] == 2
    assert [d["target_label"] for d in rep["detail"]] == ["stove", "person"]
    assert rep["risk"] == "danger"
    assert "一切正常" not in rep["summary"] and "danger" in rep["summary"]


def test_ch5_label_only_targets_do_not_crash():
    targets = [{"label": "灶台"}, {"label": "人在场"}]
    rep = patrol_mod.patrol(
        lambda t: t["label"], lambda f: {"scene": "k", "hazards": [],
                                         "normal": True, "confidence": "高"},
        SINKS, targets=targets)
    assert rep["points"] == 2
    assert [d["target_label"] for d in rep["detail"]] == ["灶台", "人在场"]
    assert all(d["target_id"] == "" for d in rep["detail"])


def test_ch5_dirty_or_non_dict_target_still_reports():
    targets = [{"id": None, "label": ["坏"]}, "探头A"]
    rep = patrol_mod.patrol(
        lambda t: "f.jpg", lambda f: {"scene": "k", "hazards": [],
                                      "normal": True, "confidence": "高"},
        SINKS, targets=targets)
    assert rep["points"] == 2
    assert [d["target_label"] for d in rep["detail"]] == ["未命名点位", "探头A"]


def test_ch5_missing_label_failure_event_uses_fallback_label():
    def boom(t):
        raise RuntimeError("cam offline")
    rep = patrol_mod.patrol(boom, lambda f: {}, SINKS,
                            targets=[{"id": "stove"}])
    assert rep["points"] == 1
    d = rep["detail"][0]
    assert d["target_label"] == "stove"
    assert "采集/判定失败" in d["summary"]
    assert "需要留意" in rep["summary"]


# ---------- CH6 守门人 steps 内层类型 + mins Infinity ----------

def _good_recipe():
    return {"name": "候选好菜", "needs": ["鸡蛋"],
            "steps": ["打散鸡蛋", "热锅倒油", "翻炒出锅"],
            "mins": 5, "tags": ["家常"]}


@pytest.mark.parametrize("bad_step", [None, 123, 4.5, True, {"item": "x"},
                                      ["切菜"], " ", "x"])
def test_ch6_check_rejects_non_string_or_too_short_steps(bad_step):
    vr = _load_validate()
    r = {**_good_recipe(), "steps": ["打散鸡蛋", bad_step, "翻炒出锅"]}
    assert vr.check(r) == "bad_steps"


@pytest.mark.parametrize("bad_mins", [float("inf"), float("-inf"), float("nan"),
                                      True, False, {}, [], "abc", 2, 181])
def test_ch6_check_rejects_dirty_mins_without_crashing(bad_mins):
    vr = _load_validate()
    assert vr.check({**_good_recipe(), "mins": bad_mins}) == "bad_mins"


def test_ch6_check_still_accepts_good_recipe():
    vr = _load_validate()
    assert vr.check(_good_recipe()) == ""
    assert all(vr.check(x) == "" for x in vr.load_recipes())


def test_ch6_main_rejects_bad_steps_and_inf_mins_keeps_good(tmp_path,
                                                            monkeypatch,
                                                            capsys):
    vr = _load_validate()
    cand = tmp_path / "cands.jsonl"
    good = _good_recipe()
    dirty_steps = {**_good_recipe(), "name": "脏步骤菜",
                   "steps": ["打散鸡蛋", None, "翻炒出锅"]}
    inf_mins = {**_good_recipe(), "name": "无限时长菜", "mins": float("inf")}
    lines = [json.dumps(x, ensure_ascii=False) for x in
             (good, dirty_steps, inf_mins)]
    lines.append('{"name":"手写Inf","needs":["鸡蛋"],"steps":["打散鸡蛋",'
                 '"热锅倒油","翻炒出锅"],"mins":Infinity,"tags":["家常"]}')
    cand.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv",
                        ["validate_recipes.py", "--candidates", str(cand)])
    rc = vr.main()
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["candidates_seen"] == 4
    assert report["merged_total"] == report["existing"] + 1
    whys = [r["why"] for r in report["rejected"]]
    assert whys.count("bad_steps") == 1
    assert whys.count("bad_mins") == 2