#!/usr/bin/env python3
"""巡检编排：多点位轮询 -> 汇总报告 -> 触发分级处置。

v2 核心变化：从「被动持续监控」改为「一次触发的完整巡检 + 主动语音汇报」。
板上把 capture(point) 换成 CPM Harness 摄像头工具调用即可。
"""
from __future__ import annotations

import time

from .actions import run, tier_of
from .events import Event

CHECK_POINTS = [
    {"id": "stove",  "label": "灶台",   "goal": "明火/余温/锅具干烧", "position": "kitchen"},
    {"id": "sink",   "label": "水龙头", "goal": "未关紧/积水",        "position": "kitchen"},
    {"id": "window", "label": "窗户",   "goal": "未关/异物",          "position": "living"},
    {"id": "outlet", "label": "电器插排", "goal": "待机过热/违规电器", "position": "living"},
    {"id": "door",   "label": "入户门",  "goal": "未锁/门外徘徊/快递", "position": "door"},
]


def capture(point: dict) -> str:
    """取一点位的当前帧（本地原型留空实现，板上接 CPM Harness）。"""
    raise NotImplementedError("板上实现：调用 CPM Harness 摄像头工具")


def summarize(verdicts: list[dict]) -> str:
    """生成一句话巡检报告（板上可换 MiniCPM 文本模型做更自然的总结）。"""
    bad = [v for v in verdicts if not v.get("normal", True)]
    if not bad:
        return "今天家里一切正常。"
    items = "、".join(
        f"{v.get('point_label', '')}{h['item']}"
        for v in bad for h in v.get("hazards", [])[:1]
    )
    return f"巡检发现 {len(bad)} 处需要留意：{items}。"


def patrol(capture_fn, analyze_fn, sinks, log_path=None) -> dict:
    """跑一轮巡检，返回报告；每个异常点位产生一条事件。"""
    verdicts = []
    for point in CHECK_POINTS:
        frame = capture_fn(point)
        v = analyze_fn(frame)
        v["point_label"] = point["label"]
        v["position"] = point["position"]
        verdicts.append(v)
        top = max(v.get("hazards", []), key=lambda h: h.get("score", 0),
                  default={"item": "", "confidence": "低", "score": 0})
        ev = Event(ts=time.time(), source="patrol", position=point["position"],
                   scene=v.get("scene", ""), hazard=top.get("item", ""),
                   confidence=top.get("confidence", "低"), score=top.get("score", 0),
                   verdict=v, evidence=str(frame))
        ev.actions = run(ev, sinks)
        if log_path:
            from .events import append_event
            append_event(log_path, ev)
    report = {"ts": time.time(), "points": len(CHECK_POINTS),
              "abnormal": [v["point_label"] for v in verdicts if not v.get("normal", True)],
              "summary": summarize(verdicts), "detail": verdicts}
    return report


if __name__ == "__main__":
    print([p["id"] for p in CHECK_POINTS])
    print(tier_of(0.9), tier_of(0.6), tier_of(0.2))
