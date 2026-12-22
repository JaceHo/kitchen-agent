#!/usr/bin/env python3
"""饮食营养估算与缺口审计（确定性、纯 Python、无硬件依赖）。

边界：
- 菜谱没有食材克重，这里按 `nutrition_data.FOODS[name]["dish_g"]` 的默认
  2 人份整盘克重估算，并统一给 ±30% 区间；对外必须说“粗估”，不说是称重或检测。
- 对照《中国居民膳食指南（2022）》食物组与《中国居民膳食营养素参考摄入量
  （2023版）》常见成人参考值；老人/儿童为简化预设；不做疾病诊断/营养处方。
- 所有输入都做防御：坏条目/未知食材/脏份数不会让 UI 崩，未知食材写入 missing。
"""
from __future__ import annotations

from . import cooking
from . import nutrition_data as nd

_TOL = 0.8
_HIGH_TOL = 1.2
_LIST_KEYS = ("kcal", "protein", "fiber", "calcium", "iron", "vitc", "sodium")

# 菜谱 needs 只列主料，不含调味油盐；按家庭 2 人份一菜的常见用量补估算。
# 明确写入结果 `added` 并对外标“粗估”，避免把油盐热量/钠当 0。
DISH_OIL_G = 20.0
DISH_SALT_G = 3.0
SALT_SODIUM_MG_PER_G = 393.0


def _safe_num(raw, default=0.0) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if v != v or v in (float("inf"), float("-inf")):
        return float(default)
    return v


def _safe_servings(raw, default=2.0) -> float:
    v = _safe_num(raw, default)
    if v <= 0:
        return float(default)
    return min(12.0, max(0.5, v))


def _round(v: float, digits: int = 1) -> float:
    return round(float(v) + 0.0, digits)


def _empty_totals() -> dict:
    return {k: 0.0 for k in nd.NUTRIENT_KEYS}


def member_fallback(members) -> list[str]:
    """规范化家庭成员列表；脏/空回退到默认成人。重复成员表示多人，不能去重。"""
    out: list[str] = []
    raw = members if isinstance(members, (list, tuple, set)) else []
    for item in list(raw)[:12]:
        key = str(item or "").strip()
        if key in nd.PROFILES:
            out.append(key)
    return out or list(nd.DEFAULT_MEMBERS)


def aggregate_targets(members) -> dict:
    """按家庭成员汇总每日参考目标（每个成员一份，不假装知道实际分摊）。"""
    keys = member_fallback(members)
    total = {"kcal": 0.0, "protein": 0.0, "fiber": 0.0, "calcium": 0.0,
             "iron": 0.0, "vitc": 0.0, "sodium_max": 0.0,
             "groups": {g: 0.0 for g in nd.GROUP_TARGETS}}
    labels = []
    for key in keys:
        p = nd.PROFILES[key]
        labels.append(p["label"])
        for n in ("kcal", "protein", "fiber", "calcium", "iron", "vitc",
                  "sodium_max"):
            total[n] += float(p.get(n, 0.0))
        for g, min_g in (p.get("groups") or {}).items():
            total["groups"][g] = total["groups"].get(g, 0.0) + float(min_g)
    total["labels"] = labels
    total["members"] = keys
    return total


