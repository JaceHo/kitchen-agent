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
    # 以下 15 道 legacy-unknown：不编造精确克数，只把 4–6 字碎片步补成可执行整句
    "干煸豆角": [
        "豆角掐成段，洗净后彻底沥干水分",
        "锅中放油，中火把豆角煸到表皮起皱后盛出",
        "锅中留底油，下蒜末和干辣椒爆香",
        "倒回豆角，加盐和糖翻炒均匀",
    ],
    "蒜蓉青菜": [
        "青菜掰开洗净，充分沥干水分",
        "热锅放油，下蒜末爆香",
        "放入青菜，大火快速翻炒至断生",
        "加盐翻炒均匀，立即出锅装盘",
    ],
    "清炒油麦菜": [
        "油麦菜洗净切段，沥干水分",
        "热锅放油，下蒜片爆香",
        "放入油麦菜，大火快炒至断生",
        "加盐翻炒均匀，出锅装盘",
    ],
    "家常豆腐": [
        "豆腐切厚片，锅中放油煎到两面金黄盛出",
        "锅中留底油，下青椒和蒜片炒香",
        "倒入煎好的豆腐，加生抽和糖调味",
        "轻轻翻匀，让豆腐裹上汤汁后出锅",
    ],
    "可乐排骨": [
        "排骨冷水下锅焯水，捞出洗净沥干",
        "锅中放油，排骨下锅煎至表面微黄",
        "倒入可乐没过排骨，加生抽和姜片大火煮开",
        "转小火烧 25 分钟，开盖收汁至浓稠",
    ],
    "木须肉": [
        "鸡蛋打散，热油炒散后盛出备用",
        "猪里脊切片上浆，下锅滑熟盛出",
        "锅中留底油，下木耳和黄瓜片炒香",
        "倒回鸡蛋和肉片，加盐翻炒均匀出锅",
    ],
    "葱花摊鸡蛋": [
        "鸡蛋打散，加入葱花和盐搅匀",
        "锅中倒油烧热，倒入鸡蛋液",
        "中小火煎至两面金黄，翻面后出锅",
    ],
    "酱油炒饭": [
        "鸡蛋打散，下热油锅炒散",
        "倒入米饭，中火翻炒至颗粒分明",
        "沿锅边淋入生抽，炒出酱香味",
        "撒上葱花，翻炒均匀后出锅",
    ],
    "蒜蓉生菜": [
        "生菜掰开洗净，充分沥干水分",
        "热锅放油，下蒜末爆香",
        "放入生菜，大火快炒至断生",
        "加盐翻炒均匀，立即出锅装盘",
    ],
    "香煎带鱼": [
        "带鱼段洗净沥干，腌制 10 分钟去腥",
        "两面均匀拍上一层薄粉",
        "锅中放油，中小火煎至两面焦黄",
        "出锅后撒椒盐，或蘸香醋食用",
    ],
    "番茄龙利鱼": [
        "龙利鱼切块，加盐和胡椒粉抓匀腌制",
        "西红柿切块炒出汁，倒入清水煮开",
        "放入鱼块，小火煮 5 分钟",
        "加盐调味，撒上香菜后出锅",
    ],
    "冬瓜排骨汤": [
        "排骨冷水下锅焯水，撇去浮沫后捞出洗净",
        "加姜片和热水没过排骨，小火炖 30 分钟",
        "放入冬瓜块，继续小火炖 10 分钟",
        "加盐和胡椒粉调味，撒葱花后出锅",
    ],
    "菌菇鸡汤": [
        "鸡肉切块冷水下锅焯水，捞出洗净浮沫",
        "鸡块入锅，加香菇、姜片和清水，小火炖 40 分钟",
        "加入枸杞和盐，搅匀后即可出锅",
    ],
    "土豆烧鸡块": [
        "鸡肉切块冷水下锅焯水，捞出洗净沥干",
        "锅中放油和糖炒出糖色，下鸡块翻匀上色",
        "加生抽、料酒和热水没过鸡块，烧 15 分钟",
        "加入土豆块再烧 10 分钟，开大火收汁",
    ],
    "蛋炒面": [
        "面条煮到八分熟，捞出过凉水沥干",
        "锅中放油，鸡蛋打散后炒散盛出",
        "锅中下豆芽、葱花和面条翻炒",
        "加生抽和老抽，翻炒均匀后出锅",
    ],
}

