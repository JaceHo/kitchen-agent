#!/usr/bin/env python3
"""时序状态机 v2：离家/在家双模式 × 灶热 × 「我在这里」确认。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitchen.state import (AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,
                           KitchenState, acknowledge, risk_level, update_state)

T0 = 1700000000.0


def test_home_mode_attended_is_safe():
    st = update_state(KitchenState(), stove_hot=0.9, person_present=True, ts=T0)
    assert risk_level(st, ts=T0) == "safe"


def test_home_mode_absence_escalates():
    st = update_state(KitchenState(), 0.9, True, ts=T0)
    st = update_state(st, 0.9, False, ts=T0)
    assert risk_level(st, ts=T0) == "warn"                       # 刚离开，可能拿调料
    assert risk_level(st, ts=T0 + PERSON_GRACE_SEC + 5) == "danger"
    assert risk_level(st, ts=T0 + PERSON_GRACE_SEC - 5) == "warn"


def test_away_mode_immediate_danger():
    """核心语义修正：人不在『家』里才是真风险，而非不在画面里。"""
    st = update_state(KitchenState(), 0.9, True, ts=T0)
    st = update_state(st, 0.9, False, ts=T0, mode="away")
    assert st.mode == "away"
    assert risk_level(st, ts=T0) == "warn"                       # 折返宽限内
    assert risk_level(st, ts=T0 + AWAY_RETURN_GRACE_SEC + 5) == "danger"


def test_away_mode_person_back_is_safe():
    """刁钻探针 C（2026-12-18）：人已折返站在灶台边、未切回 home，也不该报 danger。"""
    st = update_state(KitchenState(), 0.9, True, ts=T0)
    st = update_state(st, 0.9, False, ts=T0, mode="away")
    assert risk_level(st, ts=T0 + AWAY_RETURN_GRACE_SEC + 5) == "danger"  # 无人超宽限
    st_back = update_state(st, 0.9, True, ts=T0 + AWAY_RETURN_GRACE_SEC + 6)
    assert risk_level(st_back, ts=T0 + AWAY_RETURN_GRACE_SEC + 7) == "safe"


def test_acknowledge_downgrades():
    st = update_state(KitchenState(), 0.9, False, ts=T0, mode="away")
    st = acknowledge(st, ts=T0)
    assert risk_level(st, ts=T0) == "safe"                       # 「我在这里」
    assert risk_level(st, ts=T0 + PERSON_GRACE_SEC) == "safe"    # 窗口内保持


def test_stove_cools_down():
    st = update_state(KitchenState(), 0.9, False, ts=T0, mode="away")
    late = T0 + 60 * 40                                          # 40 分钟无新证据
    assert risk_level(st, ts=late) == "safe"                     # 0.9-0.04*40 < 0.5


if __name__ == "__main__":
    test_home_mode_attended_is_safe()
    test_home_mode_absence_escalates()
    test_away_mode_immediate_danger()
    test_away_mode_person_back_is_safe()
    test_acknowledge_downgrades()
    test_stove_cools_down()
    print("test_state OK")
