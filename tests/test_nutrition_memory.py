#!/usr/bin/env python3
"""营养数据 / 粗估 / 饮食记忆 / 对话控制器测试。"""
from __future__ import annotations

import json
import os
import stat
import time

import pytest

from kitchen import cooking
from kitchen import diet_dialogue
from kitchen import diet_memory
from kitchen import nutrition
from kitchen import nutrition_data as nd


T0 = 1797930000  # 2026-12-22 local


def _entry(dish="西红柿炒鸡蛋", servings=2.0, date="2026-12-22", ts=1.0):
    est = nutrition.estimate_recipe(dish, servings)
    return {
        "id": f"m-{dish}-{servings}", "ts": ts, "date": date,
        "dish": dish, "servings": servings,
        "nutrition": {"totals": est["totals"], "low": est["low"],
                      "high": est["high"], "confidence": "estimated"},
        "groups": est["groups"], "ingredients": est["ingredients"],
    }


def _memory(tmp_path, now=T0):
    return diet_memory.DietMemory(tmp_path / "diet_log.jsonl",
                                  now_fn=lambda: now)


# ---------------------------------------------------------------- 数据覆盖
def test_all_recipe_ingredients_covered():
    needs = {x for r in cooking.load_recipes() for x in r.get("needs", [])}
    cov = nd.coverage(needs)
    assert cov["total"] == 82 and cov["covered"] == 82 and cov["missing"] == []
    assert len(nd.FOODS) == 82


@pytest.mark.parametrize("name", sorted(nd.FOODS))
def test_each_food_entry_is_valid(name):
    e = nd.FOODS[name]
    assert e["group"] in nd.GROUP_LABELS
    assert e["dish_g"] > 0
    for key in nd.NUTRIENT_KEYS:
        assert isinstance(e[key], (int, float)) and e[key] >= 0
    assert 0 < e["soy_equiv"] <= 1.5


def test_reference_and_disclaimer_present():
    assert "2022" in nd.REFERENCE["guideline"]
    assert "2023" in nd.REFERENCE["dri"]
    assert "不是医疗诊断" in nd.REFERENCE["disclaimer"]
    assert "https://" in nd.REFERENCE["guideline_url"] or "http" in nd.REFERENCE["guideline_url"]


# ---------------------------------------------------------------- 菜谱估算
def test_estimate_known_recipe_scales_and_ranges():
    e1 = nutrition.estimate_recipe("西红柿炒鸡蛋", 2)
    e2 = nutrition.estimate_recipe("西红柿炒鸡蛋", 4)
    assert e1["known"] and not e1["missing"]
    assert e1["totals"]["kcal"] > 200  # 含油盐估算
    assert e1["added"]["oil_g"] == 20.0 and e1["added"]["salt_g"] == 3.0
    assert round(e2["totals"]["kcal"], 1) == round(e1["totals"]["kcal"] * 2, 0) or abs(
        e2["totals"]["kcal"] - e1["totals"]["kcal"] * 2) <= 2
    assert e1["low"]["kcal"] < e1["totals"]["kcal"] < e1["high"]["kcal"]
    assert e1["per_serving"]["kcal"] == pytest.approx(e1["totals"]["kcal"] / 2, abs=0.2)


def test_estimate_accepts_recipe_dict_and_unknown():
    rec = {"name": "测试菜", "needs": ["土豆", "牛肉"]}
    e = nutrition.estimate_recipe(rec, 2)
    assert e["known"] and {x["name"] for x in e["ingredients"]} == {"土豆", "牛肉"}
    unk = nutrition.estimate_recipe("不存在的菜", 2)
    assert unk["confidence"] == "unknown" and unk["totals"]["kcal"] == 0


def test_estimate_unknown_ingredient_marks_missing():
    rec = {"name": "奇怪菜", "needs": ["土豆", "火星果"]}
    e = nutrition.estimate_recipe(rec, 2)
    assert e["known"] is False and e["missing"] == ["火星果"]
    assert e["totals"]["kcal"] > 0


