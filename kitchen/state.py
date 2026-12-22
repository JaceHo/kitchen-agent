#!/usr/bin/env python3
"""跨帧状态机 v2：离开厨房(away) / 在家(home) 双模式 × 灶热时序。

语义修正（2026-12-18，老板指出 + 对标 Stovyn）：
- 「人不在厨房画面」≠「人离开家」——可能只是去拿调料、接电话；
- 真正的风险锚点是「家里此时没人能处理火」（Stovyn 的独立场景
  "You left with the stove on"——你带着开着的灶离开了家）。

因此把「离人」拆成两个独立信号：
- person_present：人在不在厨房画面（摄像头可见性）；
- mode：在家 home / 离开厨房 away（无人值守；由语音「我出门了/我离开厨房了」/门磁/围栏切换；
  「away」只表示厨房无人值守，不等于一定离开了整个家）。

风险规则：
- **人在灶台边 = safe（最高优先级）**：视觉是实时信号，模式是陈旧标签——
  2026-12-18 刁钻探针 C 暴露「人已折返站在灶台边、只因没喊『我回来了』仍报 danger」，
  属口径缺陷，已修（与 home 分支对称，Stovyn 同类逻辑以人在场为准）；
- away 模式（离开厨房/无人值守）：灶仍热 = warn（折返宽限），超 AWAY_RETURN_GRACE_SEC = danger；
- home 模式（无人）：warn（可能暂离），超 PERSON_GRACE_SEC 未归 = danger；
- 任意模式：用户说「我在这里」→ acknowledge()，确认窗口内降级为 safe
  （人在环路确认，对齐 Stovyn 的 "I'm here" 与 NFPA unattended-cooking 防线）。

升级链（对齐 Stovyn）：判定 → 响应窗口 → 屏幕/推送 → 本地喊话 → 紧急联系人，
每级都需人工响应才闭环；对应 actions.py 的 high/mid/low 分级处置。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace

STOVE_HOT_THRESHOLD = 0.5      # 判定「灶仍热」的置信度线
PERSON_GRACE_SEC = 60.0        # home 模式允许短暂离开（拿调料/接电话）
AWAY_RETURN_GRACE_SEC = 30.0   # away 模式的折返宽限（离开厨房后折返关火）
ACK_SEC = 90.0                 # 「我在这里」确认的静默时长
HOT_DECAY_PER_MIN = 0.04       # 灶温每分钟衰减

# 默认值快照：管理台家庭预设可在进程启动时调用 apply_runtime_limits() 覆盖，
# 测试/多实例可显式 reset_runtime_limits() 还原（不隐式改全局）。
_DEFAULT_LIMITS = {
    "STOVE_HOT_THRESHOLD": STOVE_HOT_THRESHOLD,
    "PERSON_GRACE_SEC": PERSON_GRACE_SEC,
    "AWAY_RETURN_GRACE_SEC": AWAY_RETURN_GRACE_SEC,
    "ACK_SEC": ACK_SEC,
}


def runtime_limits() -> dict:
    """返回当前生效阈值（供管理台/启动日志展示）。"""
    return {k: float(globals()[k]) for k in _DEFAULT_LIMITS}


def apply_runtime_limits(*, stove_hot_threshold=None, person_grace_sec=None,
                         away_return_grace_sec=None, ack_sec=None) -> dict:
    """由家庭预设覆盖状态机阈值；只接受有限正数，脏值忽略并保持旧值。"""
    def _pos(raw, default):
        try:
            v = float(raw)
        except (TypeError, ValueError, OverflowError):
            return default
        return v if math.isfinite(v) and v > 0 else default

    g = globals()
    if stove_hot_threshold is not None:
        g["STOVE_HOT_THRESHOLD"] = min(1.0, _pos(stove_hot_threshold, g["STOVE_HOT_THRESHOLD"]))
    if person_grace_sec is not None:
        g["PERSON_GRACE_SEC"] = _pos(person_grace_sec, g["PERSON_GRACE_SEC"])
    if away_return_grace_sec is not None:
        g["AWAY_RETURN_GRACE_SEC"] = _pos(away_return_grace_sec, g["AWAY_RETURN_GRACE_SEC"])
    if ack_sec is not None:
        g["ACK_SEC"] = _pos(ack_sec, g["ACK_SEC"])
    return runtime_limits()


def reset_runtime_limits() -> dict:
    g = globals()
    for k, v in _DEFAULT_LIMITS.items():
        g[k] = v
    return runtime_limits()


@dataclass
class KitchenState:
    mode: str = "home"                  # home | away
    stove_hot: float = 0.0              # 0..1，随时间衰减
    person_present: bool = True         # 人在不在厨房画面
    person_absent_since: float | None = None
    away_since: float | None = None
    acked_until: float = 0.0            # 「我在这里」确认窗口截止
    updated_ts: float | None = None    # None=从未更新；0.0 是合法 epoch 锚点，不能当哨兵
    last_risk: str = "safe"            # 上一轮风险等级：用于闭环「恢复事件」（探针 J5）

    def evolved(self, ts: float) -> "KitchenState":
        """按流逝时间衰减灶温（脏时间源不推进、不污染状态）。"""
        if self.updated_ts is None:
            return self
        try:
            now = float(ts)
            prev = float(self.updated_ts)
        except (TypeError, ValueError, OverflowError):
            return self
        if not (math.isfinite(now) and math.isfinite(prev)):
            return self
        minutes = max(0.0, (now - prev) / 60.0)
        hot = max(0.0, self.stove_hot - HOT_DECAY_PER_MIN * minutes)
        return replace(self, stove_hot=hot)


def _coerce_ts(ts) -> float:
    """系统时序输入归一：None/NaN/Inf/字符串脏值回落到当前真实时间。"""
    if ts is None:
        return time.time()
    if isinstance(ts, bool):
        return time.time()
    try:
        v = float(ts)
    except (TypeError, ValueError, OverflowError):
        return time.time()
    if not math.isfinite(v):
        return time.time()
    return v


def _clean_hot(raw):
    """探针 Y4：灶热来自视觉/传感器适配层，None/"high"/NaN 不能崩掉整轮
    状态机；不可解析按未知（None → 沿用旧值）；字符串数值归一；Inf 封顶。"""
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isnan(v):
        return None
    if v == float("inf"):
        return 1.0
    return v


_PRESENT_TRUE = {"true", "yes", "是", "有", "在", "1"}
_PRESENT_FALSE = {"false", "no", "否", "没有", "不在", "无", "0"}


def _norm_presence(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) and value == value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _PRESENT_TRUE:
            return True
        if low in _PRESENT_FALSE:
            return False
    return False


def update_state(
    state: KitchenState,
    stove_hot: float,
    person_present: bool,
    ts: float | None = None,
    mode: str | None = None,
) -> KitchenState:
    ts = _coerce_ts(ts)
    st = state.evolved(ts)
    hot_in = _clean_hot(stove_hot)
    if hot_in is None:
        hot_in = st.stove_hot          # 未知/脏值沿用旧值（与 -1 哨兵同口径）
    person_present = _norm_presence(person_present)
    # 先归一当前模式（兼容外部直接构造的 " AWAY "）与本次传入模式
    cur_mode = _norm_mode(st.mode) or "home"
    if cur_mode != st.mode:
        st = replace(st, mode=cur_mode)
    next_mode = _norm_mode(mode) if mode is not None else None
    if next_mode is not None and next_mode != st.mode:
        # 探针 H1：「我在这里」的确认窗只对「人在家」有效——说「我出门了」
        # 后确认窗立即作废，否则人已离家、灶还热，却靠旧确认继续报 safe 到 90s。
        st = replace(st, mode=next_mode,
                     away_since=ts if next_mode == "away" else None,
                     acked_until=0.0 if next_mode == "away" else st.acked_until)
    # away 宽限必须从「最近一次开始无人」起算（2026-12-18 时序探针 J2）：
    # 出门→折返拿东西（人在画面 2 分钟）→又出门，若沿用最初出门时刻，
    # 刚走 10s 就 danger。人回画面则旧 away_since 作废；再次无人重新计时。
    if person_present:
        if st.away_since is not None:
            st = replace(st, away_since=None)
    elif st.mode == "away" and st.away_since is None:
        st = replace(st, away_since=ts)
    absent_since = st.person_absent_since
    if person_present:
        absent_since = None
    elif absent_since is None:
        absent_since = ts
    return KitchenState(
        mode=st.mode,
        stove_hot=max(st.stove_hot, hot_in),
        person_present=person_present,
        person_absent_since=absent_since,
        away_since=st.away_since,
        acked_until=st.acked_until,
        updated_ts=_later_ts(st.updated_ts, ts),
        last_risk=st.last_risk,
    )


def acknowledge(state: KitchenState, ts: float | None = None) -> KitchenState:
    """用户确认「我在这里 / 我处理过了」——只开确认窗，不改视觉信号。

    2026-12-18 时序探针修：旧实现顺手把 person_present 置 True（视觉信号是
    摄像头给的，语音确认不该伪造它）——结果 ack 之后即使画面里已没人也永久
    safe，确认窗形同虚设。确认窗降级交给 risk_level 的 acked_until 分支。
    """
    ts = _coerce_ts(ts)
    return replace(state, acked_until=ts + ACK_SEC)


def risk_level(state: KitchenState, ts: float | None = None) -> str:
    """safe | warn | danger。"""
    ts = _coerce_ts(ts)
    st = state.evolved(ts)
    hot = st.stove_hot >= STOVE_HOT_THRESHOLD
    if not hot:
        return "safe"
    if st.person_present:
        return "safe"                       # 人在灶台边：实时视觉优先于模式标签
    if ts <= st.acked_until:
        return "safe"                       # 「我在这里」确认窗内：人在环路已确认
    # 探针 Y4：时间戳 0.0 是合法锚点（epoch/注入时钟），旧实现用真值判断
    # 把 0.0 当「未记录」→ 离家 1000 秒仍只报 warn。必须是 is not None。
    if (_norm_mode(st.mode) or "home") == "away":
        away_for = (ts - st.away_since) if st.away_since is not None else 0.0
        return "warn" if away_for <= AWAY_RETURN_GRACE_SEC else "danger"
    absent_for = ((ts - st.person_absent_since)
                  if st.person_absent_since is not None else 0.0)
    return "danger" if absent_for > PERSON_GRACE_SEC else "warn"


RISK_TO_TIER = {"danger": "high", "warn": "mid", "safe": "low"}

# 模式输入归一：语音/配置/OWS 适配层可能传大小写、空白或中文说法。
# 旧实现只认精确 "home"/"away"，"AWAY" 既不清 ack 窗又走 home 的 60s 宽限。
_MODE_ALIASES = {
    "home": "home", "在家": "home", "回家": "home",
    "away": "away", "离开厨房": "away", "离厨": "away", "离家": "away",
    "出门": "away", "外出": "away",
}


def _norm_mode(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    return _MODE_ALIASES.get(raw.strip().lower())


def _later_ts(prev, cur: float) -> float:
    """系统时序单调锚点：延迟/乱序帧的旧时间戳不得把 updated_ts 拨回过去。

    否则下一轮 evolved() 从被拨回的时刻重新计流逝，灶温被重复衰减到阈值以下，
    真实仍热的灶会假报 safe。非有限/脏旧值直接弃用，取当前 ts。
    """
    try:
        p = float(prev)
    except (TypeError, ValueError, OverflowError):
        return cur
    if not math.isfinite(p):
        return cur
    return max(p, cur)
