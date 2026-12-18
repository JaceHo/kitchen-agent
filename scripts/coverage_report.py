#!/usr/bin/env python3
"""覆盖报表（可复算）：完全匹配覆盖率 + 演示高频 20 样的逐项道数。

用法：python3 scripts/coverage_report.py
定义「演示高频」= DEMO 清单；改清单即改口径，请同步 COOKING-SKILL §六。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kitchen.cooking import _norm, coverage_stats, load_recipes  # noqa: E402

DEMO = ["西红柿", "鸡蛋", "土豆", "青椒", "五花肉", "豆腐", "鸡翅", "排骨",
        "白菜", "面条", "鸡肉", "牛肉", "虾", "黄瓜", "茄子", "豆角", "胡萝卜",
        "洋葱", "青菜", "金针菇"]


def main() -> int:
    recipes = load_recipes()
    counts: dict[str, int] = {}
    for r in recipes:
        for n in {_norm(x) for x in r["needs"]}:
            counts[n] = counts.get(n, 0) + 1
    st = coverage_stats(recipes)
    ok = [d for d in DEMO if counts.get(_norm(d), 0) >= 2]
    gap = {d: counts.get(_norm(d), 0) for d in DEMO if counts.get(_norm(d), 0) < 2}
    print(f"total={len(recipes)} pool={st['pool']} covered={st['covered']} "
          f"ratio={st['ratio']} underused={len(st['underused'])}")
    print(f"demo_high_freq_ok={len(ok)}/{len(DEMO)} demo_gap={gap}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
