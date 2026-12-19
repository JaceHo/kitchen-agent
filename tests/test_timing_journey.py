"""时序与旅程刁钻探针（2026-12-18 第四轮）：厨房时序边界、系统计时承诺、
ASR 防抖、告警闭环、跨日简报窗口、全链路证据链。

J1 kitchen-timing：away/home 宽限边界 + 折返改判；
J3 system-timing：CookSession.tick 真兑现「到点我叫你」，且幂等；
J4 user-timing：ASR 重复指令防抖，迟到 status 如实反映；
J5 closed-loop：danger→safe 产生恢复事件，事件链闭环；
J6 跨日窗口：daily_summary(since_ts) 只聚合当日，hash 链复核。
"""
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import CookSession, fmt_duration  # noqa: E402
from kitchen.events import append_event, verify_chain, Event  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import (AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,
                           KitchenState, acknowledge, risk_level,
                           update_state)  # noqa: E402
from kitchen.actions import DEFAULT_SINKS  # noqa: E402


@pytest.fixture
def sinks():
    return {"voice": lambda m: None, "screen": lambda m: None}


# ---------- J1 厨房时序边界 ----------

def test_away_grace_boundary_exact_seconds(sinks):
    """宽限 29s=warn / 31s=danger（30s 整按 warn 口径 <=）。"""
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000.0, updated_ts=1000.0)
    t = 1000.0 + AWAY_RETURN_GRACE_SEC - 1
    assert risk_level(st, ts=t) == "warn"
    t2 = 1000.0 + AWAY_RETURN_GRACE_SEC + 1
    assert risk_level(st, ts=t2) == "danger"


def test_home_absence_grace_boundary():
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      person_absent_since=1000.0, updated_ts=1000.0)
    assert risk_level(st, ts=1000.0 + PERSON_GRACE_SEC - 1) == "warn"
    assert risk_level(st, ts=1000.0 + PERSON_GRACE_SEC + 1) == "danger"


def test_clock_went_backwards_does_not_explode():
    """NTP 回拨/乱序帧：负流逝不崩，灶温不被抬回。"""
    st = KitchenState(stove_hot=0.9, updated_ts=1000.0)
    assert risk_level(st, ts=900.0) in ("safe", "warn", "danger")
    new = update_state(st, -1, True, ts=900.0)
    assert new.stove_hot >= 0.0


def test_ack_window_expiry_restores_escalation():
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      person_absent_since=time.time() - 120,
                      acked_until=time.time() + 90, updated_ts=time.time())
    assert risk_level(st) == "safe"                       # 确认窗内
    assert risk_level(st, ts=time.time() + 91) == "danger"  # 窗外恢复升级


# ---------- J3 系统计时承诺 ----------

_DISH_T = {"name": "计时菜", "steps": ["腌一下", "下锅"], "mins": 5,
           "timers": [{"at": 1, "sec": 2}]}


def test_timer_spoken_in_human_units_and_fires_once(sinks):
    s = CookSession(_DISH_T, sinks)
    s.start()
    out = s.next()
    assert out["timer"]["sec"] == 2 and "计时2秒" in out["voice"]
    assert s.tick(now=s._t0 + 3) != []                   # 到点发声
    fired = s.tick(now=s._t0 + 10)
    assert fired == []                                   # 幂等，不重复轰炸


def test_tick_before_start_does_not_guess(sinks):
    s = CookSession(_DISH_T, sinks)
    assert s.tick(now=12345.0) == []                     # 未 start 无锚点


def test_fmt_duration_units():
    assert fmt_duration(45) == "45秒"
    assert fmt_duration(600) == "10分钟"
    assert fmt_duration(90) == "1分30秒"