def estimate_recipe(dish, servings: float = 2.0, *,
                    target_servings: float | None = None) -> dict:
    """估算一道菜（整盘或按份）营养；`dish` 可为菜名或菜谱 dict。

    `target_servings` 预留（默认按菜谱 2 人份基准）；实际食用份数写入 `servings`。
    返回包含 nominal / low / high / per_serving / groups / missing 的 dict。
    """
    recipe = None
    if isinstance(dish, dict):
        recipe = dish
        name = str(dish.get("name") or "").strip()
    else:
        name = str(dish or "").strip()
        if name:
            for r in cooking.load_recipes():
                if str(r.get("name") or "").strip() == name:
                    recipe = r
                    break
    servings = _safe_servings(servings)
    base_servings = 2.0
    scale = servings / base_servings
    totals = _empty_totals()
    groups = {g: 0.0 for g in nd.GROUP_TARGETS}
    ingredients: list[dict] = []
    missing: list[str] = []
    needs = list(recipe.get("needs") or []) if isinstance(recipe, dict) else []
    if not recipe:
        return {
            "dish": name, "servings": servings, "ingredients": [],
            "missing": ["未找到菜谱"], "known": False,
            "totals": totals, "per_serving": _empty_totals(),
            "low": _empty_totals(), "high": _empty_totals(),
            "groups": groups, "confidence": "unknown",
            "disclaimer": nd.REFERENCE["disclaimer"],
        }
    for raw_name in needs:
        ing_name = str(raw_name or "").strip()
        if not ing_name:
            continue
        entry = nd.food_entry(ing_name)
        if not entry:
            missing.append(ing_name)
            continue
        grams = float(entry.get("dish_g") or 100.0) * scale
        ingredients.append({"name": ing_name, "grams": _round(grams, 0),
                            "group": entry["group"]})
        for key in nd.NUTRIENT_KEYS:
            totals[key] += grams / 100.0 * float(entry.get(key, 0.0))
        grp = entry["group"]
        if grp in groups:
            # 豆制品按大豆当量折算，避免 300g 豆腐被当成 300g 大豆。
            factor = float(entry.get("soy_equiv", 1.0)) if grp == "soy_nuts" else 1.0
            groups[grp] += grams * factor
    # 烹调用油/盐：按 2 人份整盘估算，随份数缩放；结果里写明 assumption。
    oil_g = DISH_OIL_G * scale
    salt_g = DISH_SALT_G * scale
    totals["kcal"] += oil_g * 8.99
    totals["fat"] += oil_g * 0.999
    totals["sodium"] += salt_g * SALT_SODIUM_MG_PER_G
    rel = float(nd.ESTIMATE_REL_RANGE)
    low = {k: totals[k] * (1.0 - rel) for k in nd.NUTRIENT_KEYS}
    high = {k: totals[k] * (1.0 + rel) for k in nd.NUTRIENT_KEYS}
    per_serving = {k: totals[k] / servings for k in nd.NUTRIENT_KEYS}
    per_low = {k: low[k] / servings for k in nd.NUTRIENT_KEYS}
    per_high = {k: high[k] / servings for k in nd.NUTRIENT_KEYS}
    return {
        "dish": name, "servings": servings, "ingredients": ingredients,
        "missing": missing, "known": not missing,
        "totals": {k: _round(v) for k, v in totals.items()},
        "low": {k: _round(v) for k, v in low.items()},
        "high": {k: _round(v) for k, v in high.items()},
        "per_serving": {k: _round(v) for k, v in per_serving.items()},
        "per_serving_low": {k: _round(v) for k, v in per_low.items()},
        "per_serving_high": {k: _round(v) for k, v in per_high.items()},
        "groups": {k: _round(v) for k, v in groups.items()},
        "added": {"oil_g": _round(oil_g, 0), "salt_g": _round(salt_g, 1)},
        "confidence": "estimated", "range_rel": rel,
        "disclaimer": nd.REFERENCE["disclaimer"],
    }


def _nutrient_status(key: str, ratio: float) -> str:
    if key == "sodium":
        return "偏高" if ratio > 1.0 else "适中"
    if key == "kcal":
        if ratio < 0.75:
            return "偏低"
        return "偏高" if ratio > _HIGH_TOL else "接近"
    if ratio < _TOL:
        return "不足"
    return "充足" if ratio > _HIGH_TOL else "接近"


def _group_status(actual: float, min_target: float, max_target: float) -> str:
    if actual <= 0:
        return "未记录"
    if actual < min_target * _TOL:
        return "不足"
    if actual > max_target * _HIGH_TOL:
        return "偏高"
    return "接近"


