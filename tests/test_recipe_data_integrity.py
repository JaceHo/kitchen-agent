#!/usr/bin/env python3
"""菜谱数据真值/主料/步骤质量闸（一次性堵住同类数据腐坏与推荐隐藏主料）。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import cooking  # noqa: E402


def _validator():
    spec = importlib.util.spec_from_file_location(
        "validate_recipes", ROOT / "scripts/validate_recipes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_all_recipes_pass_strict_truth_and_step_quality_gate():
    vr = _validator()
    rs = cooking.load_recipes()
    assert len(rs) == 163
    for r in rs:
        err = vr.check(r)
        assert err == "", (r["name"], err)
        assert cooking.recipe_needs(r), r["name"]
        for ing in cooking.recipe_needs(r):
            assert cooking.recipe_has_ingredient_evidence(r, ing), (r["name"], ing)
        assert cooking.recipe_headline_ingredients(r), (
            f"{r['name']} 缺少主料/菜名可识别的主食材")


def test_problem_recipes_are_complete_not_truncated_or_shopping_list():
    by = {r["name"]: r for r in cooking.load_recipes()}
    bad_markers = ("购买", "使用女生红糖", "食材集合", "大概有两个小时", "另起锅炒面粉")
    for name in ("麻辣豆腐", "酒酿蛋", "凉拌苦菊", "白灼菜心", "排骨豆角焖面",
                 "羊肉炖萝卜", "蒜蓉金针菇", "蒜蓉粉丝娃娃菜", "辣炒年糕",
                 "炒蒜苗", "炒牛肉", "炖蛋", "焖牛腩", "焖鸡", "煎鱼",
                 "爆炒牛肉", "青椒塞肉", "醋溜白菜", "冰糖雪梨", "紫菜蛋花汤"):
        r = by[name]
        joined = " ".join(r["steps"])
        assert 3 <= len(r["steps"]) <= 8, (name, len(r["steps"]))
        assert not any(m in joined for m in bad_markers), (name, joined)
        # 最后一步必须能收尾（含完成/出锅/装盘/调味/即可等任一收束词）
        assert any(k in r["steps"][-1] for k in (
            "出锅", "装盘", "即可", "食用", "调味", "收汁", "盛", "淋",
            "完成", "关火", "开吃")), (name, r["steps"][-1])
    # 解析器伪主料：玉米淀粉不是玉米
    assert "玉米" not in cooking.recipe_needs(by["炒牛肉"])
    assert "玉米" in by["玉米炒虾仁"]["needs"]
    # 重复语义食材已合并
    assert cooking.recipe_needs(by["焖牛腩"]).count("牛肉") == 0
    assert "牛腩" in cooking.recipe_needs(by["焖牛腩"])


def test_evidence_matcher_blocks_compound_word_false_positives():
    fake = {"name": "测试菜", "needs": ["玉米"], "steps": ["加玉米淀粉抓匀", "下锅炒熟", "装盘"]}
    assert not cooking.recipe_has_ingredient_evidence(fake, "玉米")
    assert cooking.recipe_has_ingredient_evidence(
        {"name": "玉米炒虾仁", "steps": ["下玉米粒翻炒"]}, "玉米")


def test_generic_and_alias_dish_names_are_recognized_as_headlines():
    by = {r["name"]: r for r in cooking.load_recipes()}
    expectations = {
        "红烧肉": "五花肉", "回锅肉": "五花肉", "鱼香肉丝": "猪里脊",
        "炒馍花": "馒头", "葱油拌面": "面条", "干煸鸡": "鸡尖",
        "炸藕夹": "莲藕", "凉拌鸡丝": "鸡胸肉", "白灼菜心": "菜心",
        "红烧鱼": "鲫鱼", "煎鱼": "鱼", "尖椒炒莲藕": "尖椒",
    }
    for name, ing in expectations.items():
        r = by[name]
        assert cooking._recipe_headlines(r, cooking._match_norm(ing)), (name, ing)
        assert ing in cooking.recipe_headline_ingredients(r), (name, ing)


def test_validator_rejects_unverifiable_or_bad_primary_ingredients():
    vr = _validator()
    base = next(r for r in cooking.load_recipes() if r["name"] == "红烧肉")
    bad = dict(base, primary_ingredients=["鲫鱼"])
    assert vr.check(bad).startswith("primary_not_in_needs")
    bad2 = dict(base, steps=["加玉米淀粉拌匀", "下锅炒熟", "装盘"],
                needs=["玉米"], extra_needs=None)
    assert vr.check(bad2) == "unverified_need:玉米"


def test_fetch_pipeline_strips_source_meta_and_recovers_prep_only_steps(monkeypatch):
    """真管线抗脆弱：UGC 暖场话术不进入 steps；小模型只写备菜时用原文句子兜底。"""
    spec = importlib.util.spec_from_file_location(
        "fetch_recipes_fallback", ROOT / "scripts/fetch_recipes.py")
    fr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fr)
    text = ("准备好所有材料~今天做图中两个炖盅的量~雪梨洗净去核切块。"
            "枇杷洗净对半切开，去核去皮。将雪梨和枇杷放入炖盅，加入冰糖和水。"
            "盖上盖子，选择炖功能，炖40分钟。出锅装盘。")
    monkeypatch.setattr(fr, "ask", lambda *a, **k: json.dumps({
        "name": "冰糖雪梨", "steps": ["雪梨去核切块", "枇杷切开去核", "去皮备用"],
        "mins": 40, "tags": ["家常"]}, ensure_ascii=False))
    d = fr.structure("冰糖雪梨", text)
    assert d is not None
    joined = " ".join(d["steps"])
    assert "准备好所有材料" not in joined and "今天做图中" not in joined
    assert "炖" in joined and "出锅" in joined
    assert _validator().check(d) == ""
