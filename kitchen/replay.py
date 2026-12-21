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
from dataclasses import fields
from pathlib import Path

from .actions import ACTIONS, DEFAULT_SINKS, run, tier_of
from .events import Event, read_events, verify_chain

_EVENT_FIELDS = {f.name for f in fields(Event)}


def _safe_text(v) -> str:
    if isinstance(v, str):
        return v
    if v is None:
        return ""
    return str(v)


def _row_to_event(row: dict) -> Event:
    """旧回放器读新/旧事件（探针 O6）：OTA 后多出的字段忽略，缺的必填字段给中性默认，
    不因 Event(**row) 的 TypeError 让整晚证据链无法回放。"""
    kw = {k: v for k, v in row.items() if k in _EVENT_FIELDS}
    for name, default in (("ts", 0.0), ("source", ""), ("position", ""),
                          ("scene", "")):
        kw.setdefault(name, default)
    # 探针 I2：固件/坏盘行里 hash/source/position 可能是 null 或数字，
    # 旧实现 verbose `:{'<5'}` 与 ev.hash[:12] 直接 TypeError 打崩整晚回放。
    for name in ("source", "position", "scene", "hazard", "confidence",
                 "evidence", "note", "prev_hash", "hash"):
        if name in kw:
            kw[name] = _safe_text(kw[name])
    return Event(**kw)


def _fmt_score(score) -> str:
    try:
        return f"{float(score):.2f}"
    except (TypeError, ValueError):
        return str(score)


def replay(log_path: str | Path, sinks: dict | None = None,
           verbose: bool = True) -> list[dict]:
    """重放整条事件链，返回每条的「判定→动作」行。"""
    chain = verify_chain(log_path)
    events = read_events(log_path)
    # 探针 Y2：调用方显式传空 dict 表示「本次回放不发任何动作」，旧实现
    # `sinks or DEFAULT_SINKS` 把空 dict 当缺省 → 仍真实打印三条告警。
    sinks = DEFAULT_SINKS if sinks is None else sinks
    rows = []
    for e in events:
        if not isinstance(e, dict):
            continue
        ev = _row_to_event(e)
        conf = str(getattr(ev, "confidence", "") or "").strip().lower()
        unknown_conf = conf in ("未知", "unknown")
        tier = "unknown" if unknown_conf else tier_of(getattr(ev, "score", 0.0))
        planned = ACTIONS.get(tier, ACTIONS[tier_of(getattr(ev, "score", 0.0))])
        done = run(ev, sinks)
        row = {
            "ts": ev.ts,
            "source": ev.source,
            "position": ev.position,
            "hazard": ev.hazard,
            "score": ev.score,
            "tier": tier,
            "planned": planned,
            "executed": done,
            "hash": ev.hash[:12],
        }
        rows.append(row)
        if verbose:
            print(f"[{row['hash']}] {ev.source:<5} {ev.position:<7} "
                  f"{ev.hazard or '-':<8} score={_fmt_score(ev.score)}→{row['tier']:<4} "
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
