#!/usr/bin/env python3
"""P1 轻量关系索引：全库菜谱覆盖、延迟、确定性、忌口过滤、替代护栏与 Action Memory。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import audit_log, cooking, diet_memory, experience_memory as em  # noqa: E402
from kitchen import relation_index as ri  # noqa: E402
from kitchen.relation_index import RelationIndex  # noqa: E402


def _ts(y, m, d, hh=12):
    return time.mktime((y, m, d, hh, 0, 0, 0, 0, -1))


def test_index_covers_all_recipes_and_perf_budget():
    recipes = cooking.load_recipes()
    total = len(recipes)
    assert total == 162
    t0 = time.perf_counter()
    idx = RelationIndex(recipes)
    build_ms = (time.perf_counter() - t0) * 1000.0
    assert idx.recipe_count == total
    desc = idx.describe()
    assert desc["recipe_count"] == total
    all_ings = {cooking.normalize_ingredient(x) for r in recipes
                for x in cooking.recipe_needs(r)}
    assert desc["ingredient_count"] == len(all_ings)
    assert desc["uses_network"] is False
    assert desc["uses_vector_db"] is False
    assert desc["scoring"]["requires_shared_ingredient"] is True
    # 性能硬门槛（本机实测 ~0.4ms / ~0.2ms，留足安全余量仍按约定阈值断言）
    assert build_ms < 50.0, build_ms

    times_ms = []
    for _ in range(200):
        q0 = time.perf_counter()
        idx.similar("西红柿炒鸡蛋", limit=3, available=["西红柿", "鸡蛋"])
        times_ms.append((time.perf_counter() - q0) * 1000.0)
    assert max(times_ms) < 5.0, max(times_ms)

    # 每道有相似候选的菜：top-1 至少共享 1 样食材；且同输入结果完全一致。
    # 2026-12-22 修 needs 后，纯池外独有食材的菜（如冰糖雪梨：雪梨/枇杷）诚实无相似，
    # 不再靠脏数据强行凑满全库。
    by_name = {r["name"]: set(cooking.normalize_ingredient(x)
                              for x in cooking.recipe_needs(r)) for r in recipes}
    shareable = {name for name, ings in by_name.items()
                 if any(other != name and ings & o for other, o in by_name.items())}
    coverage = 0
    for row in recipes:
        first = idx.similar(row["name"], limit=3)
        second = idx.similar(row["name"], limit=3)
        assert first == second, row["name"]
        if first:
            coverage += 1
            assert first[0]["dish"] != row["name"]
            assert first[0]["shared_ingredients"], (row["name"], first[0])
            assert {cooking.normalize_ingredient(x)
                    for x in first[0]["shared_ingredients"]} <= {
                        cooking.normalize_ingredient(x)
                        for x in cooking.recipe_needs(row)}
    assert coverage == len(shareable)
    assert coverage >= 157, coverage


def test_similar_scoring_filters_and_tiebreak_shape():
    custom = [
        {"name": "基准菜", "needs": ["西红柿", "鸡蛋"], "tags": ["家常", "快"],
         "mins": 10, "steps": ["炒"]},
        {"name": "相似菜", "needs": ["西红柿", "鸡蛋"], "tags": ["家常", "快"],
         "mins": 8, "steps": ["炒"]},
        {"name": "仅同料", "needs": ["西红柿", "鸡蛋"], "tags": ["家常"],
         "mins": 20, "steps": ["炒"]},
        {"name": "共享一项", "needs": ["西红柿", "青椒"], "tags": ["辣"],
         "mins": 5, "steps": ["炒"]},
        {"name": "辣味蛋", "needs": ["鸡蛋", "辣椒"], "tags": ["家常", "辣"],
         "mins": 5, "steps": ["炒"]},
    ]
    idx = RelationIndex(custom)
    hits = idx.similar("基准菜", limit=10)
    assert [h["dish"] for h in hits] == ["相似菜", "仅同料", "辣味蛋", "共享一项"]
    assert hits[0]["score"] == 1.0
    assert hits[1]["score"] == 0.875
    by_name = {h["dish"]: h for h in hits}
    assert by_name["相似菜"]["shared_ingredients"] == ["西红柿", "鸡蛋"]
    assert by_name["共享一项"]["shared_ingredients"] == ["西红柿"]
    assert set(by_name["相似菜"]) == {
        "dish", "score", "shared_ingredients", "shared_tags", "missing", "mins"}
    # 忌口标签过滤
    no_spicy = idx.similar("基准菜", limit=10, avoid_tags=["辣"])
    assert [h["dish"] for h in no_spicy] == ["相似菜", "仅同料"]
    # 忌口食材过滤（保守按 name/needs/steps 文本）
    no_egg = idx.similar("基准菜", limit=10, avoid_ingredients=["鸡蛋"])
    assert [h["dish"] for h in no_egg] == ["共享一项"]
    # exclude / limit / 未知输入
    assert idx.similar("基准菜", limit=10, exclude=["相似菜"])[0]["dish"] == "仅同料"
    assert idx.similar("基准菜", limit=2)[0]["mins"] == 8
    assert idx.similar("基准菜", limit=0) == []
    assert idx.similar("不存在", limit=3) == []
    # available：缺料数排序 + missing 字段
    avail = idx.similar("基准菜", limit=10, available=["西红柿", "鸡蛋"])
    assert avail[0]["missing"] == []
    assert any(h["dish"] == "共享一项" and h["missing"] == ["青椒"] for h in avail)


def test_similar_real_avoid_filters_and_deterministic_probe():
    idx = RelationIndex()
    base = idx.similar("西红柿炒鸡蛋", limit=3, available=["西红柿", "鸡蛋"])
    assert base[0]["dish"] == "西红柿鸡蛋汤"
    assert base[0]["shared_ingredients"] == ["西红柿", "鸡蛋"]
    assert base[0]["missing"] == []
    assert idx.similar("西红柿炒鸡蛋", limit=3,
                       available=["西红柿", "鸡蛋"]) == base
    # 避开鸡蛋后，返回的候选不得含鸡蛋
    no_egg = idx.similar("西红柿炒鸡蛋", limit=10, avoid_ingredients=["鸡蛋"])
    assert all("鸡蛋" not in h["shared_ingredients"] for h in no_egg)
    for h in no_egg:
        rec = idx.get_recipe(h["dish"]) or {}
        hay = " ".join([rec.get("name", "")] + list(rec.get("needs") or [])
                       + list(rec.get("steps") or []))
        assert "鸡蛋" not in hay, h
    # 避开辣标签
    spicy = next(r["name"] for r in cooking.load_recipes()
                 if "辣" in (r.get("tags") or []))
    no_spicy = idx.similar(spicy, limit=10, avoid_tags=["辣"])
    for h in no_spicy:
        rec = idx.get_recipe(h["dish"]) or {}
        assert "辣" not in (rec.get("tags") or []), h


def test_substitutes_same_group_and_honest_empty():
    idx = RelationIndex()
    rows = idx.substitutes("西红柿", limit=2)
    assert rows and rows[0]["group"] == "veg"
    assert set(rows[0]) == {"ingredient", "co_recipes", "score", "group"}
    assert rows[0]["co_recipes"] >= 1
    assert all(r["group"] == "veg" for r in rows)
    assert rows[0]["score"] == round(
        rows[0]["co_recipes"] / float(len(idx._by_ingredient["西红柿"])), 3)
    # 同组内没有可靠共现候选时返回 []，由上层诚实说找不到替代
    assert idx.substitutes("土豆") == []
    assert idx.substitutes("不存在食材") == []
    assert idx.substitutes("西红柿", limit=0) == []
    # 忌口食材不会成为替代建议
    avoid_all = [r["ingredient"] for r in idx.substitutes("西红柿", limit=10)]
    assert idx.substitutes("西红柿", limit=10,
                           avoid_ingredients=avoid_all) == []
    # 别名归一
    assert idx.substitutes("番茄") == rows


def test_action_memory_counts_similar_and_substitute_without_raw_text(tmp_path):
    now = _ts(2026, 12, 20, 20)
    audit_p = tmp_path / "audit.jsonl"
    secret = "原始语音文本不应进入经验摘要"
    rows = [
        {"ts": _ts(2026, 12, 20, 18), "kind": "select", "action": "similar_dish",
         "meta": {"dish": "西红柿鸡蛋汤", "anchor": "西红柿炒鸡蛋",
                  "source": "voice", "text": secret}},
        {"ts": _ts(2026, 12, 20, 18), "kind": "select", "action": "substitute",
         "meta": {"target": "西红柿", "source": "voice", "text": secret}},
    ]
    for r in rows:
        audit_log.append_audit(audit_p, r)
    ui_p = tmp_path / "ui_events.jsonl"
    ui_rows = [
        {"ts": _ts(2026, 12, 20, 18), "event": "recipe_similar_dish",
         "source": "voice", "text": secret},
        {"ts": _ts(2026, 12, 20, 18), "event": "recipe_substitute_hint",
         "source": "voice", "text": secret},
    ]
    ui_p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                            for r in ui_rows), encoding="utf-8")
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl", diet_path=tmp_path / "diet_log.jsonl",
        audit_path=audit_p, profile_path=tmp_path / "diet_profile.json",
        ui_events_path=ui_p, now_fn=lambda: now)
    sm = exp.refresh()
    counts = {x["action"]: x["count"] for x in sm["action_stats"]["action_counts"]}
    assert counts["select.similar_dish"] == 1
    assert counts["select.substitute"] == 1
    assert sm["action_stats"]["voice_commands"]["success"] == 2
    text = em.ExperienceMemory.format_summary(sm)
    assert "类似换菜1次" in text and "替代提示1次" in text
    blob = json.dumps(exp.entries()[0], ensure_ascii=False)
    assert secret not in blob and '"text"' not in blob