def test_estimate_sanitizes_bad_servings_and_counts_oil_salt():
    e = nutrition.estimate_recipe("青椒土豆丝", "坏值")
    assert e["servings"] == 2.0
    e0 = nutrition.estimate_recipe("青椒土豆丝", -5)
    assert e0["servings"] == 2.0
    # 油盐按份数缩放
    e1 = nutrition.estimate_recipe("青椒土豆丝", 1)
    assert e1["added"]["oil_g"] == 10.0 and e1["added"]["salt_g"] == 1.5
    assert e1["totals"]["sodium"] > 500


@pytest.mark.parametrize("dish", ["西红柿炒鸡蛋", "青椒土豆丝", "番茄牛腩", "清炒菠菜", "冬瓜排骨汤"])
def test_estimate_several_recipes_have_positive_nutrients(dish):
    e = nutrition.estimate_recipe(dish, 2)
    if e["confidence"] == "unknown":
        pytest.skip("菜谱库当前无该菜")
    assert e["totals"]["kcal"] > 0 and e["totals"]["protein"] > 0
    assert all(v >= 0 for v in e["totals"].values())


# ---------------------------------------------------------------- 汇总与审计
def test_summarize_empty_and_date_filter():
    m = _memory(None) if False else None
    sm = nutrition.summarize([], ["adult_general"], date="2026-12-22")
    assert sm["meals"] == 0 and sm["nutrients"]["protein"]["status"] == "不足"
    rows = [_entry(date="2026-12-22"), _entry("青椒土豆丝", date="2026-12-21")]
    today = nutrition.summarize(rows, ["adult_general"], date="2026-12-22")
    assert today["meals"] == 1 and today["dishes"][0]["dish"] == "西红柿炒鸡蛋"
    all_days = nutrition.summarize(rows, ["adult_general"])
    assert all_days["meals"] == 2


def test_summarize_aggregates_family_targets():
    sm1 = nutrition.summarize([_entry()], ["adult_male"], date="2026-12-22")
    sm2 = nutrition.summarize([_entry()], ["adult_male", "adult_female"],
                              date="2026-12-22")
    assert sm2["targets"]["protein"] == sm1["targets"]["protein"] + 55
    assert sm2["targets"]["iron"] == 12 + 18
    assert sm2["targets"]["calcium"] == 1600
    assert len(sm2["profile_labels"]) == 2


def test_summarize_bounds_and_notes_present():
    sm = nutrition.summarize([_entry()], ["adult_general"], date="2026-12-22")
    assert sm["range_rel"] == nd.ESTIMATE_REL_RANGE
    assert sm["confidence"] == "estimated"
    assert "不是医疗" in sm["disclaimer"]
    assert "未记录的餐次" in sm["note"]
    kcal = sm["nutrients"]["kcal"]
    assert kcal["low"] < kcal["actual"] < kcal["high"]
    assert sm["groups"]["fruit"]["status"] == "未记录"
    assert sm["groups"]["fruit"]["note"] == "未记录新鲜水果"


def test_summarize_sodium_high_and_status_labels():
    rows = [_entry("酸辣土豆丝"), _entry("麻辣豆腐"), _entry("干煸豆角")]
    sm = nutrition.summarize(rows, ["school_child"], date="2026-12-22")
    assert sm["nutrients"]["sodium"]["status"] == "偏高"
    assert "sodium_high" in sm["gaps"]
    assert any(k for k in sm["gaps"] if k in ("protein", "calcium", "iron", "vitc", "fiber"))


def test_summarize_unknown_members_fallback():
    sm = nutrition.summarize([], ["bogus"], date="2026-12-22")
    assert sm["members"] == ["adult_general"]


