#!/usr/bin/env python3
"""本地冒烟：单点感知（真实模型）+ 巡检编排（stub）。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.actions import DEFAULT_SINKS, run
from sentinel.events import Event, append_event
from sentinel.patrol import patrol
from sentinel.vision import analyze_image

IMG = sys.argv[1] if len(sys.argv) > 1 else \
    str(Path.home() / "cowork/scratch/pinecam-spark/prototype/scene.jpg")

if not Path(IMG).exists():
    raise SystemExit(f"找不到测试图片: {IMG}")

# 1) 真实模型：一帧 -> 结构化判定
verdict = analyze_image(IMG)
print(json.dumps(verdict, ensure_ascii=False, indent=2))
assert "scene" in verdict and "hazards" in verdict, "输出结构不完整"

top = max(verdict["hazards"], key=lambda h: h.get("score", 0),
          default={"item": "无", "confidence": "低", "score": 0})
ev = Event(ts=__import__("time").time(), source="vision", position="kitchen",
           scene=verdict.get("scene", ""), hazard=top.get("item", ""),
           confidence=top.get("confidence", "低"), score=top.get("score", 0),
           verdict=verdict, evidence=IMG)
ev.actions = run(ev, DEFAULT_SINKS)
append_event("/tmp/homesentry-smoke.jsonl", ev)

# 2) 巡检编排（stub，验证流程骨架）
def cap(point):
    return point["id"]

def ana(_frame):
    return {"scene": "测试点位", "hazards": [
        {"item": "测试隐患", "confidence": "高", "score": 0.9}], "normal": False}

rep = patrol(cap, ana, DEFAULT_SINKS, log_path="/tmp/homesentry-patrol.jsonl")
assert rep["points"] == 5 and rep["abnormal"], "巡检报告不完整"
print("patrol:", rep["summary"])
print("OK")
