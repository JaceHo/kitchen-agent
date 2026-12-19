"""第十轮·Z 系列（2026-12-19）：再扫零覆盖与坏数据分支，dev mode。

Z1 settings.require：必填缺失 SystemExit、指定 profile_name 口径
Z2 _event_hash：同内容同哈希、payload 与字段顺序无关、hash/prev_hash 不入正文
Z3 parse_verdict：空/无JSON/坏JSON/hazards 字符串/未知置信 全部有定义行为
Z4 replay：空日志空放、默认 console sinks、分级动作真实执行
Z5 to_state_inputs：unknown 不进状态机（-1 保持旧值）
Z6 read_events：半行崩溃残留跳过而非拖垮每日简报
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.events import Event, _event_hash, append_event, read_events  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.vision import parse_verdict  # noqa: E402


# ---------- Z1 settings.require ----------

def test_z1_require_missing_raises(monkeypatch):
    from kitchen import settings
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    with pytest.raises(SystemExit) as ei:
        settings.require("model.no_such_key")
    assert "缺少必填配置" in str(ei.value)


def test_z1_require_present_returns():
    from kitchen import settings
    assert settings.require("model.model").endswith(".gguf")


# ---------- Z2 event hash ----------

def test_z2_hash_deterministic_and_order_free():
    a = Event(ts=1.0, source="s", position="k", scene="sc", hazard="h",
              verdict={"x": 1, "y": 2})
    b = Event(ts=1.0, source="s", position="k", scene="sc", hazard="h",
              verdict={"y": 2, "x": 1})
    assert _event_hash("", a) == _event_hash("", b)       # payload sort_keys
    a.verdict = {"x": 2}
    assert _event_hash("", a) != _event_hash("", b)       # 内容敏感


def test_z2_payload_excludes_chain_fields():
    e = Event(ts=1.0, source="s", position="k", scene="a")
    e.hash = "claim"; e.prev_hash = "prev"
    body = json.loads(e.payload())
    assert "hash" not in body and "prev_hash" not in body


# ---------- Z3 parse_verdict ----------

@pytest.mark.parametrize("text,want_summary", [
    ("", "解析失败"), ("我看了一眼", "解析失败"), ('{"a": }', "JSON 损坏"),
])
def test_z3_parse_failures_are_typed(text, want_summary):
    v = parse_verdict(text)
    assert v["normal"] is False and v["summary"] == want_summary
    assert v["hazards"] == []


def test_z3_non_list_hazards_do_not_crash():
    v = parse_verdict('{"scene":"k","hazards":"x"}')
    assert v["hazards"] == []                               # 探针 Z3 修：曾经 AttributeError


def test_z3_unknown_confidence_scores_zero():
    v = parse_verdict('{"hazards":[{"item":"干烧","confidence":"极高"}]}')
    assert v["hazards"][0]["score"] == 0.0                  # 未知置信保守归零
    v2 = parse_verdict('{"hazards":[{"item":"干烧","confidence":"高"}]}')
    assert v2["hazards"][0]["score"] == 0.9


# ---------- Z4 replay ----------

def test_z4_replay_empty_and_default_sinks(tmp_path):
    from kitchen.replay import replay
    empty = tmp_path / "e.jsonl"; empty.write_text("")
    assert replay(str(empty)) == []
    log = tmp_path / "r.jsonl"
    append_event(log, Event(ts=1.0, source="p", position="k", scene="s",
                            hazard="干烧", confidence="高", score=0.9))
    out = replay(str(log))                                  # sinks=None 走 console
    assert len(out) == 1
    assert "screen_alert" in out[0]["executed"]         # 真执行了动作


# ---------- Z5 unknown 不进状态机 ----------

def test_z5_unknown_keeps_old_value():
    no_evidence = fuse([], [])                              # 既无视觉也无音频
    assert no_evidence["confidence"] == "unknown"
    hot, present = to_state_inputs(no_evidence, person_present=True)
    assert hot == -1.0                                      # -1 = 调用方保持旧值
    assert present is True
    stale = fuse([{"appliance": "燃气灶", "state": "unknown"}], [])
    assert to_state_inputs(stale, False)[0] == -1.0


# ---------- Z6 read_events tolerates bad line ----------

def test_z6_read_events_skips_broken_line(tmp_path):
    log = tmp_path / "mixed.jsonl"
    good = Event(ts=1.0, source="s", position="k", scene="a", hazard="好")
    append_event(log, good)
    with open(log, "a") as f:
        f.write('{"half": "crash residue"\n')              # 半行残留
    evs = read_events(log)                                  # 不能抛
    assert [e["hazard"] for e in evs] == ["好"]
    from kitchen.briefing import daily_summary             # 下游简报同样不崩
    assert daily_summary(str(log))["total"] == 1
