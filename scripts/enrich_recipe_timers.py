#!/usr/bin/env python3
"""给现有菜谱补齐「步骤里写明确定时长」的 timers（默认 dry-run，--apply 才写盘）。

只处理当前没有 timers 的菜谱：复用 HowToCook 导入器的 build_timers 规则——
一步里恰好出现一个 60–3600 秒的确定时长（跳过 3-5 分钟这类区间），最多 3 个。
不编造时间、不改步骤文本；已有 timers 的菜谱保持原样。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.fetch_howtocook import build_timers  # noqa: E402
from scripts.validate_recipes import check  # noqa: E402

RECIPES_PATH = ROOT / "kitchen" / "recipes.json"


def plan(recipes: list[dict]) -> list[dict]:
    updates = []
    for r in recipes:
        if r.get("timers"):
            continue
        timers = build_timers(r.get("steps", []))
        if not timers:
            continue
        updates.append({
            "name": r["name"],
            "timers": timers,
            "steps": len(r.get("steps", [])),
            "_src": r.get("_src") or ("url" if str(r.get("source", "")).startswith("http") else ""),
        })
    return updates


def apply_updates(recipes: list[dict], updates: list[dict]) -> None:
    by_name = {u["name"]: u for u in updates}
    for r in recipes:
        u = by_name.get(r["name"])
        if u is None:
            continue
        r["timers"] = [dict(t) for t in u["timers"]]
        err = check(r)
        if err:
            raise ValueError(f"check failed after timers for {r['name']}: {err}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    data = json.loads(RECIPES_PATH.read_text(encoding="utf-8"))
    recipes = data["recipes"]
    updates = plan(recipes)
    before = sum(1 for r in recipes if r.get("timers"))
    if args.apply and updates:
        apply_updates(recipes, updates)
        RECIPES_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    after = sum(1 for r in recipes if r.get("timers")) if args.apply else before
    out = {
        "recipes": len(recipes),
        "with_timers_before": before,
        "updated": len(updates),
        "with_timers_after": after + (0 if args.apply else len(updates)),
        "updates": updates,
        "applied": bool(args.apply),
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"[timers] recipes={out['recipes']} with_timers={out['with_timers_before']} "
              f"updated={out['updated']} -> {out['with_timers_after']}")
        for u in updates:
            print(f"  - {u['name']}: {u['timers']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())