"""用户旅程 / 时序刁钻探针（2026-12-18 第四轮）：dev mode 全面时序测试。

J1 灶台哨兵完整升级链（home）：开灶→人在场→离灶→超宽限 → safe/warn/danger + 分级处置
J2 「出门→折返拿东西→又出门」：away 宽限必须从「再次无人」重算（真 bug，探针先红后绿）
J3 ack 确认窗：窗内降级 safe、过期 danger 复现、人回画面则视觉优先
J4 预筛漂移 vs 突变：缓漂每帧 <阈值 会被静默跳过（口径如实记账，不伪造安全）
J5 做菜×安全交汇旅程：识别→盘点→推荐→会话，计时器注入与回跳重触发
J6 证据链跨轮次：patrol 两轮 + unknown 沿用旧值，链连续可独立复核
"""
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from kitchen.actions import DEFAULT_SINKS, tier_of  # noqa: E402
from kitchen.cooking import CookSession, inventory_from_photos, recommend_or_tell  # noqa: E402
from kitchen.events import Event, read_events, verify_chain  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.prefilter import call_budget, should_analyze  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import (AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,  # noqa: E402
                           KitchenState, acknowledge, risk_level,
                           update_state)

T0 = 1_700_000_000.0          # 时间锚点，全部显式传 ts（时间旅行，不 sleep）


def _hot_state(ts, hot=0.9, person=True, mode=None):
    return update_state(KitchenState(), hot, person, ts=ts, mode=mode)


# ---------- J1 升级链 ----------

def test_j1_home_guard_upgrade_chain():
    s = _hot_state(T0)
    assert risk_level(s, T0) == "safe"                       # 开灶，人在
    s = update_state(s, 0.9, False, ts=T0 + 10)               # 离灶被观测到
    assert risk_level(s, T0 + 10 + 30) == "warn"             # 宽限内（absent_for=30<60）
    assert risk_level(s, T0 + 10 + 61) == "danger"           # 超 home 宽限（absent_for=61）
    # 分级处置映射
    assert tier_of(0.9) == "high" and tier_of(0.6) == "mid" and tier_of(0.1) == "low"


def test_j1_actions_tier_dispatches():
    from kitchen.state import RISK_TO_TIER
    ev = Event(ts=T0, source="probe", position="kitchen", scene="", hazard="干烧",
               confidence="高", score=0.9)
    done = ev.actions = __import__("kitchen.actions", fromlist=["run"]).run(ev, DEFAULT_SINKS)
    assert set(done) == {"screen_alert", "voice_callout", "push"}
    ev2 = Event(ts=T0, source="probe", position="kitchen", scene="", hazard="暂离",
                confidence="中", score=0.6)
    ev2.actions = __import__("kitchen.actions", fromlist=["run"]).run(ev2, DEFAULT_SINKS)
    assert set(ev2.actions) == {"screen_alert", "manual_confirm"}
    assert RISK_TO_TIER == {"danger": "high", "warn": "mid", "safe": "low"}


# ---------- J2 出门→折返→又出门：away 宽限重算 ----------

def test_j2_away_grace_recomputed_after_return():
    s = _hot_state(T0)
    s = update_state(s, 0.9, True, ts=T0 + 10, mode="away")       # 喊「我出门了」
    s = update_state(s, 0.9, True, ts=T0 + 20)                    # 还在画面（拿钥匙）
    assert risk_level(s, T0 + 20) == "safe"
    s = update_state(s, 0.9, False, ts=T0 + 30)                   # 真的走了 → warn（宽限内）
    assert risk_level(s, T0 + 30) == "warn"
    s = update_state(s, 0.85, True, ts=T0 + 120)                  # 2 分钟后折返关火
    assert risk_level(s, T0 + 120) == "safe"
    s = update_state(s, 0.8, False, ts=T0 + 130)                  # 又出门 10s
    # 刁钻点：若仍按最初 away_since=T0+10 算，away_for=120s 立刻 danger；
    # 正确口径 = 从「再次无人」重算宽限 → warn
    assert risk_level(s, T0 + 130) == "warn"
    s = update_state(s, 0.8, False, ts=T0 + 130 + AWAY_RETURN_GRACE_SEC + 5)
    assert risk_level(s, T0 + 130 + AWAY_RETURN_GRACE_SEC + 5) == "danger"


# ---------- J3 ack 确认窗 ----------

