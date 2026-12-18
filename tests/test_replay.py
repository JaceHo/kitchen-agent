#!/usr/bin/env python3
"""回放器单测：分级重放 + 哈希链复核。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitchen.events import Event, append_event, verify_chain
from kitchen.replay import replay


def _log(tmp_path):
    p = tmp_path / "events.jsonl"
    cases = [
        ("vision", "kitchen", "明火离人", 0.9),   # high
        ("voice", "kitchen", "水龙头未关", 0.6),  # mid
        ("sensor", "living", "", 0.2),            # low
    ]
    for src, pos, hz, sc in cases:
        append_event(p, Event(ts=time.time(), source=src, position=pos,
                              scene="测试", hazard=hz, score=sc))
    return p


def test_replay_rows_and_tiers(tmp_path):
    rows = replay(_log(tmp_path), verbose=False)
    assert len(rows) == 3
    assert rows[0]["tier"] == "high" and "push" in rows[0]["executed"]
    assert rows[1]["tier"] == "mid" and "manual_confirm" in rows[1]["executed"]
    assert rows[2]["tier"] == "low" and rows[2]["executed"] == ["log_only"]


def test_replay_reports_chain_ok(tmp_path):
    p = _log(tmp_path)
    assert verify_chain(p)["ok"] is True
    rows = replay(p, verbose=False)  # 不抛异常即通过（断链会打印 BROKEN）
    assert len(rows) == 3
