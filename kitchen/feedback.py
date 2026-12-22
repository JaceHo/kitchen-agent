#!/usr/bin/env python3
"""声 · 光 · 电 · 屏统一反馈语言（确定性规范，不依赖模型或硬件）。

设计目标（对齐竞赛「硬件参与 + 多模态反馈」评分点）：
- 同一类事件在 **屏幕颜色 / 语音 / 提示音 / 补光灯** 上使用同一套编码，
  用户与评委都能在 1 秒内分清「收到」「认到了」「警告」「危险」「确认」；
- 规范是纯数据（`CUES`），`board_ui` 负责执行，`audit_log` 记录每次触发，
  测试可以逐项断言，不靠文档口头承诺；
- 补光灯不再只是「休眠关灯开关」：除休眠熄灯外，按 `pulses/on_s/off_s`
  发送可辨识的脉冲语法；无灯硬件/测试夹具安全降级为空操作。

语义约定：
- 1 次短闪 = 唤醒/听到（wake）
- 2 次快闪 = 认到了/确认完成（recognized）
- 2 次慢闪（琥珀）= 需要留意/待判定（warn / unknown）
- 3 次快闪（红屏）= 危险告警（danger）
- 2 次快闪（青绿）= 我在这里/已确认（ack）
- 1 次蓝闪 = 离开厨房模式；1 次青绿闪 = 回到厨房/在家模式
- 2 次橙闪 = 计时到点（timer_due）
"""
from __future__ import annotations

import math
import struct
import tempfile
import wave
from dataclasses import dataclass, asdict
from pathlib import Path


@dataclass(frozen=True)
class FeedbackCue:
    """一条跨模态反馈规范。颜色为屏幕边框/状态色，时间单位秒。"""

    key: str
    label: str
    audit_kind: str                 # 复用既有 5 类审计 kind，不新增破坏统计的 kind
    screen_rgb: tuple[int, int, int]
    screen_ms: int
    pulse_count: int
    pulse_on_s: float
    pulse_off_s: float
    sound_tones: tuple[tuple[float, float], ...]   # (Hz, 秒)；0Hz = 静音间隔
    sound_label: str
    voice_hint: str

    @property
    def light_label(self) -> str:
        return f"{self.pulse_count} 闪（亮{self.pulse_on_s:g}s/停{self.pulse_off_s:g}s）"

    def as_dict(self) -> dict:
        d = asdict(self)
        d["screen_rgb"] = list(self.screen_rgb)
        d["sound_tones"] = [list(x) for x in self.sound_tones]
        d["light"] = self.light_label
        return d

    def audit_meta(self, *, source: str = "", voice: str = "",
                   extra: dict | None = None) -> dict:
        meta = {
            "cue": self.key,
            "label": self.label,
            "source": str(source or ""),
            "color": "#%02x%02x%02x" % tuple(int(c) for c in self.screen_rgb),
            "screen_ms": int(self.screen_ms),
            "light": {
                "pulses": int(self.pulse_count),
                "on_s": float(self.pulse_on_s),
                "off_s": float(self.pulse_off_s),
            },
            "sound": self.sound_label,
            "voice": str(voice or self.voice_hint)[:160],
        }
        if isinstance(extra, dict):
            meta.update(extra)
        return meta


# 配色与 board_ui / 品牌一致：深青绿 accent、琥珀、红、蓝、橙。
_TEAL = (41, 174, 152)
_GREEN = (70, 211, 154)
_BLUE = (110, 180, 255)
_AMBER = (255, 190, 60)
_ORANGE = (255, 150, 90)
_RED = (235, 84, 92)