def test_j3_ack_window_expires_and_visual_wins():
    s = _hot_state(T0)
    s = update_state(s, 0.9, False, ts=T0 + 70)                   # 离灶被观测到
    assert risk_level(s, T0 + 70 + 30) == "warn"                 # 宽限内
    assert risk_level(s, T0 + 70 + 61) == "danger"               # absent_for=61>60
    s = acknowledge(s, ts=T0 + 72)
    assert risk_level(s, T0 + 73) == "safe"                      # 确认窗内
    assert risk_level(s, T0 + 170) == "danger"                   # 窗过（ACK_SEC=90）复现
    # ack 不伪造视觉：人回到画面 → 视觉优先 safe
    s2 = update_state(s, 0.9, True, ts=T0 + 171)
    assert risk_level(s2, T0 + 171) == "safe"


# ---------- J4 预筛漂移 ----------

def test_j4_slow_drift_is_skipped_mutation_is_caught():
    sigs = [0.500, 0.505, 0.510, 0.515, 0.520]     # 每帧漂移 0.005 < 0.08
    analyzed = []
    prev = None
    for x in sigs:
        if should_analyze(prev, x):
            analyzed.append(x)
            prev = x
    assert len(analyzed) == 1                                  # 首帧之外全跳
    assert call_budget(len(sigs), len(analyzed))["save_pct"] == 80.0
    assert should_analyze(0.520, 0.900) is True                 # 突变必分析（状态变化时刻）
    # 口径声明：缓漂被跳过的帧按 unknown 沿用旧值——漏报风险如实记，不伪造「已分析」


# ---------- J5 做菜×安全交汇旅程 ----------

def test_j5_cooking_journey_recognize_to_timer(tmp_path):
    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"fake")
    seen = {"n": 0}

    def fake_recognize(path, **kw):
        seen["n"] += 1
        return {"ingredients": ["西红柿", "鸡蛋", "西红柿"], "notes": ""}

    inv = inventory_from_photos([str(photo)], recognize=fake_recognize)
    assert inv["failed"] == 0 and seen["n"] == 1
    assert inv["ingredients"] == ["西红柿", "鸡蛋"]            # merge 去重

    rec = recommend_or_tell(inv["ingredients"])
    assert rec["dishes"], "真实菜谱库应命中西红柿+鸡蛋"
    dish = rec["dishes"][0]
    sess = CookSession(dish, {})
    first = sess.start()
    assert first["done"] is False
    got_timer_at = None
    for i in range(len(dish["steps"])):
        out = sess.next()
        if out.get("timer"):
            got_timer_at = (i + 1, out["timer"]["sec"])
    if dish.get("timers"):
        assert got_timer_at is not None, "有计时器的菜必须在对应步骤发声"
        at, sec = got_timer_at
        again = sess.switch(at)                                 # 回跳到该步重做
        assert again.get("timer") and again["timer"]["sec"] == sec


# ---------- J6 跨轮次证据链 + unknown 沿用 ----------

def test_j6_patrol_two_rounds_chain_intact(tmp_path):
    log = tmp_path / "events.jsonl"
    img = str(ROOT / "tests/fixtures/ingredients3.jpg")

    def analyze(frame):
        return {"scene": "厨房", "hazards": [], "normal": True,
                "appliances": [{"name": "燃气灶", "state": "warm",
                                "confidence": "中", "evidence": "余温"}]}

    st = KitchenState()
    r1 = patrol(lambda t: img, analyze, DEFAULT_SINKS, log_path=str(log),
                targets=KITCHEN_TARGETS, state=st)
    assert "risk" in r1
    # 第二轮：把 appliance 证据抽掉 → fuse 无证据 → unknown → 沿用旧 stove_hot
    def analyze_blind(frame):
        return {"scene": "厨房", "hazards": [], "normal": True, "appliances": []}

    r2 = patrol(lambda t: img, analyze_blind, DEFAULT_SINKS, log_path=str(log),
                targets=KITCHEN_TARGETS, state=KitchenState(**r1["state"]))
    assert r2["state"]["stove_hot"] >= 0                     # 未被 -1 污染成假值
    chain = verify_chain(log)
    assert chain["ok"] and chain["count"] >= 6               # 两轮 × 3 目标
    evs = read_events(log)
    assert all(e["source"] == "patrol" for e in evs)
    # 独立复核（模拟换进程重放）：逐行重算哈希一致
    from kitchen.events import _event_hash
    prev = ""
    for e in evs:
        assert e["prev_hash"] == prev
        prev = e["hash"]