def summarize(entries, members, *, date: str | None = None) -> dict:
    """汇总某日（或全部传入条目）的摄入、区间与参考目标对比。

    `entries` 是已持久化的饮食记录（含 `nutrition.totals` / `groups`）；
    若传 `date`，只统计 `entry["date"] == date` 的记录。
    """
    all_rows = [e for e in (entries or []) if isinstance(e, dict)]
    if date is not None:
        rows = [e for e in all_rows if str(e.get("date") or "") == str(date)]
    else:
        rows = all_rows
    totals = _empty_totals()
    low = _empty_totals()
    high = _empty_totals()
    groups = {g: 0.0 for g in nd.GROUP_TARGETS}
    dishes: list[dict] = []
    for e in rows:
        nut = e.get("nutrition") if isinstance(e.get("nutrition"), dict) else {}
        t = nut.get("totals") if isinstance(nut.get("totals"), dict) else {}
        lo = nut.get("low") if isinstance(nut.get("low"), dict) else {}
        hi = nut.get("high") if isinstance(nut.get("high"), dict) else {}
        for key in nd.NUTRIENT_KEYS:
            val = _safe_num(t.get(key))
            totals[key] += val
            low[key] += _safe_num(lo.get(key), val)
            high[key] += _safe_num(hi.get(key), val)
        grp = e.get("groups") if isinstance(e.get("groups"), dict) else {}
        for g in groups:
            groups[g] += _safe_num(grp.get(g))
        dishes.append({
            "id": str(e.get("id") or ""),
            "dish": str(e.get("dish") or "未命名菜品"),
            "servings": _safe_num(e.get("servings"), 2.0),
            "date": str(e.get("date") or ""),
            "ts": _safe_num(e.get("ts")),
            "kcal": _round(_safe_num(t.get("kcal"))),
        })
    targets = aggregate_targets(members)
    nutrients: dict[str, dict] = {}
    for key in _LIST_KEYS:
        tgt = float(targets.get("sodium_max" if key == "sodium" else key) or 0.0)
        actual = totals.get(key, 0.0)
        ratio = actual / tgt if tgt > 0 else 0.0
        nutrients[key] = {
            "key": key, "label": nd.NUTRIENT_LABELS[key],
            "unit": nd.NUTRIENT_UNITS[key],
            "actual": _round(actual), "low": _round(low.get(key, actual)),
            "high": _round(high.get(key, actual)),
            "target": _round(tgt), "ratio": _round(ratio, 2),
            "status": _nutrient_status(key, ratio),
        }
    group_rows: dict[str, dict] = {}
    for g, (mn, mx) in nd.GROUP_TARGETS.items():
        tgt_min = float((targets.get("groups") or {}).get(g) or 0.0)
        actual = groups.get(g, 0.0)
        group_rows[g] = {
            "key": g, "label": nd.GROUP_LABELS[g], "unit": "克",
            "actual": _round(actual), "target_min": _round(tgt_min),
            "target_max": _round(tgt_min * mx / mn if mn else 0.0),
            "status": _group_status(actual, tgt_min,
                                    tgt_min * mx / mn if mn else 0.0),
            "note": ("未记录新鲜水果" if g == "fruit" and actual <= 0 else
                     "未记录奶类" if g == "dairy" and actual <= 0 else ""),
        }
    gaps: list[str] = []
    for key in _LIST_KEYS:
        if key == "sodium":
            if nutrients[key]["status"] == "偏高":
                gaps.append("sodium_high")
            continue
        if nutrients[key]["status"] in ("不足", "偏低"):
            gaps.append(key)
    for g in ("veg", "grain", "animal", "soy_nuts", "fruit", "dairy", "tuber"):
        if group_rows[g]["status"] in ("不足", "未记录"):
            gaps.append(g)
    return {
        "date": date, "meals": len(rows), "dishes": dishes,
        "nutrients": nutrients, "groups": group_rows, "gaps": gaps,
        "members": targets["members"], "profile_labels": targets["labels"],
        "targets": targets,
        "range_rel": float(nd.ESTIMATE_REL_RANGE),
        "confidence": "estimated",
        "note": "仅统计已记录餐次；未记录的餐次/水果奶类按 0 计，不代表实际没吃。",
        "disclaimer": nd.REFERENCE["disclaimer"],
        "source_note": nd.REFERENCE["source_note"],
    }


_GAP_REASON = {
    "veg": "补蔬菜", "protein": "补蛋白质", "calcium": "补钙",
    "iron": "补铁", "vitc": "补维C", "fiber": "补纤维",
    "soy_nuts": "补豆制品", "animal": "补鱼禽肉蛋", "grain": "补主食",
    "sodium_high": "清淡少盐", "kcal": "补能量", "tuber": "补薯类",
}


def _allowed_recipes(recipes, avoid_tags=(), avoid_ingredients=()) -> list[dict]:
    recs = list(recipes if recipes is not None else cooking.load_recipes())
    # 借用 cooking.recommend 的忌口过滤 + 全部食材命中，拿到允许的菜谱全集。
    all_ings = sorted(cooking.known_ingredients(recs))
    try:
        allowed = cooking.recommend(
            all_ings, avoid_tags=avoid_tags, top_k=max(1, len(recs)),
            recipes=recs, max_sim=1.0, avoid_ingredients=avoid_ingredients)
    except Exception:  # noqa: BLE001 — 过滤失败时退回基础列表，不让推荐崩
        allowed = [{"name": r.get("name", ""), "needs": r.get("needs", []),
                    "tags": r.get("tags", []), "mins": r.get("mins", 15),
                    "steps": r.get("steps", []), "timers": r.get("timers", [])}
                   for r in recs]
    by_name = {str(r.get("name") or ""): r for r in recs if isinstance(r, dict)}
    out: list[dict] = []
    for r in allowed:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        src = by_name.get(str(r.get("name")))
        if src is None:
            continue
        merged = dict(r)
        merged["needs"] = list(src.get("needs") or r.get("needs") or [])
        merged["steps"] = list(src.get("steps") or r.get("steps") or [])
        merged["timers"] = list(src.get("timers") or r.get("timers") or [])
        merged["tags"] = list(src.get("tags") or r.get("tags") or [])
        merged["mins"] = src.get("mins", r.get("mins", 15))
        out.append(merged)
    return out


