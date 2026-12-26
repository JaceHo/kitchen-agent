#!/usr/bin/env python3
"""119 道 ZaoLing 原创菜谱的 clean-room 重写应用器（默认 dry-run）。

- 仅处理非 HowToCook 的菜谱，保留 name/needs/extra_needs/tags/mins 契约；
- 用 `scripts/original_rewrites.py` 的原创步骤替换，并按新步骤重建 timers；
- 写入 provenance：`_src=zaoling-original`、`source_type=project-original`、
  `license=ZaoLing-Original-1.0`；不保留任何第三方 UGC URL/旧文案；
- 44 道 HowToCook(Unlicense) 菜谱由 `scripts/fetch_howtocook.py` 独立维护。

Usage:
  python3 scripts/rebuild_original_recipes.py            # 预览
  python3 scripts/rebuild_original_recipes.py --apply    # 写入
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.fetch_howtocook import build_timers  # noqa: E402
from scripts.original_rewrites import NEEDS_PATCHES, REWRITES, TIMERS_PATCHES  # noqa: E402
from scripts.validate_recipes import check  # noqa: E402

RECIPES_PATH = ROOT / "kitchen/recipes.json"


def apply(doc: dict, write: bool = False) -> dict:
    recipes = doc["recipes"]
    non_htc = [r for r in recipes if r.get("_src") != "howtocook"]
    missing = [r["name"] for r in non_htc if r["name"] not in REWRITES]
    extra = [n for n in REWRITES if n not in {r["name"] for r in recipes}]
    if missing or extra:
        raise ValueError(f"rewrites mismatch: missing={missing[:5]} extra={extra[:5]}")
    changed = []
    for r in non_htc:
        steps = list(REWRITES[r["name"]])
        timers = ([dict(t) for t in TIMERS_PATCHES[r["name"]]]
                  if r["name"] in TIMERS_PATCHES else build_timers(steps))
        if r.get("steps") != steps or r.get("timers") != timers:
            changed.append(r["name"])
        r["steps"] = steps
        r["timers"] = timers
        r.pop("source", None)
        r.pop("source_title", None)
        r.pop("source_adaptation", None)
        patch = NEEDS_PATCHES.get(r["name"], {})
        for field in ("needs", "extra_needs"):
            if field not in patch and f"drop_{field}" not in patch:
                continue
            vals = list(r.get(field) or [])
            drops = set(patch.get(f"drop_{field}", []))
            vals = [x for x in vals if x not in drops]
            for ing in patch.get(field, []):
                if ing not in vals:
                    vals.append(ing)
            r[field] = vals
        r["_src"] = "zaoling-original"
        r["source_type"] = "project-original"
        r["license"] = "ZaoLing-Original-1.0"
    bad = [(r["name"], check(r)) for r in recipes if check(r)]
    if bad:
        raise ValueError(f"validator rejected: {bad[:5]}")
    if write and changed:
        RECIPES_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
    return {"changed": changed, "original": len(non_htc), "recipes": len(recipes)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    doc = json.loads(RECIPES_PATH.read_text(encoding="utf-8"))
    out = apply(doc, write=args.apply)
    print(f"[rebuild-original] recipes={out['recipes']} original={out['original']} "
          f"changed={len(out['changed'])} applied={args.apply}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
