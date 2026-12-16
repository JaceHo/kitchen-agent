#!/usr/bin/env python3
"""本地冒烟：给一张真实图片，验证感知模块输出可解析的结构化隐患 JSON。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.actions import DEFAULT_SINKS, run
from sentinel.events import Event, append_event
from sentinel.vision import analyze_image

IMG = sys.argv[1] if len(sys.argv) > 1 else \
    str(Path.home() / "cowork/scratch/pinecam-spark/prototype/scene.jpg")

if not Path(IMG).exists():
    raise SystemExit(f"找不到测试图片: {IMG}")

verdict = analyze_image(IMG)
print(json.dumps(verdict, ensure_ascii=False, indent=2))
assert "scene" in verdict and "hazards" in verdict, "输出结构不完整"

# 走一遍「判断→分级处置→落盘」骨架
top = max(verdict["hazards"], key=lambda h: h.get("score", 0),
          default={"item": "无", "confidence": "低", "score": 0})
ev = Event(ts=__import__("time").time(), source="vision", position="kitchen",
           scene=verdict.get("scene", ""), hazard=top.get("item", ""),
           confidence=top.get("confidence", "低"), score=top.get("score", 0),
           verdict=verdict, evidence=IMG)
ev.actions = run(ev, DEFAULT_SINKS)
append_event("/tmp/homesentry-smoke.jsonl", ev)
print("actions:", ev.actions)
print("OK")