def gap_recommendations(summary: dict, *, available=None, avoid_tags=(),
                        avoid_ingredients=(), exclude=(), top_k: int = 3,
                        recipes=None) -> list[dict]:
    """按当天缺口从菜谱库挑下一顿候选；遵守忌口，避开刚吃过的菜。"""
    gaps = [str(g) for g in (summary.get("gaps") or [])] if isinstance(summary, dict) else []
    if not gaps:
        gaps = ["protein", "veg"]
    gap_set = set(gaps)
    recs = _allowed_recipes(recipes, avoid_tags, avoid_ingredients)
    avail = {cooking.normalize_ingredient(x) for x in (available or [])
             if str(x or "").strip()}
    excluded = {str(x or "").strip() for x in (exclude or []) if str(x or "").strip()}
    targets = (summary.get("targets") if isinstance(summary, dict) else {}) or {}
    max_kcal = max(1.0, _safe_num(targets.get("kcal"), 1850.0))
    scored: list[dict] = []
    for rec in recs:
        name = str(rec.get("name") or "").strip()
        if not name or name in excluded:
            continue
        est = estimate_recipe(rec, servings=2.0)
        if est.get("confidence") == "unknown":
            continue
        ps = est["per_serving"]
        grp = est["groups"]
        # 每份食物组取半盘估算（一顿通常 1 人份主菜 + 配菜）
        score = 0.0
        reasons: list[str] = []
        if "veg" in gap_set:
            veg_score = min(1.0, (grp.get("veg", 0.0) / 2.0) / 150.0)
            score += 2.2 * veg_score
            if veg_score >= 0.35:
                reasons.append("补蔬菜")
        if "protein" in gap_set or "animal" in gap_set:
            pr_score = min(1.0, ps.get("protein", 0.0) / 25.0)
            score += 2.0 * pr_score
            if pr_score >= 0.35:
                reasons.append("补蛋白质")
        if "calcium" in gap_set:
            ca_score = min(1.0, ps.get("calcium", 0.0) / 200.0)
            score += 1.8 * ca_score
            if ca_score >= 0.35:
                reasons.append("补钙")
        if "iron" in gap_set:
            fe_score = min(1.0, ps.get("iron", 0.0) / 4.0)
            score += 1.5 * fe_score
            if fe_score >= 0.35:
                reasons.append("补铁")
        if "vitc" in gap_set:
            vc_score = min(1.0, ps.get("vitc", 0.0) / 30.0)
            score += 1.6 * vc_score
            if vc_score >= 0.35:
                reasons.append("补维C")
        if "fiber" in gap_set:
            fib_score = min(1.0, ps.get("fiber", 0.0) / 6.0)
            score += 1.2 * fib_score
            if fib_score >= 0.35:
                reasons.append("补纤维")
        if "soy_nuts" in gap_set and grp.get("soy_nuts", 0.0) > 0:
            score += 1.5 * min(1.0, (grp.get("soy_nuts", 0.0) / 2.0) / 20.0)
            reasons.append("补豆制品")
        if "sodium_high" in gap_set:
            # 钠偏高时优先低钠、清淡菜（蒸/汤/素）
            na = ps.get("sodium", 0.0)
            score += 1.5 * max(0.0, 1.0 - na / 700.0)
            if na <= 650:
                reasons.append("清淡少盐")
        # 与现有食材匹配高者优先（但不当成硬门槛，允许提示缺什么）
        needs = [str(x) for x in (rec.get("needs") or [])]
        norm_needs = {cooking.normalize_ingredient(x) for x in needs}
        if avail:
            hit = len(norm_needs & avail) / max(1, len(norm_needs))
            score += 1.4 * hit
            missing = [x for x in needs
                       if cooking.normalize_ingredient(x) not in avail]
            score -= 1.1 * len(missing)
            if not missing:
                score += 2.5  # 现有食材能直接做优先，避免“还缺两样”压过可做菜
        else:
            hit = 0.0
            missing = list(needs)
        # 份量能量不要超过一餐合理上限（避免推荐高油高热量“补缺口”）
        if ps.get("kcal", 0.0) > max_kcal / 2.2:
            score -= 0.6
        # 轻微多样性：短时间可做的优先，但不过度压过营养适配
        score += 0.15 * max(0.0, 1.0 - _safe_num(rec.get("mins"), 20.0) / 60.0)
        scored.append({
            "name": name, "score": round(score, 3),
            "needs": needs, "missing": missing, "hit": round(hit, 2),
            "tags": list(rec.get("tags") or []),
            "mins": rec.get("mins", 15),
            "per_serving": ps,
            "reasons": list(dict.fromkeys(reasons))[:3] or ["均衡搭配"],
        })
    scored.sort(key=lambda x: (-x["score"], x["mins"], x["name"]))
    if avail:
        matched = [x for x in scored if x["hit"] >= 0.5]
        if matched:
            scored = matched
    return scored[:max(1, int(top_k or 3))]


