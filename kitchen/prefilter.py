#!/usr/bin/env python3
"""轻量预筛：低变化帧跳过完整 VLM 推理（学 S1 燎原奖韦东东「720→60 次/天」的降本公式）。

真机实现 = 帧间差分（板上 OpenCV 或纯 Python 抽样比对均可）；本模块先落地
**判定协议 + 成本账结构**，帧指纹算法在板上接（D2 集成），本机保持零依赖。

设计要点：
- 预筛只决定「这一帧要不要进 VLM」，不决定结论——漏分析的帧按 unknown 沿用旧值；
- 状态变化的时刻（人进出、火点开/关）必然产生帧差，正是必须分析的时刻。
"""
from __future__ import annotations

import math


def frame_signature(frame) -> float:
    """帧指纹 → [0,1] 标量。真机：缩到 32x32 灰度后取均值（板上实现）。"""
    raise NotImplementedError("板上实现：OpenCV/抽样灰度均值")


def should_analyze(prev_sig: float | None, cur_sig: float,
                   threshold: float = 0.08) -> bool:
    """首帧必分析；帧差超过阈值才分析（有动静 = 值得推理）。

    探针 Y3：NaN/Inf 指纹（空帧求均值除零等）或 NaN 阈值让 abs(...) > threshold
    恒为 False → 预筛永久跳过后续帧，省成本变成漏检。未知/非有限一律分析。
    """
    if prev_sig is None:
        return True
    try:
        prev, cur, th = float(prev_sig), float(cur_sig), float(threshold)
    except (TypeError, ValueError, OverflowError):
        return True
    if not (math.isfinite(prev) and math.isfinite(cur)):
        return True
    if not math.isfinite(th) or th < 0:
        return True
    return abs(cur - prev) > th


def _safe_count(raw) -> int | None:
    """计数归一：bool/NaN/Inf/负数/不可解析 -> None（坏计数不算数）。"""
    if isinstance(raw, bool):
        return None
    try:
        f = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return int(f)


def call_budget(total_frames: int, analyzed: int) -> dict:
    """降本读数：被跳过的比例（写进 EVAL.md 的同款指标）。

    口径（本轮）：没有合法计数就不吹省——total 无效返回全 0；analyzed 无效或
    超过 total 时按「全部分析了」记（skipped=0, save_pct=0），保证
    0 ≤ save_pct ≤ 100 且 analyzed + skipped == total，绝不出现旧实现里
    analyzed=-5 → 150% 省调用 的假账。
    """
    total = _safe_count(total_frames)
    if total is None or total <= 0:
        return {"total": 0, "analyzed": 0, "skipped": 0, "save_pct": 0.0}
    analyzed = _safe_count(analyzed)
    if analyzed is None or analyzed > total:
        analyzed = total
    skipped = total - analyzed
    return {
        "total": total,
        "analyzed": analyzed,
        "skipped": skipped,
        "save_pct": round(100 * skipped / total, 1),
    }
