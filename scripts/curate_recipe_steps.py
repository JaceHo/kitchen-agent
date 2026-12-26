#!/usr/bin/env python3.12
"""修整 legacy / cookery 菜谱的器具话术与漏写时长（默认 dry-run，--apply 才写盘）。

只处理明确列出的菜谱，逐条保留原有食材与用量；
不伪造来源，不批量重写其它菜谱。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECIPES = ROOT / "kitchen" / "recipes.json"

# 料理机（主锅 / Varoma / 速度档）话术 → 普通锅灶可执行步骤
STEP_REWRITES: dict[str, list[str]] = {
    "芦笋炒虾仁": [
        "虾仁去虾线开背，洗净沥水备用",
        "锅中加入 20克油，下 2瓣蒜片，中火炒香约 30 秒",
        "加入虾仁 200克、料酒 10克，大火翻炒约 2 分钟至变色",
        "加入芦笋 250克、盐 2克、生抽 5克，大火翻炒约 2 分钟",
        "出锅前 30 秒加入切好的彩椒，翻炒均匀后装盘享用",
    ],
    "辣炒鱿鱼": [
        "将料酒、水和姜片放入锅中，大火煮沸",
        "加入鱿鱼，煮至卷曲断生",
        "用漏勺捞出鱿鱼沥干水分，拣出姜片",
        "锅洗净烧干，倒油，下蒜末爆香",
        "加入姜、葱、洋葱和红辣椒酱炒出香味",
        "加入焯好的鱿鱼、糖和生抽翻炒均匀",
        "翻炒至鱿鱼均匀裹上酱汁后盛盘，撒上香菜即可",
    ],
    "酸辣鸡爪": [
        "鸡爪剪去指甲，冲洗干净；柠檬切片备用",
        "小米辣、美人椒（可选）、大蒜、老姜切碎（不用太碎），放入碗中",
        "加入 100克生抽、100克清水和柠檬片",
        "小火把酱汁煮开，备用",
        "鸡爪冷水下锅，加水没过，加料酒煮 15 分钟去腥，捞出沥干",
        "酱汁煮好后放入鸡爪，一起再煮 15 分钟，关火放凉即可",
    ],
    # 定时器指向的步骤原本没写时长，补上 3 分钟并收拢末尾 5 字步
    "羊肉炖萝卜": [
        "羊肉切块泡去血水，冷水下锅焯水",
        "萝卜切块，粉条用温水泡软",
        "热油炒香葱姜，下羊肉翻炒",
        "加清水没过羊肉，小火炖 40 分钟",
        "加入萝卜块再炖 15 分钟",
        "放入粉条煮 3 分钟至软，加盐和胡椒粉调味",
        "关火，撒香菜后出锅",
    ],
}

MINS_PATCH: dict[str, int] = {
    # 原值 6 分钟小于原定时器总和（3+3+2.5 分钟），也覆盖不了备菜
    "芦笋炒虾仁": 15,
}


def apply(recipes_path: Path = RECIPES, write: bool = False) -> dict:
    data = json.loads(recipes_path.read_text())
    recipes = {r["name"]: r for r in data["recipes"]}
    changed = []
    for name, steps in STEP_REWRITES.items():
        recipe = recipes[name]
        if recipe["steps"] != steps:
            recipe["steps"] = steps
            # 旧 timers 的下标基于旧步骤，清空后由 enrich_recipe_timers.py 重建
            recipe.pop("timers", None)
            changed.append(name)
        if name in MINS_PATCH and recipe["mins"] != MINS_PATCH[name]:
            recipe["mins"] = MINS_PATCH[name]
            if name not in changed:
                changed.append(name)
    if write and changed:
        recipes_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return {"changed": changed, "rewritten": len(STEP_REWRITES), "mins_patched": len(MINS_PATCH)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="写回 kitchen/recipes.json")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    result = apply(write=args.apply)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"changed={len(result['changed'])} rewrites={result['rewritten']} mins={result['mins_patched']} (dry-run={not args.apply})")


if __name__ == "__main__":
    main()