def format_summary(summary: dict, *, compact: bool = False) -> str:
    """把汇总转成可直接播报/显示的中文；始终带“粗估”边界。"""
    if not isinstance(summary, dict):
        return "还没有营养汇总。"
    n = summary.get("meals", 0)
    if not n:
        return "今天还没有饮食记录。做完菜说「开饭」或「记一下这顿」，我再按参考摄入帮你看缺口。"
    nut = summary.get("nutrients") or {}
    grp = summary.get("groups") or {}
    kcal = nut.get("kcal", {})
    pro = nut.get("protein", {})
    veg = grp.get("veg", {})
    line1 = (f"今天已记{n}顿，粗估约{int(round(kcal.get('actual', 0)))}千卡"
             f"（{int(kcal.get('low', 0))}～{int(kcal.get('high', 0))}，±30%）。")
    line2 = (f"蛋白质约{pro.get('actual', 0):g}/{pro.get('target', 0):g}克"
             f"（{pro.get('status', '')}），"
             f"蔬菜约{veg.get('actual', 0):g}克（目标{veg.get('target_min', 0):g}～"
             f"{veg.get('target_max', 0):g}克，{veg.get('status', '')}）。")
    gaps = []
    for key in ("calcium", "iron", "vitc", "fiber"):
        row = nut.get(key) or {}
        if row.get("status") == "不足":
            gaps.append(f"{row.get('label', key)}约{row.get('actual', 0):g}/{row.get('target', 0):g}{row.get('unit', '')}")
    sodium = nut.get("sodium") or {}
    if sodium.get("status") == "偏高":
        gaps.append(f"钠约{sodium.get('actual', 0):g}{sodium.get('unit', '')}偏高")
    if compact:
        return (f"今日粗估：{int(round(kcal.get('actual', 0)))}千卡 · "
                f"蛋白{pro.get('actual', 0):g}/{pro.get('target', 0):g}g · "
                f"蔬菜{veg.get('actual', 0):g}g")
    tail = ""
    if gaps:
        tail = "缺口：" + "；".join(gaps[:3]) + "。"
    tail += "可按缺口说「还能吃什么」；只统计已记录餐次，不是医疗建议。"
    return line1 + line2 + tail


def format_meals(entries: list[dict]) -> str:
    """列出已记录餐次（按时间先后）。"""
    rows = [e for e in (entries or []) if isinstance(e, dict)]
    if not rows:
        return "还没有饮食记录。做完菜说「开饭」或「记一下这顿」，我再记。"
    names = [f"{e.get('dish', '菜品')}（{_safe_num(e.get('servings'), 2):g}人份）"
             for e in rows]
    return "已记：" + "、".join(names[:8]) + ("。" if len(names) <= 8 else " 等。")


def format_recommendations(recs: list[dict], *, prefix: str = "") -> str:
    if not recs:
        return "菜谱库里暂时没有合适的下一顿候选；可以换点食材或说「今天吃什么」。"
    parts = []
    for r in recs[:3]:
        why = "、".join(r.get("reasons") or [])
        missing = r.get("missing") or []
        tail = f"还缺{'、'.join(missing[:2])}" if missing else "食材齐"
        parts.append(f"{r.get('name')}（{why}，{tail}）")
    return (prefix or "按今天的缺口，下一顿可优先：") + "；".join(parts) + "。"