"""第十九轮 dev 刁钻测试（Y1–Y6）：证据链续写、dry-run 静默与脏边界。

Y1 系统时序：事件日志最后一条 hash 为 null/数字/列表（OTA/坏盘）时，
   append_event 不能 TypeError 卡死整条采集链，按空链续写并由复核报告断点
Y2 用户旅程/评审：replay(sinks={}) 表示「本次回放不发任何动作」，旧实现
   `sinks or DEFAULT_SINKS` 把空 dict 当缺省 → 仍打印三条告警
Y3 厨房时序/预筛：NaN/Inf 帧指纹或 NaN 阈值让 should_analyze 恒 False →
   永久跳过分析、降本变漏检；未知/非有限必须分析
Y4 厨房状态机：update_state 遇 stove_hot=None/"high"/NaN 不能崩；字符串
   person_present="false" 旧实现按真值当「有人在」→ 离家明火判 safe
Y5 场景/相机配置：max_image_side 误填 "0"/负数 → 整帧压成 1×1 像素；"abc"
   直接 ValueError 崩；非法值回落安全默认 800
Y6 场景/巡检摘要：弱模型/适配层把 hazards 写成字符串「油锅干烧」，旧实现
   按可迭代逐字拆 → 事件隐患只剩「油」、摘要「灶台油。」
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.camera import prepare_frame  # noqa: E402
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol, summarize  # noqa: E402
from kitchen.prefilter import should_analyze  # noqa: E402
from kitchen.replay import replay  # noqa: E402
from kitchen.state import KitchenState, risk_level, update_state  # noqa: E402


# ---------- Y1 脏 prev_hash 仍能续写证据链 ----------

@pytest.mark.parametrize("dirty_hash", [None, 123, ["x"], {"a": 1}])
def test_y1_append_event_survives_non_string_prev_hash(tmp_path, dirty_hash):
    p = tmp_path / "events.jsonl"
    first = {"ts": 1.0, "source": "patrol", "position": "kitchen",
             "scene": "旧事件", "hash": dirty_hash}
    p.write_text(json.dumps(first, ensure_ascii=False) + "\n", encoding="utf-8")
    h = append_event(p, Event(ts=2.0, source="patrol", position="kitchen",
                              scene="新事件", hazard="油锅冒烟"))
    assert isinstance(h, str) and len(h) == 64
    events = read_events(p)
    assert len(events) == 2
    assert events[1]["scene"] == "新事件" and events[1]["prev_hash"] == ""
    assert events[1]["hash"] == h
    # 新事件自身可复核，断点精确落在第一条脏行
    chain = verify_chain(p)
    assert chain["ok"] is False and chain["broken_at"] == 1


def test_y1_normal_chain_still_links(tmp_path):
    p = tmp_path / "events.jsonl"
    h1 = append_event(p, Event(ts=1.0, source="patrol", position="kitchen", scene="一"))
    h2 = append_event(p, Event(ts=2.0, source="patrol", position="kitchen", scene="二"))
    assert h1 != h2 and verify_chain(p) == {"ok": True, "count": 2, "broken_at": None}


# ---------- Y2 replay 显式空 sinks 不得走默认控制台动作 ----------

def test_y2_replay_empty_sinks_executes_nothing_and_prints_nothing(tmp_path, capsys):
    p = tmp_path / "events.jsonl"
    append_event(p, Event(ts=1.0, source="patrol", position="kitchen",
                          scene="x", hazard="明火", confidence="高", score=0.9))
    rows = replay(p, sinks={}, verbose=False)
    assert rows[0]["planned"] == ["screen_alert", "voice_callout", "push"]
    assert rows[0]["executed"] == []
    assert capsys.readouterr().out == ""          # 旧实现会打印三条 <screen_alert> 等


def test_y2_replay_explicit_sinks_still_run(tmp_path):
    p = tmp_path / "events.jsonl"
    append_event(p, Event(ts=1.0, source="patrol", position="kitchen",
                          scene="x", hazard="明火", score=0.9))
    got = []
    rows = replay(p, sinks={"push": got.append}, verbose=False)
    assert rows[0]["executed"] == ["push"] and len(got) == 1


# ---------- Y3 预筛 NaN/Inf 必须分析 ----------

@pytest.mark.parametrize("prev,cur,th", [
    (float("nan"), 0.5, 0.08),
    (0.5, float("nan"), 0.08),
    (float("nan"), float("nan"), 0.08),
    (float("inf"), float("inf"), 0.08),
    ("nan", 0.5, 0.08),
    ("abc", 0.5, 0.08),
    (0.5, 0.5, float("nan")),
    (0.5, 0.5, -1),
])
def test_y3_nonfinite_or_dirty_signature_analyzes(prev, cur, th):
    assert should_analyze(prev, cur, th) is True
    assert should_analyze(prev, cur, threshold=th) is True


def test_y3_normal_static_still_skips():
    assert should_analyze(0.5, 0.52) is False
    assert should_analyze(0.5, 0.75) is True


# ---------- Y4 状态机脏 stove_hot / person_present ----------

@pytest.mark.parametrize("dirty_hot", [None, "high", float("nan"), [], {}])
def test_y4_dirty_hot_preserves_previous_heat(dirty_hot):
    st = KitchenState(mode="away", stove_hot=0.8, person_present=False,
                      person_absent_since=0.0, away_since=0.0, updated_ts=1000.0)
    out = update_state(st, dirty_hot, "false", ts=1000.0, mode="away")
    assert out.stove_hot == pytest.approx(0.8)
    assert out.person_present is False
    assert risk_level(out, ts=1000.0) == "danger"   # 旧实现 None/"high" 直接崩


def test_y4_hot_string_parses_and_inf_caps():
    st = KitchenState(updated_ts=1000.0, stove_hot=0.2)
    assert update_state(st, "0.9", True, ts=1000.0).stove_hot == pytest.approx(0.9)
    assert update_state(st, float("inf"), True, ts=1000.0).stove_hot == 1.0


@pytest.mark.parametrize("raw,expected", [
    ("false", False), ("否", False), ("不在", False), ("0", False), (None, False),
    ("true", True), ("是", True), ("1", True), (1, True), (True, True),
])
def test_y4_person_present_dirty_never_fakes_safe(raw, expected):
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      person_absent_since=0.0, away_since=0.0, updated_ts=1000.0)
    out = update_state(st, 0.9, raw, ts=1000.0, mode="away")
    assert out.person_present is expected
    assert risk_level(out, ts=1000.0) == ("safe" if expected else "danger")


# ---------- Y5 camera 非法 max_image_side ----------

@pytest.mark.parametrize("bad_side", [-5, "0", "abc", 0.5])
def test_y5_invalid_max_side_falls_back_to_safe_default(tmp_path, bad_side):
    src = tmp_path / "big.png"
    Image.new("RGB", (1600, 800), "white").save(src)
    out = prepare_frame(src, max_side=bad_side, cache_dir=tmp_path / "cache")
    with Image.open(out) as im:
        assert max(im.size) <= 800
        assert min(im.size) > 1          # 旧实现会得到 1×1 或直接 ValueError
    assert max(Image.open(out).size) == 800


def test_y5_valid_override_still_honored(tmp_path):
    src = tmp_path / "big.png"
    Image.new("RGB", (1600, 800), "white").save(src)
    out = prepare_frame(src, max_side=400, cache_dir=tmp_path / "cache")
    with Image.open(out) as im:
        assert im.size == (400, 200)


# ---------- Y6 patrol hazards 字符串不能逐字拆 ----------

def test_y6_summarize_string_hazard_keeps_whole_phrase():
    s = summarize([{"target_label": "灶台", "normal": False, "hazards": "油锅干烧"}])
    assert s == "巡检发现 1 处需要留意：灶台油锅干烧。"


@pytest.mark.parametrize("hazards,expect_score", [
    ("油锅干烧", 0),
    ({"item": "油锅干烧", "confidence": "高", "score": 0.9}, 0.9),
])
def test_y6_patrol_string_or_dict_hazard_not_split(tmp_path, hazards, expect_score):
    p = tmp_path / "ev.jsonl"
    v = {"scene": "灶台", "normal": False, "hazards": hazards, "appliances": []}
    rep = patrol(lambda t: "f", lambda f: dict(v), {},
                 log_path=str(p), targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == ["灶台"]
    assert "油锅干烧" in rep["summary"] and "灶台油。" not in rep["summary"]
    ev = read_events(p)[0]
    assert ev["hazard"] == "油锅干烧"
    assert ev["score"] == expect_score