# 只需替换个别薄步骤的 URL / cookery1 菜谱
STEP_PATCHES: dict[str, dict[int, str]] = {
    "青椒塞肉": {6: "开大火收汁至浓稠，关火出锅"},
    "咸蛋黄焗南瓜": {5: "加入盐调味，翻炒均匀", 7: "淋上香油，翻匀后出锅装盘"},
    "排骨菠菜汤": {6: "加盐调味，搅匀后关火"},
    "冬瓜烧山药": {8: "翻炒均匀后出锅装盘"},
    "丝瓜炒鸡蛋": {6: "翻炒均匀后出锅装盘"},
    "平菇炒鸡蛋": {4: "倒入平菇，大火翻炒至出水变软"},
    "芹菜炒香干": {2: "香干切成细条备用", 4: "放入香干，大火翻炒均匀"},
    "苦瓜炒鸡蛋": {3: "加入蒜末，搅匀成蛋液"},
    "干煸豇豆": {3: "放入豇豆，中火翻炒", 5: "加盐调味，翻炒均匀"},
    "香芋炖鸡块": {7: "撒上葱花，关火出锅上桌"},
    "清炒荷兰豆": {5: "翻炒均匀后出锅装盘"},
    "香脆炸馒头片": {1: "馒头切成厚片，摊开放凉"},
    "清炒平菇": {4: "盖上锅盖，中火焖 2 分钟"},
    "凉拌苦瓜": {5: "充分搅拌均匀后装盘"},
    "秋葵蒸鸡蛋": {1: "秋葵洗净，切成小圈备用", 3: "蛋液过滤到炖盅中", 4: "放入蒸锅，隔水蒸 7 分钟"},
    "紫菜虾皮汤": {2: "加入虾皮一起煮开"},
    "清炒胡萝卜丝": {2: "热锅放油，下蒜末爆香"},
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
        if recipe.get("_src") == "zaoling-original":
            continue  # 2026-12-26：119 道已 clean-room 重写，旧补丁退役
        if recipe["steps"] != steps:
            recipe["steps"] = steps
            # 旧 timers 的下标基于旧步骤，清空后由 enrich_recipe_timers.py 重建
            recipe.pop("timers", None)
            changed.append(name)
        if name in MINS_PATCH and recipe["mins"] != MINS_PATCH[name]:
            recipe["mins"] = MINS_PATCH[name]
            if name not in changed:
                changed.append(name)
    for name, patches in STEP_PATCHES.items():
        recipe = recipes.get(name)
        if not recipe or recipe.get("_src") == "zaoling-original":
            continue
        steps = list(recipe["steps"])
        touched = False
        for idx, text in patches.items():
            if 1 <= idx <= len(steps) and steps[idx - 1] != text:
                steps[idx - 1] = text
                touched = True
        if touched:
            recipe["steps"] = steps
            # 旧 timers 下标可能因语义修整而变化，交给 enrich_recipe_timers.py 重建
            recipe.pop("timers", None)
            if name not in changed:
                changed.append(name)
    if write and changed:
        recipes_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return {"changed": changed, "rewritten": len(STEP_REWRITES), "patched": len(STEP_PATCHES), "mins_patched": len(MINS_PATCH)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="写回 kitchen/recipes.json")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    result = apply(write=args.apply)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"changed={len(result['changed'])} rewrites={result['rewritten']} patches={result['patched']} mins={result['mins_patched']} (dry-run={not args.apply})")


if __name__ == "__main__":
    main()