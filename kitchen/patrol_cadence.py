#!/usr/bin/env python3
"""夜间 / 暗光智能巡检降频（smart patrol cadence）。

在线同类做法（电池/边缘摄像头）的共同点：
- 夜间自动夜视、无人移动时休眠；有人/画面变化才唤醒（Xiaomi BW300 FAQ）；
- 闹钟计划/时间段、报警间隔、低频使用模式降低唤醒次数（ieGeek / CloudEdge 手册）；
- 夜间或低照度关闭/降低全彩高噪声检测，避免低质量帧反复触发误报。

灶灵的安全底线是「降频不停巡检」：屏幕 truly idle（dim/sleep）时降低巡检
频率；本地时间处于夜间安静时段或最新画面亮度低于阈值（暗光）时进一步降到
更低频率；任何触摸、语音、模式口令、告警或画面明显变化（人来/开灯）都会
立即把屏幕/巡检恢复到 active 的基准频率（20s）。

纯函数模块，方便单测；不 import 板端硬件库。
"""
from __future__ import annotations

from dataclasses import dataclass
import time

DEFAULT_NIGHT_START = "23:00"
DEFAULT_NIGHT_END = "06:00"
DEFAULT_DARK_LUMA_THRESHOLD = 35.0


@dataclass(frozen=True)
class PatrolCadence:
    interval: float
    tier: str          # disabled / active / sleep / night / dark / night_dark
    night: bool
    dark: bool
    brightness: float | None


def _parse_hm(value: str | None, default: int) -> int:
    """解析 HH:MM 为当天分钟数；空/非法回落 default（分钟）。"""
    try:
        raw = str(value or "").strip()
        if not raw:
            return default
        parts = raw.split(":")
        if len(parts) != 2:
            return default
        hh = int(parts[0])
        mm = int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return default
        return hh * 60 + mm
    except (TypeError, ValueError):
        return default


def in_night_window(now: float, start: str = DEFAULT_NIGHT_START,
                    end: str = DEFAULT_NIGHT_END) -> bool:
    """本地时间是否落在夜间安静时段；支持跨零点（如 23:00–06:00）。

    start == end 视为「没有夜间时段」，避免误判成全天降频。
    """
    s = _parse_hm(start, 23 * 60)
    e = _parse_hm(end, 6 * 60)
    if s == e:
        return False
    lt = time.localtime(float(now))
    cur = lt.tm_hour * 60 + lt.tm_min
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e


def luma_from_signature(sig: bytes | None) -> float | None:
    """16×16 灰度签名 → 平均亮度（0–255）；无签名返回 None。"""
    if not sig:
        return None
    try:
        return sum(int(x) for x in sig) / float(len(sig))
    except Exception:  # noqa: BLE001
        return None


def evaluate_cadence(base_interval: float, *, now: float, power_state: str,
                     brightness: float | None = None,
                     sleep_patrol_sec: float = 0.0,
                     night_patrol_sec: float = 0.0,
                     dark_patrol_sec: float = 0.0,
                     night_start: str = DEFAULT_NIGHT_START,
                     night_end: str = DEFAULT_NIGHT_END,
                     dark_luma_threshold: float = DEFAULT_DARK_LUMA_THRESHOLD
                     ) -> PatrolCadence:
    """计算本轮巡检后到下一轮的延迟（秒）与命中的降频档位。

    - power_state == "active"：用户在看屏/做菜/交互，永远保持基准频率；
    - 只有 dim/sleep（真正空闲）时才允许降频；
    - 夜间时段、暗光画面可叠加取最大间隔（只降频，不停巡检）；
    - 基准 interval <= 0 表示关闭巡检，直接返回 0。
    """
    try:
        base = float(base_interval or 0.0)
    except (TypeError, ValueError):
        base = 0.0
    if base <= 0:
        return PatrolCadence(0.0, "disabled", False, False, brightness)

    night = in_night_window(now, night_start, night_end)
    dark = False
    if brightness is not None:
        try:
            dark = float(brightness) <= float(dark_luma_threshold)
        except (TypeError, ValueError):
            dark = False
    if str(power_state or "active") == "active":
        return PatrolCadence(base, "active", night, dark, brightness)

    out = base
    sleep_on = float(sleep_patrol_sec or 0.0) > 0
    night_on = night and float(night_patrol_sec or 0.0) > 0
    dark_on = dark and float(dark_patrol_sec or 0.0) > 0
    if sleep_on:
        out = max(out, float(sleep_patrol_sec))
    if night_on:
        out = max(out, float(night_patrol_sec))
    if dark_on:
        out = max(out, float(dark_patrol_sec))

    if night_on and dark_on:
        tier = "night_dark"
    elif night_on:
        tier = "night"
    elif dark_on:
        tier = "dark"
    elif sleep_on and out > base:
        tier = "sleep"
    else:
        tier = "active"
    return PatrolCadence(out, tier, night, dark, brightness)