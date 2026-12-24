from __future__ import annotations

import time

from kitchen import patrol_cadence as pc


def _local_ts(y, mo, d, h, mi):
    return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))


def test_night_window_overnight_boundaries():
    assert pc.in_night_window(_local_ts(2026, 12, 24, 23, 0), "23:00", "06:00")
    assert pc.in_night_window(_local_ts(2026, 12, 24, 23, 59), "23:00", "06:00")
    assert pc.in_night_window(_local_ts(2026, 12, 25, 0, 0), "23:00", "06:00")
    assert pc.in_night_window(_local_ts(2026, 12, 25, 5, 59), "23:00", "06:00")
    assert not pc.in_night_window(_local_ts(2026, 12, 25, 6, 0), "23:00", "06:00")
    assert not pc.in_night_window(_local_ts(2026, 12, 24, 12, 0), "23:00", "06:00")


def test_night_window_same_day_and_invalid_falls_back():
    assert pc.in_night_window(_local_ts(2026, 12, 24, 13, 0), "12:30", "14:00")
    assert not pc.in_night_window(_local_ts(2026, 12, 24, 11, 0), "12:30", "14:00")
    # start == end 不当成全天；非法 HH:MM 回落默认 23:00–06:00
    assert not pc.in_night_window(_local_ts(2026, 12, 24, 12, 0), "10:00", "10:00")
    assert pc.in_night_window(_local_ts(2026, 12, 24, 23, 30), "bad", "nope")
    assert not pc.in_night_window(_local_ts(2026, 12, 24, 12, 0), "bad", "nope")


def test_luma_from_signature():
    assert pc.luma_from_signature(bytes([10, 20, 30, 40])) == 25.0
    assert pc.luma_from_signature(b"") is None
    assert pc.luma_from_signature(None) is None


def test_active_never_throttled_even_at_night_dark():
    dec = pc.evaluate_cadence(
        20, now=_local_ts(2026, 12, 24, 23, 30), power_state="active",
        brightness=5.0, sleep_patrol_sec=60, night_patrol_sec=120,
        dark_patrol_sec=120)
    assert dec.interval == 20
    assert dec.tier == "active"


def test_idle_sleep_night_dark_tiers_take_max():
    day = _local_ts(2026, 12, 24, 12, 0)
    night = _local_ts(2026, 12, 24, 23, 30)
    sleep = pc.evaluate_cadence(20, now=day, power_state="sleep",
                                brightness=120.0, sleep_patrol_sec=60,
                                night_patrol_sec=120, dark_patrol_sec=120)
    assert (sleep.interval, sleep.tier) == (60, "sleep")
    dark = pc.evaluate_cadence(20, now=day, power_state="dim",
                               brightness=20.0, sleep_patrol_sec=60,
                               night_patrol_sec=120, dark_patrol_sec=120)
    assert (dark.interval, dark.tier) == (120, "dark")
    night_only = pc.evaluate_cadence(20, now=night, power_state="sleep",
                                     brightness=120.0, sleep_patrol_sec=60,
                                     night_patrol_sec=120, dark_patrol_sec=120)
    assert (night_only.interval, night_only.tier) == (120, "night")
    both = pc.evaluate_cadence(20, now=night, power_state="sleep",
                               brightness=10.0, sleep_patrol_sec=60,
                               night_patrol_sec=120, dark_patrol_sec=120)
    assert (both.interval, both.tier) == (120, "night_dark")
    assert both.night and both.dark


def test_disabled_and_zero_tiers():
    now = _local_ts(2026, 12, 24, 23, 30)
    off = pc.evaluate_cadence(0, now=now, power_state="sleep",
                              sleep_patrol_sec=60)
    assert (off.interval, off.tier) == (0, "disabled")
    no_throttle = pc.evaluate_cadence(20, now=now, power_state="sleep",
                                      brightness=10.0, sleep_patrol_sec=0,
                                      night_patrol_sec=0, dark_patrol_sec=0)
    assert (no_throttle.interval, no_throttle.tier) == (20, "active")
    # 亮度为 None 不判定暗光，只命中闲时档
    unknown = pc.evaluate_cadence(20, now=now, power_state="sleep",
                                  brightness=None, sleep_patrol_sec=60,
                                  night_patrol_sec=0, dark_patrol_sec=120)
    assert (unknown.interval, unknown.tier) == (60, "sleep")