def test_format_summary_and_meals():
    sm = nutrition.summarize([_entry()], ["adult_general"], date="2026-12-22")
    txt = nutrition.format_summary(sm)
    assert "粗估" in txt and "蛋白质" in txt and "不是医疗建议" in txt
    compact = nutrition.format_summary(sm, compact=True)
    assert compact.startswith("今日粗估") and "蛋白" in compact
    assert "还没有饮食记录" in nutrition.format_summary(
        nutrition.summarize([], ["adult_general"], date="2026-12-22"))
    meals = nutrition.format_meals([_entry()])
    assert "西红柿炒鸡蛋" in meals and "2人份" in meals
    assert "还没有饮食记录" in nutrition.format_meals([])


# ---------------------------------------------------------------- 缺口推荐
def test_gap_recommendations_returns_reasons_and_avoids():
    sm = nutrition.summarize([_entry()], ["adult_general"], date="2026-12-22")
    recs = nutrition.gap_recommendations(sm, avoid_tags=("辣",),
                                         exclude=("西红柿炒鸡蛋",), top_k=3)
    assert recs and all(r["name"] != "西红柿炒鸡蛋" for r in recs)
    assert all("辣" not in (r.get("tags") or []) for r in recs)
    assert all(r["reasons"] for r in recs)


def test_gap_recommendations_prefers_available_ingredients():
    sm = nutrition.summarize([_entry()], ["adult_general"], date="2026-12-22")
    recs = nutrition.gap_recommendations(sm, available=["黄瓜", "鸡蛋"], top_k=3)
    assert recs
    assert any(set(r["missing"]) == set() for r in recs)
    assert recs[0]["hit"] >= 0.5


def test_gap_recommendations_respects_avoid_ingredient():
    sm = nutrition.summarize([_entry()], ["adult_general"], date="2026-12-22")
    recs = nutrition.gap_recommendations(sm, avoid_ingredients=("鸡蛋",), top_k=5)
    assert all("鸡蛋" not in (r["needs"] or []) for r in recs)


def test_gap_recommendations_low_sodium_prefers_light():
    sm = nutrition.summarize(
        [_entry("酸辣土豆丝"), _entry("麻辣豆腐"), _entry("干煸豆角")],
        ["school_child"], date="2026-12-22")
    recs = nutrition.gap_recommendations(sm, top_k=3)
    assert recs and any("清淡少盐" in r["reasons"] for r in recs)


def test_format_recommendations_empty_and_nonempty():
    sm = nutrition.summarize([_entry()], ["adult_general"], date="2026-12-22")
    recs = nutrition.gap_recommendations(sm, top_k=2)
    assert "下一顿" in nutrition.format_recommendations(recs)
    assert "暂时没有" in nutrition.format_recommendations([])


# ---------------------------------------------------------------- 饮食记忆
def test_memory_log_verify_and_persistence(tmp_path):
    m = _memory(tmp_path)
    rec = m.log_meal("西红柿炒鸡蛋", servings=2, source="test")
    assert rec["dish"] == "西红柿炒鸡蛋" and rec["date"] == "2026-12-22"
    assert rec["nutrition"]["confidence"] == "estimated"
    assert m.verify()["ok"] and m.verify()["count"] == 1
    log = tmp_path / "diet_log.jsonl"
    assert log.is_file() and stat.S_IMODE(log.stat().st_mode) == 0o600
    body = log.read_text(encoding="utf-8")
    assert "西红柿炒鸡蛋" in body and "photo" not in body and "audio" not in body
    m2 = diet_memory.DietMemory(log, now_fn=lambda: T0)
    assert len(m2.entries()) == 1 and m2.verify()["ok"]


def test_memory_unknown_dish_rejected(tmp_path):
    m = _memory(tmp_path)
    with pytest.raises(ValueError):
        m.log_meal("不存在的菜", 2)
    assert m.entries() == []


