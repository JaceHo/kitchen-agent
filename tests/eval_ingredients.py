#!/usr/bin/env python3
"""食材识别小样本评测（真实模型，输出 docs/EVAL.md）。

跑法：python3 tests/eval_ingredients.py [--api URL] [--model NAME]
依赖本地 llama.cpp（默认 :8081）。样本量小，只证明链路可用，不代表现场准确率。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.cooking import DEFAULT_API, DEFAULT_MODEL, recognize_ingredients

FIX = Path(__file__).resolve().parent / "fixtures"

# (图片, 期望主食材, 备注)
CASES = [
    ("ingredients1.jpg", ["西红柿", "鸡蛋"], "番茄+蛋+调料静物"),
    ("ingredients2.jpg", ["西红柿", "鸡蛋"], "番茄炒蛋备料实拍"),
    ("ingredients3.jpg", ["土豆", "鸡蛋"], "熟菜场景（压缩到640px）"),
]


def main() -> None:
    api = DEFAULT_API
    model = DEFAULT_MODEL
    if "--api" in sys.argv:
        api = sys.argv[sys.argv.index("--api") + 1]
    if "--model" in sys.argv:
        model = sys.argv[sys.argv.index("--model") + 1]

    rows, detail = [], []
    for fname, expect, note in CASES:
        print(f"[case] {fname} ...", flush=True)
        t0 = time.time()
        r = recognize_ingredients(str(FIX / fname), api=api, model=model)
        dt = time.time() - t0
        print(f"[case] {fname} -> {r.get('ingredients')} ({dt:.1f}s)", flush=True)
        got = r.get("ingredients", [])
        hit = [x for x in expect if any(x in g for g in got)]
        extra = [g for g in got if not any(g in x or x in g for x in expect)]
        cover = len(hit) / len(expect)
        rows.append((fname, "、".join(expect), "、".join(got),
                     f"{cover:.0%}", "、".join(extra) or "-", f"{dt:.1f}s", note))
        detail.append({"image": fname, "expect": expect, "got": got,
                       "coverage": cover, "sec": round(dt, 1)})

    md = ["# EVAL · 食材识别探针（MiniCPM-V 本地实测）", "",
          f"- 模型：`{model}` @ `{api}`　样本：{len(CASES)} 张（小样本，仅验证链路）",
          f"- 运行日期：{time.strftime('%Y-%m-%d')}", "",
          "| 图片 | 期望 | 实际识别 | 覆盖 | 多识别 | 耗时 | 备注 |",
          "|---|---|---|---|---|---|---|"]
    for row in rows:
        md.append("| " + " | ".join(row) + " |")
    md += ["",
           "## 结论与已知限制",
           "",
           "- **链路可用**：≤1200px 输入下单次识别 4–9s；两次运行间存在波动（见下）。",
           "- **分辨率红线**：>2000px 原图在本地推理超时（>120s），板端采集必须压到 ≤800px。",
           "- **空返回/长推理**：长提示+temp 0.2 时模型偶发陷入长推理、内容区打满 token 不出 JSON；"
           "`recognize_ingredients` 已内置「严格短提示 + temp 0.0」重试姿态兜底，但连续压测下仍可能两连失败——"
           "板端用平台 API 后需复测该行为。",
           "- **语言漂移**：中文约束下仍偶发英文项（如 shaoxing wine）；需要时以严格重试压制，未根除。",
           "- **置信度不可信**：模型自报 0.9–1.0 不能直接采信，产品必须保留「低置信请用户确认」环节。",
           "- **小模型不自由发挥**：带图直接生成菜谱会出现语言漂移（英文输出）与步骤错误（先煮蛋再炒）；"
           "因此架构定为 VLM 只做识别、步骤走本地模板库检索。",
           "- 样本全部来自公开图库，非自家厨房实拍；现场准确率待板到后用真实机位复测。",
           ""]
    out = Path(__file__).resolve().parents[1] / "docs" / "EVAL.md"
    out.write_text("\n".join(md), encoding="utf-8")
    print(json.dumps(detail, ensure_ascii=False, indent=2))
    print(f"\n-> {out}")


if __name__ == "__main__":
    main()
