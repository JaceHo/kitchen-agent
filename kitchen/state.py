#!/usr/bin/env python3
"""跨帧状态机：把「灶台热」与「人在不在」两个单帧判定合成时序风险。

设计动机（对标打烊 Closing Guard 的代差）：
- 单帧模型只能说「现在看到火/人」，说不了「人离开多久了、火还热不热」；
- 真正的危险是组合随时间演化：灶仍热 + 人离开超过宽限 = 高危；
- 本模块维护 stove_hot（带衰减）与 person_absent_since，输出三级风险，
  映射到 actions 的 high/mid/low 处置。

板上：每轮 patrol 传入上一帧状态即可；纯 Python，无依赖。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, replace

STOVE_HOT_THRESHOLD = 0.5      # 判定「灶仍热」的置信度线
PERSON_GRACE_SEC = 60.0        # 允许短暂离开（拿调料/接电话）
HOT_DECAY_PER_MIN = 0.04       # 灶温每分钟衰减


@dataclass
class KitchenState:
    stove_hot: float = 0.0                 # 0..1，随时间衰减
    person_present: bool = True
    person_absent_since: float | None = None
    updated_ts: float = 0.0

    def evolved(self, ts: float) -> "KitchenState":
        """按流逝时间衰减灶温。"""
        if not self.updated_ts:
            return self
        minutes = max(0.0, (ts - self.updated_ts) / 60.0)
        hot = max(0.0, self.stove_hot - HOT_DECAY_PER_MIN * minutes)
        return replace(self, stove_hot=hot)


def update_state(
    state: KitchenState,
    stove_hot: float,
    person_present: bool,
    ts: float | None = None,
) -> KitchenState:
    ts = ts if ts is not None else time.time()
    st = state.evolved(ts)
    absent_since = st.person_absent_since
    if person_present:
        absent_since = None
    elif absent_since is None:
        absent_since = ts
    return KitchenState(
        stove_hot=max(st.stove_hot, float(stove_hot)),
        person_present=person_present,
        person_absent_since=absent_since,
        updated_ts=ts,
    )


def risk_level(state: KitchenState, ts: float | None = None) -> str:
    """safe | warn | danger。danger = 灶仍热且人离开超过宽限。"""
    ts = ts if ts is not None else time.time()
    st = state.evolved(ts)
    hot = st.stove_hot >= STOVE_HOT_THRESHOLD
    absent_for = 0.0
    if st.person_absent_since is not None:
        absent_for = max(0.0, ts - st.person_absent_since)
    if hot and absent_for > PERSON_GRACE_SEC:
        return "danger"
    if hot and not st.person_present:
        return "warn"
    return "safe"


RISK_TO_TIER = {"danger": "high", "warn": "mid", "safe": "low"}
