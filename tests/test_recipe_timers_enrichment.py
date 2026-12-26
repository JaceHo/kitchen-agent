"""菜谱 timers 补齐回归（2026-12-26）：只从步骤中明确的单一确定时长生成。"""
from __future__ import annotations

import json
from pathlib import Path

from scripts import enrich_recipe_timers as ert

ROOT = Path(__file__).resolve().parent.parent
RECIPES = json.loads((ROOT / "kitchen/recipes.json").read_text(encoding="utf-8"))["recipes"]


def test_timers_enrichment_is_idempotent():
    assert ert.plan(RECIPES) == []


def test_majority_of_recipes_have_timers_and_examples_are_correct():
    with_timers = [r for r in RECIPES if r.get("timers")]
    assert len(with_timers) >= 149
    by_name = {r["name"]: r for r in RECIPES}
    assert by_name["可乐排骨"]["timers"] == [{"at": 4, "sec": 1500}]
    assert by_name["冬瓜排骨汤"]["timers"] == [
        {"at": 2, "sec": 1800}, {"at": 3, "sec": 600}]
    assert by_name["青椒塞肉"]["timers"] == [{"at": 5, "sec": 480}]
    assert by_name["清炖羊肉萝卜汤"]["timers"] == [{"at": 4, "sec": 3600}]
    # 「3-5 分钟」这类区间不生成定时器
    for r in RECIPES:
        for t in r.get("timers") or []:
            assert 1 <= t["at"] <= len(r["steps"]), (r["name"], t)
            assert t["sec"] > 0, (r["name"], t)
        ats = [t["at"] for t in r.get("timers") or []]
        assert len(ats) == len(set(ats)), r["name"]