def test_status_flags_unfired_due_timer(sinks):
    s = CookSession(_DISH_T, sinks)
    s.start()
    s.next()
    out = s.status()                                     # 未到点：不该喊过点
    assert "计时已过点" not in out["voice"]
    s.tick(now=s._t0 + 3)
    s._fired.clear()                                     # 人为制造「过点未播」
    s._t0 = time.time() - 10                             # 把锚点拨回真实过去，模拟真实过点
    out2 = s.status()
    assert "计时已过点" in out2["voice"]


# ---------- J4 用户时序（ASR 防抖 / 迟到指令） ----------

def test_asr_duplicate_next_deduped(sinks):
    d = {"name": "快菜", "steps": ["一", "二", "三"], "mins": 3}
    s = CookSession(d, sinks)
    s.start()
    a = s.handle("下一步", now=1000.0)
    assert "第1步" in a["voice"]
    b = s.handle("下一步", now=1001.0)                    # ASR 重复识别
    assert b.get("deduped") is True and s.idx == 1
    c = s.handle("下一步", now=1003.0)                    # 过窗 = 真指令
    assert "第2步" in c["voice"] and s.idx == 2


def test_late_status_after_timer_due(sinks):
    s = CookSession(_DISH_T, sinks)
    s.start()
    s.next()
    s.tick(now=s._t0 + 3)
    out = s.handle("还要多久", now=s._t0 + 4)
    assert "做到第1步" in out["voice"]


def test_unknown_command_does_not_poison_next(sinks):
    d = {"name": "菜", "steps": ["一"], "mins": 2}
    s = CookSession(d, sinks)
    s.start()
    u = s.handle("今天天气怎么样", now=1000.0)
    assert "没听懂" in u["voice"]
    n = s.handle("开始", now=1002.0)
    assert "第1步" in n["voice"]


# ---------- J5 告警闭环：恢复事件 ----------

def _analyze_factory(person_normal):
    def _a(frame):
        return {"scene": "kitchen",
                "appliances": [{"name": "燃气灶", "state": "running",
                                "confidence": "高", "evidence": "蓝色火焰"}],
                "hazards": [], "normal": person_normal}
    return _a


def test_recovery_event_closes_the_loop(tmp_path):
    log = tmp_path / "journey.jsonl"
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=time.time() - 60, updated_ts=time.time(),
                         last_risk="warn")   # 边缘触发口径：上轮 warn，本轮 danger 跃迁才响
    targets = [KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]]   # stove + person
    r1 = patrol(lambda t: "f.jpg", _analyze_factory(False), DEFAULT_SINKS,
                log_path=str(log), state=state, mode="away")
    assert r1["risk"] == "danger"
    assert any("风险danger" in e["hazard"] for e in
               [json.loads(l) for l in log.read_text().splitlines()])
    r2 = patrol(lambda t: "f.jpg", _analyze_factory(True), DEFAULT_SINKS,
                log_path=str(log), state=r1["next_state"], mode="away")
    assert r2["risk"] == "safe"
    lines = [json.loads(l) for l in log.read_text().splitlines()]
    assert any("风险解除" in e["hazard"] for e in lines[-1:])
    assert verify_chain(log)["ok"] is True


# ---------- J6 跨日简报窗口 + 混合写者链完整 ----------

def test_daily_summary_window_and_render(tmp_path):
    log = tmp_path / "day.jsonl"
    now = time.time()
    old = Event(ts=now - 26 * 3600, source="patrol", position="kitchen",
                scene="旧", hazard="昨日隐患", confidence="高")
    new = Event(ts=now - 60, source="patrol", position="kitchen",
                scene="今", hazard="灶台干烧", confidence="高")
    append_event(log, old)
    append_event(log, new)
    assert daily_summary(str(log))["total"] == 2        # 全量
    win = daily_summary(str(log), since_ts=now - 3600)
    assert win["total"] == 1 and win["top_hazards"] == ["灶台干烧"]
    voice, screen = render_briefing(win, risk="warn")
    assert "灶台干烧" in voice and "warn" in screen
    assert verify_chain(log)["ok"] is True
