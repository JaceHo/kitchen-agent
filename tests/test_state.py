#!/usr/bin/env python3
"""时序状态机：灶热×离人的风险演化。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.state import (KitchenState, PERSON_GRACE_SEC,
                            risk_level, update_state)

T0 = 1700000000.0


def test_danger_after_grace():
    st = update_state(KitchenState(), stove_hot=0.9, person_present=True, ts=T0)
    assert risk_level(st, ts=T0) == "safe"
    st = update_state(st, stove_hot=0.9, person_present=False, ts=T0)
    assert risk_level(st, ts=T0) == "warn"          # 刚离开，宽限内
    assert risk_level(st, ts=T0 + PERSON_GRACE_SEC + 5) == "danger"
    assert risk_level(st, ts=T0 + PERSON_GRACE_SEC - 5) == "warn"


def test_person_back_resets():
    st = update_state(KitchenState(), 0.9, False, ts=T0)
    st = update_state(st, 0.9, True, ts=T0 + 30)
    assert risk_level(st, ts=T0 + 30) == "safe"


def test_stove_cools_down():
    st = update_state(KitchenState(), 0.9, True, ts=T0)
    late = T0 + 60 * 40                               # 40 分钟无人维护且无新证据
    assert risk_level(st, ts=late) == "safe"          # 0.9-0.04*40 < 0.5


if __name__ == "__main__":
    test_danger_after_grace()
    test_person_back_resets()
    test_stove_cools_down()
    print("test_state OK")
