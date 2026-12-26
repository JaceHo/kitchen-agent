#!/usr/bin/env python3
"""菜谱数据质量审计（只读；不修改 recipes.json）。

输出：
  - 覆盖/来源：HowToCook(Unlicense)、zaoling-original(clean-room 原创)、无来源=0
  - 步骤丰富度：步数、字数、量化分量、时间/火候、模糊词、短步骤/元步骤
  - 与 HowToCook（Unlicense，社区精确量化菜谱库）的菜名重合度（可选 --howtocook-tree）
  - 步骤提及但 needs/extra_needs 未列的食材候选（启发式，需人工消歧）

Usage:
  python3 scripts/audit_recipes.py
  python3 scripts/audit_recipes.py --howtocook-tree /tmp/htc_tree.json --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen.cooking import (COMMON_INGREDIENTS, EXTRA_RECIPE_INGREDIENTS,  # noqa: E402
                             PANTRY, _match_norm, _norm, recipe_needs)
from scripts.validate_recipes import (  # noqa: E402
    _COOK_ACTION_RE, check, is_meta_step)

_QTY_RE = re.compile(r"\d|[一二两半三五七八九十]+(?:克|毫升|勺|个|片|块|段|根|只|瓣|碗|杯)")
_TIME_RE = re.compile(
    r"\d+\s*(?:分钟|小时|秒)|[一二三四五六七八九十]+分钟|"
    r"大火|中火|小火|文火|七成热|八成热|六成热|焯水|烧开|煮开")
_VAGUE_RE = re.compile(r"适量|少许|少量|酌情|若干|随意")
_THIN_RE = re.compile(r"备好食材|所有食材备好|首先准备好|^出锅$|^装盘$")
_LEAD_NUM_RE = re.compile(r"^\s*\d+[\.、)]\s*")
_DOMAIN_RE = re.compile(r"https?://([^/]+)/?")


def _provenance(r: dict) -> tuple[str, str]:
    src = r.get("source")
    legacy = r.get("_src")
    if r.get("_src") == "howtocook" or (
            isinstance(src, str) and "Anduin2017/HowToCook" in src):
        return "howtocook", "github.com/Anduin2017/HowToCook"
    if legacy == "legacy-unknown":
        return "legacy_unknown", "legacy-unknown"
    if legacy == "zaoling-original":
        return "zaoling_original", "project-original"
    if isinstance(src, str) and src.startswith("http"):
        m = _DOMAIN_RE.match(src)
        return "url", m.group(1) if m else src
    if isinstance(legacy, str) and legacy:
        return ("cookery" if legacy == "cookery1.csv" else "curated"), legacy
    if isinstance(src, str) and src:
        return "other", src
    return "none", ""


def _howtocook_overlap(recipes: list[dict], tree_path: str) -> dict:
    tree = json.loads(Path(tree_path).read_text(encoding="utf-8"))
    # 兼容 jsDelivr 扁平树（files[].name）与 GitHub live tree（tree[].path）
    raw = tree.get("files") or tree.get("tree") or []
    files = []
    for x in raw:
        f = x.get("path") or x.get("name") or ""
        if ("/dishes/" in f or f.startswith("dishes/")) and f.endswith(".md"):
            files.append(f)
    names: dict[str, list[str]] = {}
    for f in files:
        names.setdefault(PurePosixPath(f).stem, []).append(f)
    ours = {r["name"] for r in recipes}
    exact = sorted(ours & set(names))
    fuzzy = []
    for o in sorted(ours - set(exact)):
        cand = [n for n in names if o in n or n in o]
        if cand:
            fuzzy.append({"ours": o, "howtocook": cand[:3]})
    upgraded = [r["name"] for r in recipes if _provenance(r)[0] == "howtocook"]
    return {
        "dish_md_files": len(files),
        "already_upgraded_count": len(upgraded),
        "already_upgraded": upgraded,
        "unique_names": len(names),
        "exact": exact,
        "exact_count": len(exact),
        "fuzzy": fuzzy,
        "fuzzy_count": len(fuzzy),
        "potential_cover": len(exact) + len(fuzzy),
    }


def audit(recipes: list[dict], howtocook_tree: str | None = None) -> dict:
    steps_all = [(r["name"], i, s) for r in recipes for i, s in enumerate(r.get("steps", []), 1)]
    n_steps = len(steps_all)
    step_texts = [s for _, _, s in steps_all]
    step_lens = sorted(len(s) for s in step_texts)
    prov = Counter()
    domains = Counter()
    prov_examples = {"none": [], "legacy_unknown": []}
    for r in recipes:
        kind, detail = _provenance(r)
        prov[kind] += 1
        if kind == "url":
            domains[detail] += 1
        if kind in prov_examples:
            prov_examples[kind].append(r["name"])

    qty_steps = [s for s in step_texts if _QTY_RE.search(s)]
    time_steps = [s for s in step_texts if _TIME_RE.search(s)]
    vague_steps = [s for s in step_texts if _VAGUE_RE.search(s)]
    thin_steps = [(n, s) for n, _, s in steps_all if len(s.strip()) <= 4 or _THIN_RE.search(s)]
    meta_steps = [(n, i, s) for n, i, s in steps_all if is_meta_step(s) or _THIN_RE.search(s)]
    lead_num = [(n, s) for n, _, s in steps_all if _LEAD_NUM_RE.match(s)]

    recipes_qty = sum(1 for r in recipes
                      if any(_QTY_RE.search(s) for s in r.get("steps", [])))
    recipes_time = sum(1 for r in recipes
                       if any(_TIME_RE.search(s) for s in r.get("steps", [])))
    recipes_vague = sum(1 for r in recipes
                        if any(_VAGUE_RE.search(s) for s in r.get("steps", [])))
    recipes_action = sum(1 for r in recipes
                         if _COOK_ACTION_RE.search(" ".join(r.get("steps", []))))
    steps_per_recipe = [len(r.get("steps", [])) for r in recipes]
    bad = [{"name": r.get("name"), "why": e} for r in recipes if (e := check(r))]
    dup = [n for n, c in Counter(r["name"] for r in recipes).items() if c > 1]

    # 启发式：步骤提到但 needs/extra 未列的池内食材（去除单字/泛词，仍需人工消歧）
    skip = {"油", "盐", "水", "糖", "醋", "姜", "蒜", "葱", "酒", "粉", "蛋", "肉",
            "鱼", "鸡", "虾", "菜", "米", "面", "豆", "瓜", "椒"}
    pool = []
    for x in [i for g in COMMON_INGREDIENTS.values() for i in g] + list(EXTRA_RECIPE_INGREDIENTS):
        if _norm(x) not in {_norm(p) for p in PANTRY} and x not in pool:
            pool.append(x)
    mention_candidates = []
    for r in recipes:
        have = {_match_norm(x) for x in recipe_needs(r)}
        text = " ".join(r.get("steps", []))
        miss = [ing for ing in pool
                if len(ing) >= 2 and ing not in skip and ing not in r["name"]
                and _match_norm(ing) not in have and ing in text]
        if miss:
            mention_candidates.append({"name": r["name"], "steps_mention_not_listed": miss})

    out = {
        "recipes": len(recipes),
        "steps": n_steps,
        "steps_per_recipe": {
            "min": min(steps_per_recipe), "max": max(steps_per_recipe),
            "avg": round(sum(steps_per_recipe) / max(1, len(recipes)), 2),
        },
        "step_chars": {
            "median": step_lens[len(step_lens) // 2] if step_lens else 0,
            "le_6": sum(1 for n in step_lens if n <= 6),
            "le_4": sum(1 for n in step_lens if n <= 4),
            "unique": len(set(step_texts)),
        },
        "richness": {
            "steps_with_qty": len(qty_steps),
            "steps_with_qty_pct": round(100 * len(qty_steps) / max(1, n_steps), 1),
            "recipes_with_qty": recipes_qty,
            "recipes_with_qty_pct": round(100 * recipes_qty / max(1, len(recipes)), 1),
            "steps_with_time_or_heat": len(time_steps),
            "steps_with_time_or_heat_pct": round(100 * len(time_steps) / max(1, n_steps), 1),
            "recipes_with_time_or_heat": recipes_time,
            "recipes_with_time_or_heat_pct": round(100 * recipes_time / max(1, len(recipes)), 1),
            "steps_vague": len(vague_steps),
            "steps_vague_pct": round(100 * len(vague_steps) / max(1, n_steps), 1),
            "recipes_vague": recipes_vague,
            "recipes_action_pct": round(100 * recipes_action / max(1, len(recipes)), 1),
        },
        "provenance": {
            "counts": dict(prov),
            "url_pct": round(100 * prov["url"] / max(1, len(recipes)), 1),
            "howtocook_pct": round(100 * prov["howtocook"] / max(1, len(recipes)), 1),
            "no_source": prov["none"] + prov["legacy_unknown"],
            "no_source_pct": round(100 * (prov["none"] + prov["legacy_unknown"]) / max(1, len(recipes)), 1),
            "domains": dict(domains),
            "no_source_names": prov_examples["none"] + prov_examples["legacy_unknown"],
        },
        "issues": {
            "validator_reject": bad,
            "duplicate_names": dup,
            "meta_or_thin_step_count": len(meta_steps),
            "meta_or_thin_steps": meta_steps,
            "very_short_step_count": len(thin_steps),
            "leading_numbered_steps": len(lead_num),
            "mention_candidates_count": len(mention_candidates),
            "mention_candidates": mention_candidates,
        },
    }
    if howtocook_tree:
        out["howtocook"] = _howtocook_overlap(recipes, howtocook_tree)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--howtocook-tree", default="")
    ap.add_argument("--report", default="")
    args = ap.parse_args()
    data = json.loads((ROOT / "kitchen/recipes.json").read_text(encoding="utf-8"))
    out = audit(data["recipes"], args.howtocook_tree or None)
    if args.json:
        text = json.dumps(out, ensure_ascii=False, indent=2)
    else:
        p = out["provenance"]
        r = out["richness"]
        lines = [
            f"菜谱数={out['recipes']} 步骤数={out['steps']} "
            f"(每道 {out['steps_per_recipe']['min']}-{out['steps_per_recipe']['max']} 步, "
            f"均值 {out['steps_per_recipe']['avg']})",
            f"来源: HowToCook={p['counts'].get('howtocook', 0)} · "
            f"zaoling-original={p['counts'].get('zaoling_original', 0)} · "
            f"URL={p['counts'].get('url', 0)} ({p['url_pct']}%) · "
            f"legacy-unknown={p['counts'].get('legacy_unknown', 0)} · "
            f"无来源合计={p['no_source']} ({p['no_source_pct']}%)",
            f"量化分量: {r['steps_with_qty']}/{out['steps']} 步 ({r['steps_with_qty_pct']}%), "
            f"{r['recipes_with_qty']}/{out['recipes']} 道 ({r['recipes_with_qty_pct']}%)",
            f"时间/火候: {r['steps_with_time_or_heat']}/{out['steps']} 步 "
            f"({r['steps_with_time_or_heat_pct']}%), "
            f"{r['recipes_with_time_or_heat']}/{out['recipes']} 道 "
            f"({r['recipes_with_time_or_heat_pct']}%)",
            f"模糊词(适量/少许/...): {r['steps_vague']}/{out['steps']} 步 "
            f"({r['steps_vague_pct']}%), {r['recipes_vague']} 道",
            f"步骤中位字数={out['step_chars']['median']} · ≤6字={out['step_chars']['le_6']} · "
            f"≤4字={out['step_chars']['le_4']} · 唯一字符串={out['step_chars']['unique']}",
            f"元步骤/过薄步骤={out['issues']['meta_or_thin_step_count']} · "
            f"带序号残留={out['issues']['leading_numbered_steps']} · "
            f"结构校验拒绝={len(out['issues']['validator_reject'])} · 重名={len(out['issues']['duplicate_names'])}",
            f"步骤提及未列食材候选={out['issues']['mention_candidates_count']}",
        ]
        if out.get("howtocook"):
            h = out["howtocook"]
            lines.append(f"HowToCook: {h['dish_md_files']} 个菜谱 md / {h['unique_names']} 个唯一菜名; "
                         f"精确同名 {h['exact_count']} + 近似 {h['fuzzy_count']} "
                         f"= 最多可覆盖 {h['potential_cover']}/{out['recipes']}")
        text = "\n".join(lines)
    print(text)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())