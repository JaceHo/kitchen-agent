#!/usr/bin/env python3
"""事件回放器 —— 无板演示时证明「过程可查」。

输入：已落盘的 events.jsonl（感知→判断→处置的证据链）。
行为：不接触硬件、不调用模型，仅用日志中的判定重放分级处置表
（`actions.ACTIONS`），打印「判定 → 动作」对照。
默认 dry-run：动作只进 console sink，不发真实推送。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .actions import ACTIONS, DEFAULT_SINKS, run, tier_of
from .events import Event, read_events, verify_chain


def replay(log_path: str | Path, sinks: dict | None = None,
           verbose: bool = True) -> list[dict]:
    """重放整条事件链，返回每条的「判定→动作」行。"""
    chain = verify_chain(log_path)
    events = read_events(log_path)
    sinks = sinks or DEFAULT_SINKS
    rows = []
    for e in events:
        ev = Event(**e)
        planned = ACTIONS[tier_of(getattr(ev, "score", 0.0))]
        done = run(ev, sinks)
        row = {
            "ts": ev.ts,
            "source": ev.source,
            "position": ev.position,
            "hazard": ev.hazard,
            "score": ev.score,
            "tier": tier_of(ev.score),
            "planned": planned,
            "executed": done,
            "hash": ev.hash[:12],
        }
        rows.append(row)
        if verbose:
            print(f"[{row['hash']}] {ev.source:<5} {ev.position:<7} "
                  f"{ev.hazard or '-':<8} score={ev.score:.2f}→{row['tier']:<4} "
                  f"计划{planned} 实际{done}")
    if verbose:
        state = "ok" if chain["ok"] else f"BROKEN@{chain['broken_at']}"
        print(f"—— 共 {len(rows)} 条 · 哈希链 {state}")
    return rows


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="回放 events.jsonl 的处置链")
    ap.add_argument("log", help="事件日志路径")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而非表格")
    args = ap.parse_args()
    if args.json:
        # --json 是机器可读出口：动作只记录不打印，stdout 保纯 JSON（探针 Z3 修）
        quiet = {k: (lambda m: None) for k in DEFAULT_SINKS}
        rows = replay(args.log, sinks=quiet, verbose=False)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        replay(args.log)
