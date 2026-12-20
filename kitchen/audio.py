#!/usr/bin/env python3
"""音频事件通道（板端）：把麦克风流变成音频事件，供 perception.fuse 使用。

为什么需要：单帧视觉判不了「微波炉/空气炸锅是否在运转」（炉面无可发热特征），
但它们在运行时有稳定声纹——风机嗡嗡、定时蜂鸣；油锅有持续「滋滋」声。
市售 Stovyn 的哨声检测就是音频路线。

本机无硬件音频分类器，这里给出**接口 + 确定性兜底**：
- classify_audio(clip) -> list[dict] 由板端实现（MiniCPM-o 全双工含麦克风，
  或轻量 VAD+频谱包络规则）；返回 {"kind","confidence"} 列表。
- 规则兜底 detect_from_spectrum()：用纯能量/过零率特征把 clip 粗分为
  hum/beep/silence——演示环境无麦克风时也能跑通链路。

风险声明：音频只做旁证（见 perception._AUDIO_HINT），单独声音不升级为高危。
"""
from __future__ import annotations

import math

# 音频事件类型（与 perception._AUDIO_HINT 对应）
KINDS = ("sizzle", "flame", "hum", "beep", "whistle", "speech")


def classify_audio(_clip: bytes) -> list[dict]:
    """板端音频分类器接口。未接入时返回 []（链路静默降级，不报错）。"""
    return []


def detect_from_spectrum(samples: list[float], sample_rate: int = 16000) -> list[dict]:
    """确定性兜底：无分类器时用能量+过零率粗分。仅用于本地联调/演练。"""
    if not isinstance(samples, (list, tuple)):
        return []
    vals = []
    for x in samples:
        if isinstance(x, bool):
            continue
        try:
            v = float(x)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(v):
            vals.append(v)
    if not vals:
        return []
    n = len(vals)
    energy = sum(x * x for x in vals) / n
    zc = sum(1 for i in range(1, n) if (vals[i - 1] < 0) != (vals[i] < 0))
    zcr = zc / n
    if energy < 1e-4:
        return []                                   # 静音
    if zcr > 0.15:
        return [{"kind": "speech", "confidence": "低"}]
    if zcr < 0.02 and energy > 0.05:
        return [{"kind": "hum", "confidence": "低"}]  # 低频持续（风机类）
    return []