CUES: dict[str, FeedbackCue] = {
    "wake": FeedbackCue(
        "wake", "唤醒/就绪", "patrol", _TEAL, 600,
        1, 0.18, 0.0,
        ((880.0, 0.10),), "单短音",
        "我在，随时可以说。",
    ),
    "recognized": FeedbackCue(
        "recognized", "识别成功", "pool", _TEAL, 700,
        2, 0.09, 0.08,
        ((880.0, 0.08), (0.0, 0.04), (1040.0, 0.08)), "双短音",
        "看到了，先核对一下。",
    ),
    "warn": FeedbackCue(
        "warn", "需要留意", "patrol", _AMBER, 1200,
        2, 0.28, 0.20,
        ((520.0, 0.18), (0.0, 0.08), (520.0, 0.18)), "双低音",
        "灶台需要留意，请确认。",
    ),
    "unknown": FeedbackCue(
        "unknown", "待判定/转人工", "patrol", _AMBER, 1200,
        3, 0.24, 0.16,
        ((440.0, 0.16), (0.0, 0.08), (440.0, 0.16), (0.0, 0.08), (440.0, 0.16)),
        "三低音",
        "我没看清，麻烦你确认一下。",
    ),
    "danger": FeedbackCue(
        "danger", "危险告警", "patrol", _RED, 1600,
        3, 0.12, 0.08,
        ((880.0, 0.12), (0.0, 0.05), (880.0, 0.12), (0.0, 0.05), (980.0, 0.18)),
        "三连急促音",
        "灶台危险，立刻处理！",
    ),
    "ack": FeedbackCue(
        "ack", "已确认/我在这里", "patrol", _GREEN, 900,
        2, 0.12, 0.10,
        ((1040.0, 0.10),), "单确认音",
        "好，记下了，90 秒内不再重复告警。",
    ),
    "mode_away": FeedbackCue(
        "mode_away", "离开厨房模式", "patrol", _BLUE, 700,
        1, 0.22, 0.0,
        ((660.0, 0.10),), "单中音",
        "好，离开厨房我也继续盯着灶台。",
    ),
    "mode_home": FeedbackCue(
        "mode_home", "回到厨房/在家", "patrol", _TEAL, 700,
        1, 0.16, 0.0,
        ((740.0, 0.10),), "单中音",
        "好，回到厨房模式。",
    ),
    "timer_due": FeedbackCue(
        "timer_due", "计时到点", "cook", _ORANGE, 1000,
        2, 0.14, 0.10,
        ((1040.0, 0.10), (0.0, 0.05), (1040.0, 0.10)), "双高音",
        "计时到了。",
    ),
}

ALIASES = {
    "ready": "wake",
    "boot": "wake",
    "recognize": "recognized",
    "recognised": "recognized",
    "warning": "warn",
    "warning_cue": "warn",
    "alert": "danger",
    "confirm": "ack",
    "acknowledge": "ack",
    "away": "mode_away",
    "home": "mode_home",
    "timer": "timer_due",
}

RISK_TO_CUE = {"warn": "warn", "unknown": "unknown", "danger": "danger"}


def resolve_cue(key_or_cue) -> FeedbackCue | None:
    """把别名/大小写/空值归一为规范；未知返回 None（调用方安全忽略）。"""
    if isinstance(key_or_cue, FeedbackCue):
        return key_or_cue
    raw = str(key_or_cue or "").strip().lower()
    if not raw:
        return None
    raw = ALIASES.get(raw, raw)
    return CUES.get(raw)


def cue_for_risk(risk: str) -> FeedbackCue | None:
    return resolve_cue(RISK_TO_CUE.get(str(risk or "").strip().lower(), ""))


def write_tone_wav(path: str | Path, tones, *, sample_rate: int = 16000) -> str:
    """把 `(Hz, 秒)` 序列写成单声道 16-bit WAV；0Hz 为静音间隔。纯标准库。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for item in tones or ():
        try:
            freq, dur = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(freq) and math.isfinite(dur)):
            continue
        freq = max(0.0, min(4000.0, freq))
        dur = max(0.0, min(2.0, dur))
        if dur <= 0:
            continue
        n = max(1, int(sample_rate * dur))
        for i in range(n):
            val = (int(0.24 * 32767 * math.sin(2 * math.pi * freq * i / sample_rate))
                   if freq else 0)
            frames += struct.pack("<h", val)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(bytes(frames) or struct.pack("<h", 0))
    return str(p)


def spec_rows() -> list[dict]:
    """给文档/管理台用的只读规范表。"""
    rows = []
    for cue in CUES.values():
        rows.append({
            "key": cue.key,
            "label": cue.label,
            "light": cue.light_label,
            "screen": "#%02x%02x%02x" % tuple(cue.screen_rgb),
            "screen_ms": cue.screen_ms,
            "sound": cue.sound_label,
            "voice": cue.voice_hint,
        })
    return rows