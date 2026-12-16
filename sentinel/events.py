#!/usr/bin/env python3
"""事件模型与 JSONL 落盘 —— 满足赛事「过程可查、材料可复现」。

每条事件 = 一次「感知→判断→处置」的完整证据链：
    画面文件 + 模型判定 JSON + 置信度 + 实际动作 + 时间戳。
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Event:
    ts: float
    source: str                 # vision | voice | sensor
    position: str               # kitchen | living | door
    scene: str
    hazard: str = ""
    confidence: str = ""         # 高/中/低
    score: float = 0.0
    verdict: dict = field(default_factory=dict)
    actions: list = field(default_factory=list)
    evidence: str = ""          # 画面文件路径
    note: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def append_event(log_path: str | Path, event: Event) -> None:
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(event.to_json() + "\n")


def read_events(log_path: str | Path) -> list[dict]:
    p = Path(log_path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


if __name__ == "__main__":
    e = Event(ts=time.time(), source="demo", position="kitchen",
              scene="演示", hazard="明火离人", confidence="高")
    append_event("/tmp/homesentry-demo.jsonl", e)
    print(read_events("/tmp/homesentry-demo.jsonl"))