def test_memory_profile_permissions_and_bad_file(tmp_path):
    m = _memory(tmp_path)
    assert m.members() == ["adult_general"]
    keys = m.set_members(["adult_male", "older_adult"])
    assert keys == ["adult_male", "older_adult"]
    p = tmp_path / "diet_profile.json"
    assert p.is_file() and stat.S_IMODE(p.stat().st_mode) == 0o600
    m2 = diet_memory.DietMemory(tmp_path / "diet_log.jsonl", now_fn=lambda: T0)
    assert m2.members() == ["adult_male", "older_adult"]
    p.write_text("{bad json", encoding="utf-8")
    m3 = diet_memory.DietMemory(tmp_path / "diet_log.jsonl", now_fn=lambda: T0)
    assert m3.members() == ["adult_general"]
    assert "bad_json" in m3.last_error


def test_memory_profile_add_reset_and_dirty_members(tmp_path):
    m = _memory(tmp_path)
    assert m.add_member("school_child") == ["adult_general", "school_child"]
    assert m.add_member("bogus") == ["adult_general", "school_child"]
    assert m.reset_profile() == ["adult_general"]
    m.profile_path.write_text(json.dumps({"members": ["x", 3]}), encoding="utf-8")
    m4 = _memory(tmp_path)
    assert m4.members() == ["adult_general"]


def test_memory_log_prunes_old_entries(tmp_path):
    m = _memory(tmp_path)
    old = m.log_meal("西红柿炒鸡蛋", 2, ts=T0 - 40 * 86400)
    new = m.log_meal("青椒土豆丝", 2, ts=T0)
    assert m.verify()["ok"]
    dates = [e["date"] for e in m.entries()]
    assert old["date"] not in dates and new["date"] in dates


