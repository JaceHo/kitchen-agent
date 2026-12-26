"""菜谱步骤可执行性与器具话术回归（legacy / 料理机来源修整）。"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECIPES = json.loads((ROOT / "kitchen" / "recipes.json").read_text())["recipes"]
BY_NAME = {r["name"]: r for r in RECIPES}

APPLIANCE_RE = re.compile(r"主锅|速度\s*\d|反转小勺|Varoma|美善品|小美|量杯盖|蒸锅组")
EXACT_META_STEPS = {"浇汁", "起锅", "出锅", "装盘", "盛盘", "盛盘享用", "装盘享用"}


def test_no_appliance_specific_steps_remain():
    hits = [
        (r["name"], i, s)
        for r in RECIPES
        for i, s in enumerate(r["steps"], 1)
        if APPLIANCE_RE.search(s)
    ]
    assert hits == [], f"料理机专属话术残留: {hits[:5]}"


def test_no_emoji_in_steps():
    hits = [(r["name"], s) for r in RECIPES for s in r["steps"] if "🍤" in s]
    assert hits == []


def test_howtocook_has_no_dangling_meta_step():
    hits = [
        (r["name"], i, s)
        for r in RECIPES
        if r.get("_src") == "howtocook"
        for i, s in enumerate(r["steps"], 1)
        if s.strip().rstrip("。！!") in EXACT_META_STEPS
    ]
    assert hits == [], f"HowToCook 末尾孤立元步骤: {hits}"


def test_dangling_tail_steps_merged_into_previous():
    for name, tail in [("油焖大虾", "浇汁"), ("红烧鱼", "起锅")]:
        last = BY_NAME[name]["steps"][-1]
        assert last.endswith(tail)
        assert len(last) > 10 and "；" in last


def test_legacy_appliance_recipes_rewritten_for_stovetop():
    shrimp = BY_NAME["芦笋炒虾仁"]
    assert len(shrimp["steps"]) == 5
    assert shrimp["mins"] == 15
    assert [(t["at"], t["sec"]) for t in shrimp["timers"]] == [(3, 120), (4, 120)]

    squid = BY_NAME["辣炒鱿鱼"]
    assert len(squid["steps"]) == 7
    assert "盛盘，撒上香菜即可" in squid["steps"][-1]

    feet = BY_NAME["酸辣鸡爪"]
    assert len(feet["steps"]) == 6
    assert "小米辣" not in feet["steps"][0]
    assert [(t["at"], t["sec"]) for t in feet["timers"]] == [(5, 900), (6, 900)]
    assert feet["timers"][-1]["at"] == len(feet["steps"])


def test_mutton_timer_step_declares_duration():
    r = BY_NAME["羊肉炖萝卜"]
    assert "3 分钟" in r["steps"][5]
    assert {"at": 6, "sec": 180} in r["timers"]
    assert r["steps"][6].startswith("关火")


def test_wood_ear_total_minutes_cover_soaking_step():
    r = BY_NAME["凉拌木耳"]
    assert r["mins"] == 55
    assert "45 分钟" in r["steps"][0]