#!/usr/bin/env python3
"""P1 轻量关系索引可复算评测（纯本地、无网络、无随机）。

指标：
- 158 道菜全部可索引；
- 构建耗时 < 50ms（本机），单次 similar 查询 < 5ms；
- 每道有相似候选的菜 top-1 至少共享 1 样食材；
- 同输入重复结果完全一致；
- 忌口标签/食材过滤有效；
- 替代候选严格同 group（无可靠候选返回空列表）。

用法：python3 scripts/relation_eval.py [--json]
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import cooking, relation_index  # noqa: E402
from kitchen.relation_index import RelationIndex  # noqa: E402


def evaluate() -> dict:
    recipes = cooking.load_recipes()
    t0 = time.perf_counter()
    idx = RelationIndex(recipes)
    build_ms = (time.perf_counter() - t0) * 1000.0

    coverage = 0
    top1_shared_ok = True
    deterministic = True
    candidates_by_dish: dict[str, list[dict]] = {}
    for row in recipes:
        name = str(row.get("name") or "")
        first = idx.similar(name, limit=3)
        second = idx.similar(name, limit=3)
        if first:
            coverage += 1
            if not first[0].get("shared_ingredients"):
                top1_shared_ok = False
        if first != second:
            deterministic = False
        candidates_by_dish[name] = first

    # 查询延迟：代表性菜重复 1000 次，记录平均值与单次最大值
    sample_name = "西红柿炒鸡蛋" if idx.get_recipe("西红柿炒鸡蛋") else (
        str(recipes[0].get("name") or "") if recipes else "")
    times_ms: list[float] = []
    for _ in range(1000):
        q0 = time.perf_counter()
        idx.similar(sample_name, limit=3, available=["西红柿", "鸡蛋"])
        times_ms.append((time.perf_counter() - q0) * 1000.0)
    avg_query_ms = sum(times_ms) / max(1, len(times_ms))
    max_query_ms = max(times_ms) if times_ms else 0.0

    # 忌口过滤：找一个含「辣」的菜，过滤后不得再出现「辣」标签
    spicy_name = ""
    for row in recipes:
        if "辣" in (row.get("tags") or []):
            spicy_name = str(row.get("name") or "")
            break
    spicy_hits = idx.similar(spicy_name, limit=10, avoid_tags=["辣"]) if spicy_name else []
    avoid_tag_ok = all("辣" not in (h.get("shared_tags") or []) for h in spicy_hits)
    for h in spicy_hits:
        rec = idx.get_recipe(h["dish"]) or {}
        if "辣" in (rec.get("tags") or []):
            avoid_tag_ok = False
    egg_hits = idx.similar("西红柿炒鸡蛋", limit=10, avoid_ingredients=["鸡蛋"])
    avoid_ing_ok = all("鸡蛋" not in (h.get("shared_ingredients") or [])
                       for h in egg_hits)
    for h in egg_hits:
        rec = idx.get_recipe(h["dish"]) or {}
        hay = " ".join([str(rec.get("name") or "")]
                       + [str(x) for x in (rec.get("needs") or [])]
                       + [str(x) for x in (rec.get("steps") or [])])
        if "鸡蛋" in hay:
            avoid_ing_ok = False

    # 替代：同 group 护栏；无可靠候选必须返回 []
    sub_probe = "西红柿"
    subs = idx.substitutes(sub_probe, limit=2)
    probe_group = (relation_index.nd.FOODS.get(sub_probe) or {}).get("group")
    sub_group_ok = all(s.get("group") == probe_group for s in subs)
    empty_probe = idx.substitutes("土豆", limit=2)
    no_candidate_ok = empty_probe == []

    return {
        "recipe_total": len(recipes),
        "indexed_recipes": idx.recipe_count,
        "all_indexed": idx.recipe_count == len(recipes) == 158,
        "ingredient_count": idx.describe()["ingredient_count"],
        "build_ms": round(build_ms, 3),
        "build_under_50ms": build_ms < 50.0,
        "avg_query_ms": round(avg_query_ms, 4),
        "max_query_ms": round(max_query_ms, 4),
        "query_under_5ms": max_query_ms < 5.0,
        "similar_coverage": coverage,
        "coverage_ratio": round(coverage / max(1, len(recipes)), 3),
        "top1_shared_ingredient_ok": top1_shared_ok,
        "deterministic": deterministic,
        "avoid_tag_ok": avoid_tag_ok,
        "avoid_ingredient_ok": avoid_ing_ok,
        "substitute_same_group_ok": sub_group_ok,
        "no_candidate_returns_empty": no_candidate_ok,
        "substitute_probe": {"target": sub_probe, "candidates": subs},
        "sample_similar": candidates_by_dish.get(sample_name, []),
        "index": idx.describe(),
        "uses_network": False,
        "uses_vector_db": False,
    }


def main() -> int:
    res = evaluate()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    checks = (
        res["all_indexed"], res["build_under_50ms"], res["query_under_5ms"],
        res["top1_shared_ingredient_ok"], res["deterministic"],
        res["avoid_tag_ok"], res["avoid_ingredient_ok"],
        res["substitute_same_group_ok"], res["no_candidate_returns_empty"],
    )
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())