#!/usr/bin/env python3
"""dev 演示：饮食记忆/营养粗估/缺口推荐闭环（不依赖硬件）。

用法：
  python3 scripts/diet_memory_demo.py [--out data/diet_memory.dev.json]

流程（全部通过 DietDialogue 口令驱动，不直接算营养）：
1. 问今天营养（空态）；
2. 记一顿西红柿炒鸡蛋 → 问今天营养 → 还能吃什么；
3. 加一个老人 → 营养档案；
4. 改成1人份 → 查今天吃了什么 → 删除上一顿 → 清空饮食记录。
输出每一步意图、回复、事件与链校验，供 evals/文档复算。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import diet_dialogue, diet_memory  # noqa: E402


def run_demo(base_dir: str | Path | None = None) -> dict:
    tmp = None
    if base_dir is None:
        tmp = tempfile.TemporaryDirectory(prefix="kitchen-diet-demo-")
        base = Path(tmp.name)
    else:
        base = Path(base_dir)
        base.mkdir(parents=True, exist_ok=True)
    memory = diet_memory.DietMemory(base / "diet_log.jsonl")
    dialogue = diet_dialogue.DietDialogue(memory)
    steps = []

    def ask(text, **ctx):
        res = dialogue.handle(text, **ctx)
        steps.append({
            "text": text, "intent": res.get("intent"),
            "event": res.get("event"), "changed": res.get("changed"),
            "reply": res.get("reply"),
            "members": memory.members(),
            "entries": len(memory.entries()),
            "chain_ok": memory.verify().get("ok"),
        })
        return res

    ask("今天营养怎么样")
    ask("记一下这顿 西红柿炒鸡蛋")
    ask("今天营养怎么样")
    ask("还能吃什么", ingredients=["青菜", "豆腐"])
    ask("加一个老人")
    ask("营养档案")
    ask("改成1人份")
    ask("今天吃了什么")
    ask("删除上一顿")
    ask("清空饮食记录")
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "host": "dev",
        "steps": steps,
        "final": {
            "entries": len(memory.entries()),
            "verify": memory.verify(),
            "storage": memory.describe_storage(),
        },
    }
    if tmp is not None:
        tmp.cleanup()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    out = run_demo()
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {p}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())