def test_memory_summary_today_and_recent_days(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    m.log_meal("青椒土豆丝", 2, ts=T0 - 86400)
    assert m.summary()["meals"] == 1
    assert m.summary(days=3)["meals"] == 2
    assert m.entries_for_date() and m.entries_for_date()[-1]["dish"] == "西红柿炒鸡蛋"


def test_memory_correct_servings_and_chain(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    before = m.summary()["nutrients"]["kcal"]["actual"]
    rec = m.correct_servings(1)
    assert rec and rec["servings"] == 1 and rec["corrected"] is True
    assert m.summary()["nutrients"]["kcal"]["actual"] == pytest.approx(before / 2, abs=1)
    assert m.verify()["ok"] and m.verify()["count"] == 1


def test_memory_correct_servings_missing_entry(tmp_path):
    m = _memory(tmp_path)
    assert m.correct_servings(1) is None
    m.log_meal("青椒土豆丝", 2, ts=T0)
    assert m.correct_servings(1, "not-an-id") is None


def test_memory_remove_and_clear_chain(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    m.log_meal("青椒土豆丝", 2, ts=T0 + 10)
    assert m.remove_entry() is True
    assert len(m.entries()) == 1 and m.entries()[0]["dish"] == "西红柿炒鸡蛋"
    assert m.verify()["ok"]
    assert m.remove_entry("bogus") is False
    assert m.clear() == 1 and m.entries() == [] and not (tmp_path / "diet_log.jsonl").exists()


def test_memory_recent_dish_names(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0 - 10 * 86400)
    m.log_meal("青椒土豆丝", 2, ts=T0)
    assert m.recent_dish_names(3) == ["青椒土豆丝"]


def test_memory_in_memory_mode_chain():
    m = diet_memory.DietMemory(None, now_fn=lambda: T0)
    m.log_meal("西红柿炒鸡蛋", 2)
    assert m.verify()["ok"] and len(m.entries()) == 1
    m.correct_servings(1)
    assert m.verify()["ok"]
    assert m.clear() == 1 and m.entries() == []


def test_memory_describe_storage(tmp_path):
    m = _memory(tmp_path)
    info = m.describe_storage()
    assert info["retention_days"] == 30 and "diet_log" in info["log_path"]
    assert "不是医疗" in info["disclaimer"]


def test_memory_corrupt_log_line_does_not_crash(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    log = tmp_path / "diet_log.jsonl"
    with open(log, "ab") as f:
        f.write(b"{bad json}\n")
    m2 = _memory(tmp_path)
    assert len(m2.entries()) == 1
    assert m2.verify()["ok"] is False


# ---------------------------------------------------------------- 对话控制器
@pytest.mark.parametrize("text", ["清空饮食记录", "清除今天饮食记录", "忘掉饮食记录"])
def test_dialogue_clear_intents(text, tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle(text)
    assert r["intent"] == "diet_clear" and r["changed"] is True
    assert "已清空" in r["reply"] and m.entries() == []


def test_dialogue_log_requires_explicit_confirmation_and_dish(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("吃完了", cooking_done=False)
    assert r["intent"] == "none" and not r["changed"]
    r2 = d.handle("开饭")  # 没有当前菜
    assert r2["intent"] == "diet_log_need_dish" and m.entries() == []
    r3 = d.handle("开饭", current_dish="青椒土豆丝", cooking_done=True)
    assert r3["intent"] == "diet_log" and m.entries()[0]["dish"] == "青椒土豆丝"


def test_dialogue_log_explicit_dish_and_servings(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("记一下这顿 西红柿炒鸡蛋 1人份")
    assert r["intent"] == "diet_log" and r["log"]["servings"] == 1
    assert "记下了" in r["reply"] and "粗估" in r["reply"]


def test_dialogue_log_unknown_dish_blocks(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("记一下这顿 火星大餐")
    assert r["intent"] == "diet_log_need_dish" and m.entries() == []


def test_dialogue_query_before_and_after(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r0 = d.handle("今天营养怎么样")
    assert r0["intent"] == "diet_query" and "还没有饮食记录" in r0["reply"]
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    r1 = d.handle("今天营养怎么样")
    assert "已记1顿" in r1["reply"] and "粗估" in r1["reply"]
    r2 = d.handle("今天吃了什么")
    assert r2["intent"] == "diet_meals" and "西红柿炒鸡蛋" in r2["reply"]
    r3 = d.handle("最近吃了什么")
    assert "最近3天" in r3["reply"]


def test_dialogue_weekly_summary(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("这周营养怎么样")
    assert r["intent"] == "diet_query" and "最近7天" in r["reply"]


def test_dialogue_gap_no_record_and_with_record(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r0 = d.handle("还能吃什么")
    assert r0["intent"] == "diet_gap" and "还没有饮食记录" in r0["reply"]
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    r1 = d.handle("还能吃什么", ingredients=["青菜", "豆腐"])
    assert r1["intent"] == "diet_gap" and "下一顿" in r1["reply"]
    assert "西红柿炒鸡蛋" not in r1["reply"]


def test_dialogue_gap_respects_preferences(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("还能吃什么", ingredients=["鸡蛋", "西红柿"],
                 preferences={"avoid_ingredients": ["鸡蛋"], "avoid_tags": []})
    assert r["recommendations"]
    assert all("鸡蛋" not in rec["needs"] for rec in r["recommendations"])


def test_dialogue_correct_servings_and_ask(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r0 = d.handle("改一下份量")
    assert r0["intent"] == "diet_servings_ask" and "几人份" in r0["reply"]
    r1 = d.handle("改成1人份")
    assert r1["intent"] == "diet_correct_servings" and "还没有饮食记录" in r1["reply"]
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    r2 = d.handle("这顿1人份")
    assert r2["intent"] == "diet_correct_servings" and r2["log"]["servings"] == 1


def test_dialogue_remove_last(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    assert "没有可删除" in d.handle("删除上一顿")["reply"]
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    r = d.handle("删除上一顿")
    assert r["intent"] == "diet_remove_last" and r["changed"] is True
    assert m.entries() == []


@pytest.mark.parametrize("text,expected", [
    ("我是成年女性", ["adult_female"]),
    ("我是成年男性", ["adult_male"]),
    ("只有我一个人吃", ["adult_general"]),
    ("家里三口人", ["adult_general"] * 3),
    ("两个人吃", ["adult_general"] * 2),
])
def test_dialogue_profile_set_and_household(text, expected, tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle(text)
    assert r["intent"] in ("diet_profile_set", "diet_profile_add")
    assert m.members() == expected


@pytest.mark.parametrize("text,mid", [
    ("加一个老人", "older_adult"),
    ("家里有孩子", "school_child"),
    ("再加一个成年女性", "adult_female"),
    ("还有老公", "adult_male"),
])
def test_dialogue_profile_add(text, mid, tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle(text)
    assert r["intent"] == "diet_profile_add" and mid in m.members()
    assert "当前按2人算" in r["reply"]


def test_dialogue_profile_query_and_reset(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    m.set_members(["adult_male", "adult_female"])
    r = d.handle("营养档案")
    assert r["intent"] == "diet_profile_query" and "2人" in r["reply"]
    assert "蛋白质120克" in r["reply"]
    r2 = d.handle("重置饮食档案")
    assert r2["intent"] == "diet_profile_reset" and m.members() == ["adult_general"]


def test_dialogue_does_not_steal_non_nutrition():
    m = diet_memory.DietMemory(None, now_fn=lambda: T0)
    d = diet_dialogue.DietDialogue(m)
    for text in ("今天吃什么", "换一道", "继续做", "我不想做菜", "巡检"):
        r = d.handle(text, current_dish="西红柿炒鸡蛋", cooking_done=True)
        assert r["intent"] == "none", text


def test_dialogue_error_does_not_raise(tmp_path):
    class Broken:
        def clear(self):
            raise RuntimeError("boom")
        def entries(self):
            return []
    d = diet_dialogue.DietDialogue(Broken())
    r = d.handle("清空饮食记录")
    assert r["intent"] == "diet_error" and "没成功" in r["reply"]


def test_dialogue_default_meals_and_ingredients_arguments(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("开饭", current_dish="青椒土豆丝", cooking_done=True, servings=3)
    assert r["log"]["servings"] == 3.0
    assert r["summary"]["meals"] == 1

# ---------------------------------------------------------------------------
# 口语交互审计：常见改写、疑问句防误记、多轮追问与档案/记录隔离
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    # 记一顿
    ("今晚吃完了", "diet_log"),
    ("帮我记录一下 西红柿炒鸡蛋", "diet_log"),
    ("记一下今天中午吃的西红柿炒鸡蛋", "diet_log"),
    ("帮我记一下 西红柿炒鸡蛋", "diet_log"),
    ("我吃了西红柿炒鸡蛋 1人份", "diet_log"),
    # 看今日营养
    ("今天营养咋样", "diet_query"),
    ("今天吃得怎么样", "diet_query"),
    ("今天蛋白够吗", "diet_query"),
    ("今天盐多不多", "diet_query"),
    ("今天吃了多少卡", "diet_query"),
    ("这周营养怎么样", "diet_query"),
    # 看吃了什么
    ("今天吃了啥", "diet_meals"),
    ("我今儿吃了什么", "diet_meals"),
    ("最近都吃啥了", "diet_meals"),
    ("这周吃了什么", "diet_meals"),
    # 缺口推荐
    ("还能吃啥", "diet_gap"),
    ("还能吃点什么", "diet_gap"),
    ("下一顿吃啥", "diet_gap"),
    ("补点什么好", "diet_gap"),
    ("有什么推荐能补钙的", "diet_gap"),
    ("推荐点补铁的", "diet_gap"),
    # 改份数
    ("算一人份吧", "diet_correct_servings"),
    ("我就吃了一份", "diet_correct_servings"),
    ("这顿就我一个人吃的", "diet_correct_servings"),
    ("份量改成3人份", "diet_correct_servings"),
    # 家庭档案
    ("我是男的", "diet_profile_set"),
    ("我是女的", "diet_profile_set"),
    ("我家有老人", "diet_profile_add"),
    ("家里老人也吃", "diet_profile_add"),
    ("我家三个人", "diet_profile_set"),
    ("三口之家", "diet_profile_set"),
    ("每天需要多少营养", "diet_profile_query"),
    # 删除 / 清空
    ("删了上一顿", "diet_remove_last"),
    ("把上一顿删了", "diet_remove_last"),
    ("撤销刚才记录", "diet_remove_last"),
    ("清空今天饮食", "diet_clear"),
    ("把饮食记录都删了", "diet_clear"),
    ("忘掉今天的饮食记录", "diet_clear"),
])
def test_dialogue_colloquial_intent_recognition(text, expected):
    assert diet_dialogue.classify_diet_intent(text, cooking_done=True) == expected


def test_dialogue_question_never_logs_or_steals_preference(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    for text in ("吃完了吗", "吃完了没有", "开饭了吗"):
        r = d.handle(text, current_dish="西红柿炒鸡蛋", cooking_done=True)
        assert r["intent"] == "none" and m.entries() == [], text
    # “记一下我不吃辣”是忌口，不是记一顿
    r = d.handle("记一下我不吃辣", current_dish="西红柿炒鸡蛋", cooking_done=True)
    assert r["intent"] == "none" and m.entries() == []


def test_dialogue_log_colloquial_and_servings(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("记一下今天中午吃的西红柿炒鸡蛋 我就一个人吃的")
    assert r["intent"] == "diet_log" and r["log"]["servings"] == 1.0
    r2 = d.handle("我吃了西红柿炒鸡蛋 2人份")
    assert r2["intent"] == "diet_log" and r2["log"]["servings"] == 2.0
    assert len(m.entries()) == 2


def test_dialogue_multi_turn_dish_clarification(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("开饭", cooking_done=True)
    assert r["intent"] == "diet_log_need_dish" and m.entries() == []
    r2 = d.handle("西红柿炒鸡蛋")
    assert r2["intent"] == "diet_log" and r2["log"]["dish"] == "西红柿炒鸡蛋"
    assert len(m.entries()) == 1
    # 未接续的追问会被别的口令清掉，不会在下一次随口提菜名时乱记
    r3 = d.handle("记一下这顿")
    assert r3["intent"] == "diet_log_need_dish"
    assert d.handle("换一道")["intent"] == "none"
    assert d.handle("西红柿炒鸡蛋")["intent"] == "none"
    assert len(m.entries()) == 1


def test_dialogue_clear_never_touches_profile_archive(tmp_path):
    m = _memory(tmp_path)
    m.log_meal("西红柿炒鸡蛋", 2, ts=T0)
    m.set_members(["adult_female", "older_adult"])
    d = diet_dialogue.DietDialogue(m)
    r = d.handle("清空饮食档案")
    assert r["intent"] == "diet_profile_reset"
    assert m.members() == ["adult_general"]
    assert len(m.entries()) == 1  # 档案重置不能清饮食记录
    r2 = d.handle("把饮食记录都删了")
    assert r2["intent"] == "diet_clear" and m.entries() == []
    assert m.members() == ["adult_general"]


def test_dialogue_colloquial_profile_updates(tmp_path):
    m = _memory(tmp_path)
    d = diet_dialogue.DietDialogue(m)
    assert d.handle("我是女的")["intent"] == "diet_profile_set"
    assert m.members() == ["adult_female"]
    assert d.handle("我家有老人")["intent"] == "diet_profile_add"
    assert "older_adult" in m.members()
    assert d.handle("我家三个人")["intent"] == "diet_profile_set"
    assert len(m.members()) == 3
