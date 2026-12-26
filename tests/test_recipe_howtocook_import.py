"""HowToCook 44 道（Unlicense）+ ZaoLing 119 道 clean-room 原创的数据契约（2026-12-26）。

锁定：
1. 44 道 HowToCook 带统一、可追溯的 Unlicense 来源字段；
2. 119 道原创诚实标 project-original，零 legacy-unknown、零 UGC URL；
3. 步骤满足板端 2.4" 窄栏可读上限，0 模糊词，needs/extra_needs 能被步骤核对。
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
    assert len(upgraded) == 44
    for r in upgraded:
        assert r["source"].startswith(
            "https://github.com/Anduin2017/HowToCook/blob/master/dishes/"
        ), r["name"]
        assert r.get("source_type") == "open-unlicense"
        assert r.get("license") == "Unlicense"
        assert not check(r), (r["name"], check(r))
        assert any(_QTY_RE.search(s) for s in r["steps"]), f"{r['name']} 无明确用量"
        assert any(_TIME_RE.search(s) for s in r["steps"]), f"{r['name']} 无时间/火候"


def test_recipe_quality_second_pass_locks_quantified_steps_and_timers():
    """2026-12-26 第二轮：HTC 3 处模糊词已量化、关键菜补水 timers、needs 与步骤一致。"""
    by_name = {r["name"]: r for r in RECIPES}
    vague = re.compile(r"适量|少许|少量|酌情|若干|随意")
    hits = [(r["name"], s) for r in RECIPES for s in r["steps"] if vague.search(s)]
    assert hits == [], hits
    assert "2 克芥末" in " ".join(by_name["凉拌木耳"]["steps"])
    assert "20 克水" in " ".join(by_name["红烧茄子"]["steps"])
    assert "10 毫升油" in " ".join(by_name["蒜蓉空心菜"]["steps"])
    assert {"五花肉", "鸭蛋"} <= set(by_name["麻婆豆腐"]["needs"])
    assert by_name["红烧鸡翅"]["timers"] == [
        {"at": 7, "sec": 420, "say": "鸡翅中火烧了7分钟，准备收汁"}]
    assert by_name["白灼菜心"]["timers"] == [
        {"at": 5, "sec": 120, "say": "菜心焯好了"}]
    assert by_name["玉米排骨汤"]["timers"] == [
        {"at": 7, "sec": 1200, "say": "20分钟到，可以放胡萝卜了"}]
    assert by_name["凉拌金针菇"]["timers"] == [
        {"at": 4, "sec": 120, "say": "金针菇煮好了"}]
    assert by_name["糖醋排骨"]["timers"] == [
        {"at": 3, "sec": 240, "say": "排骨炸了4分钟，检查是否金黄"}]
    assert by_name["葱花摊鸡蛋"]["timers"] == [
        {"at": 3, "sec": 120, "say": "鸡蛋该翻面了"}]
    assert by_name["丝瓜炒鸡蛋"]["timers"] == [
        {"at": 3, "sec": 180, "say": "丝瓜煮软该倒回鸡蛋了"}]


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
    assert by_name["土豆炖牛肉"]["source_title"] == "西红柿土豆炖牛肉"
    assert by_name["肉末四季豆"]["source_title"] == "榄菜肉末四季豆"
    assert by_name["西红柿炖牛腩"]["source_title"] == "西红柿牛腩"
    assert by_name["蒜薹炒肉"]["source_title"] == "蒜苔炒肉末"
    assert by_name["咖喱鸡肉饭"]["source_title"] == "日式咖喱饭"
    assert by_name["西红柿鸡蛋面"]["source_title"] == "西红柿鸡蛋挂面"
    assert by_name["韭菜炒鸡蛋"]["source_title"] == "韭菜炒蛋"
    assert by_name["肉末蒸蛋"]["source_title"] == "肉饼炖蛋"
    # HowToCook 明确使用且池内存在的食材，同步进 needs/extra_needs
    assert "五花肉" in by_name["手撕包菜"]["needs"]
    assert "蒜苗" in by_name["手撕包菜"]["extra_needs"]
    assert {"西红柿", "洋葱", "鸡蛋", "青椒"} <= set(by_name["红烧茄子"]["needs"])
    assert "面粉" in by_name["红烧茄子"]["extra_needs"]
    assert "金针菇" in by_name["上汤娃娃菜"]["needs"]
    assert "洋葱" in by_name["白灼虾"]["needs"]
    assert "胡萝卜" in by_name["鱼香肉丝"]["needs"]
    assert "胡萝卜" in by_name["玉米排骨汤"]["needs"]
    # 第二批：needs 对齐 HowToCook 主料，替换掉的食材不能继续留在 needs
    assert {"西红柿", "洋葱"} <= set(by_name["土豆炖牛肉"]["needs"])
    assert "五花肉" in by_name["蒜薹炒肉"]["needs"]
    assert "猪里脊" not in by_name["蒜薹炒肉"]["needs"]
    assert "四季豆" in by_name["肉末四季豆"]["extra_needs"]
    # 修复旧菜谱「肉末四季豆步骤全是芽菜/五花肉、没有四季豆」的错配
    assert any("四季豆" in s for s in by_name["肉末四季豆"]["steps"])
    assert by_name["肉末四季豆"]["mins"] == 30
    assert "青椒" in by_name["西红柿鸡蛋面"]["needs"]
    # 上游口语/废话不进入板端 TTS 步骤
    assert "百度一下" not in " ".join(by_name["西红柿鸡蛋面"]["steps"])
    assert "网图" not in " ".join(by_name["西红柿鸡蛋面"]["steps"])
    assert "猪肉末" in by_name["肉末蒸蛋"]["needs"]
    assert "鸡蛋" in by_name["肉末蒸蛋"]["needs"]
    # 第四批：缺食材的同名菜按 Unlicense 改编，保留上游步骤并补回本库食材，写改编说明
    adapted = ["凉拌木耳", "凉拌金针菇", "凉拌鸡丝", "红烧冬瓜"]
    for name in adapted:
        assert by_name[name]["_src"] == "howtocook"
        assert by_name[name].get("source_adaptation"), name
        assert not check(by_name[name]), (name, check(by_name[name]))
    assert "黄瓜" in " ".join(by_name["凉拌木耳"]["steps"])
    assert "黄瓜" in " ".join(by_name["凉拌金针菇"]["steps"])
    assert "黄瓜" in " ".join(by_name["凉拌鸡丝"]["steps"])
    assert "胡萝卜" in " ".join(by_name["凉拌鸡丝"]["steps"])
    assert "香菇" in " ".join(by_name["红烧冬瓜"]["steps"])


def test_zero_legacy_unknown_and_zero_ugc_url():
    legacy = [r for r in RECIPES if r.get("_src") == "legacy-unknown"]
    assert legacy == []
    ugc = [r for r in RECIPES if isinstance(r.get("source"), str)
           and r["source"].startswith("http") and r.get("_src") != "howtocook"]
    assert ugc == []
    # 163 道 = 44 道 HowToCook(Unlicense) + 119 道 ZaoLing clean-room 原创
    originals = [r for r in RECIPES if r.get("_src") == "zaoling-original"]
    assert len(originals) == 119
    for r in originals:
        assert not r.get("source"), f"{r['name']} 不应伪造外部来源"
        assert r.get("source_type") == "project-original"
        assert r.get("license") == "ZaoLing-Original-1.0"
        assert not check(r), (r["name"], check(r))


def test_original_rewrite_script_is_idempotent_and_has_no_third_party_text():
    from scripts import rebuild_original_recipes as ror

    doc = json.loads((ROOT / "kitchen/recipes.json").read_text(encoding="utf-8"))
    out = ror.apply(doc, write=False)
    assert out["changed"] == []
    assert out["original"] == 119 and out["recipes"] == 163
    # clean-room 步骤不得包含旧 UGC/抓取来源域名或典型网页残余
    banned = ("meishichina", "xiachufang", "douguo", "baidu", "下厨房", "美食天下")
    joined = " ".join(" ".join(r["steps"]) for r in RECIPES
                      if r.get("_src") == "zaoling-original")
    assert not any(b in joined for b in banned)