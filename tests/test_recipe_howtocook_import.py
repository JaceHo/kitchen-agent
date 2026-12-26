"""HowToCook 主更新源导入后的数据契约（2026-12-26）。

锁定三件事：
1. 32 道已升级菜谱带统一、可追溯的 HowToCook 来源字段（Unlicense）；
2. 其余无来源菜谱诚实标 legacy-unknown，不再有空的来源标签；
3. 升级后的步骤满足板端 2.4" 窄栏可读上限，并保留至少一处用量与时间/火候。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.validate_recipes import check

ROOT = Path(__file__).resolve().parent.parent
RECIPES = json.loads((ROOT / "kitchen/recipes.json").read_text(encoding="utf-8"))["recipes"]

_QTY_RE = re.compile(r"\d|[一二两半三五七八九十]+(?:克|毫升|勺|个|片|块|段|根|只|瓣|碗|杯)")
_TIME_RE = re.compile(
    r"\d+\s*(?:分钟|小时|秒)|大火|中火|小火|文火|五成热|六成热|七成热|八成热|焯水|烧开|煮开"
)
_MAX_STEP_CHARS = 90  # fit_reading_layout 在 208×180 窄栏 0.68 档约 13 字/行 × 7 行


def test_every_recipe_has_explicit_source_tag():
    assert len(RECIPES) == 163
    for r in RECIPES:
        assert r.get("_src") or r.get("source"), f"{r['name']} 缺来源标签"


def test_howtocook_upgrades_have_traceable_unlicense_source():
    upgraded = [r for r in RECIPES if r.get("_src") == "howtocook"]
    assert len(upgraded) == 32
    for r in upgraded:
        assert r["source"].startswith(
            "https://github.com/Anduin2017/HowToCook/blob/master/dishes/"
        ), r["name"]
        assert r.get("source_type") == "open-unlicense"
        assert r.get("license") == "Unlicense"
        assert not check(r), (r["name"], check(r))
        assert any(_QTY_RE.search(s) for s in r["steps"]), f"{r['name']} 无明确用量"
        assert any(_TIME_RE.search(s) for s in r["steps"]), f"{r['name']} 无时间/火候"


def test_howtocook_steps_fit_board_narrow_rail():
    for r in RECIPES:
        if r.get("_src") != "howtocook":
            continue
        longest = max(len(s) for s in r["steps"])
        assert longest <= _MAX_STEP_CHARS, (r["name"], longest)


def test_alias_and_ingredient_patch_semantics():
    by_name = {r["name"]: r for r in RECIPES}
    # 别名菜保留本库菜名，另记上游原名
    assert by_name["炒馍花"]["source_title"] == "炒馍"
    assert by_name["香葱煎豆腐"]["source_title"] == "葱煎豆腐"
    assert by_name["红烧肉"]["source_title"] == "湖南家常红烧肉"
    # HowToCook 明确使用且池内存在的食材，同步进 needs/extra_needs
    assert "五花肉" in by_name["手撕包菜"]["needs"]
    assert "蒜苗" in by_name["手撕包菜"]["extra_needs"]
    assert {"西红柿", "洋葱", "鸡蛋", "青椒"} <= set(by_name["红烧茄子"]["needs"])
    assert "面粉" in by_name["红烧茄子"]["extra_needs"]
    assert "金针菇" in by_name["上汤娃娃菜"]["needs"]
    assert "洋葱" in by_name["白灼虾"]["needs"]
    assert "胡萝卜" in by_name["鱼香肉丝"]["needs"]
    assert "胡萝卜" in by_name["玉米排骨汤"]["needs"]


def test_legacy_unknown_recipes_do_not_fake_a_source_url():
    legacy = [r for r in RECIPES if r.get("_src") == "legacy-unknown"]
    assert len(legacy) == 24
    for r in legacy:
        assert not r.get("source"), f"{r['name']} 不应伪造 source"
        assert not check(r), (r["name"], check(r))