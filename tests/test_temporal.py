"""时序 / 旅程 / 故事向刁钻测试（2026-12-18 第四轮，dev mode）。

T1 灶热衰减与阈值边界      T2 「我在这里」确认窗       T3 模式切换/折返宽限
T4 事件链完整性+并发追加    T5 全用户旅程（故事串讲）    T6 会话计时与完成后复活
"""
import json
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))

from kitchen.actions import DEFAULT_SINKS, run  # noqa: E402
from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import CookSession, console_sinks, parse_command  # noqa: E402
from kitchen.events import Event, append_event, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import (AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,  # noqa: E402
                           STOVE_HOT_THRESHOLD, KitchenState,
                           acknowledge, risk_level, update_state)


# ---------- T1 灶热衰减与阈值边界 ----------

def test_decay_clamps_at_zero_and_never_negative():
    st = KitchenState(stove_hot=0.9, person_present=False,
                      updated_ts=1000.0)
    ev = st.evolved(1000.0 + 60 * 60)          # 60 分钟
    assert ev.stove_hot == 0.0                  # 夹紧到 0，不出现负数


def test_threshold_boundary_inclusive():
    hot = KitchenState(stove_hot=STOVE_HOT_THRESHOLD, person_present=False,
                       updated_ts=time.time())
    cold = KitchenState(stove_hot=STOVE_HOT_THRESHOLD - 0.01,
                        person_present=False, updated_ts=time.time())
    assert risk_level(hot, ts=hot.updated_ts) in ("warn", "danger")
    assert risk_level(cold, ts=cold.updated_ts) == "safe"


def test_clock_rewind_does_not_age_stove():   # 系统时钟回拨：只保守不衰减
    st = KitchenState(stove_hot=0.9, updated_ts=1000.0)
    assert st.evolved(999.0).stove_hot == 0.9


def test_future_away_since_is_conservative_warn():
    now = time.time()
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=now + 3600, updated_ts=now)
    assert risk_level(st, ts=now) == "warn"     # 未来时间戳 -> 负时长 -> 按刚离家


# ---------- T2 「我在这里」确认窗 ----------

def test_ack_window_downgrades_then_expires():
    now = 1000.0
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=now - 600, updated_ts=now)   # 早已 danger
    assert risk_level(st, ts=now) == "danger"
    acked = acknowledge(st, ts=now)
    assert risk_level(acked, ts=now + 89) == "safe"             # 窗内
    assert risk_level(acked, ts=now + 91) == "danger"           # 窗外恢复原判


def test_ack_does_not_fabricate_person_present():
    now = 1000.0
    st = KitchenState(stove_hot=0.9, person_present=False, updated_ts=now)
    acked = acknowledge(st, ts=now)
    assert acked.person_present is False          # 语音确认不改视觉信号（旧 bug 锁死）
    late = KitchenState(**{**acked.__dict__, "stove_hot": 0.9})
    assert risk_level(late, ts=now + 91) == "warn"    # 窗外 1 秒：衰减可忽略，仍热且无确认 -> warn


# ---------- T3 模式切换 / 折返宽限 ----------

def test_away_grace_boundary_inclusive():
    now = 1000.0
    base = dict(mode="away", stove_hot=0.9, person_present=False, updated_ts=now)
    inside = KitchenState(**base, away_since=now - AWAY_RETURN_GRACE_SEC)
    outside = KitchenState(**base, away_since=now - AWAY_RETURN_GRACE_SEC - 0.001)
    assert risk_level(inside, ts=now) == "warn"
    assert risk_level(outside, ts=now) == "danger"


def test_home_absent_grace_boundary():
    now = 1000.0
    base = dict(mode="home", stove_hot=0.9, person_present=False, updated_ts=now)
    inside = KitchenState(**base, person_absent_since=now - PERSON_GRACE_SEC + 1)
    outside = KitchenState(**base, person_absent_since=now - PERSON_GRACE_SEC - 1)
    assert risk_level(inside, ts=now) == "warn"
    assert risk_level(outside, ts=now) == "danger"


def test_mode_switch_sets_and_clears_away_since():
    now = 1000.0
    st = KitchenState(updated_ts=now)
    away = update_state(st, 0.9, False, ts=now, mode="away")
    assert away.mode == "away" and away.away_since == now
    back = update_state(away, 0.9, True, ts=now + 5, mode="home")
    assert back.mode == "home" and back.away_since is None
    assert back.person_absent_since is None


def test_return_to_stove_overrides_away_label():   # 已修的口径：实时视觉最高优先
    now = 1000.0
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=now - 999, updated_ts=now)
    assert risk_level(st, ts=now) == "danger"
    home = update_state(st, 0.9, True, ts=now)
    assert risk_level(home, ts=now) == "safe"


# ---------- T4 事件链完整性 + 并发追加 ----------

def _mk(i):
    return Event(ts=time.time(), source="t", position="p", scene="s",
                 hazard=f"h{i}", confidence="中", score=0.5)


def test_chain_breaks_on_tampering(tmp_path):
    log = tmp_path / "e.jsonl"
    append_event(log, _mk(1))
    append_event(log, _mk(2))
    lines = log.read_text().splitlines()
    d = json.loads(lines[0]); d["hazard"] = "篡改"
    lines[0] = json.dumps(d, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n")
    res = verify_chain(log)
    assert not res["ok"] and res["broken_at"] == 1


def test_chain_broken_by_reordered_lines(tmp_path):
    log = tmp_path / "e.jsonl"
    e1, e2 = _mk(1), _mk(2)
    h1 = append_event(log, e1)
    append_event(log, e2)
    lines = log.read_text().splitlines()
    d = json.loads(lines[1]); d["prev_hash"] = "deadbeef"
    lines[1] = json.dumps(d, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n")
    assert not verify_chain(log)["ok"]


def test_concurrent_appends_all_valid_json(tmp_path):
    log = tmp_path / "e.jsonl"

    def worker(n):
        for i in range(20):
            append_event(log, _mk(n * 100 + i))

    ts_ = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    [t.start() for t in ts_]
    [t.join() for t in ts_]
    lines = log.read_text().splitlines()
    assert len(lines) == 120                       # 无丢行
    for ln in lines:
        json.loads(ln)                             # 无半截 JSON（O_APPEND 原子性）


def test_backfilled_past_events_allowed(tmp_path):
    """补录过去的事件（如补拍素材回放）允许入链——链保因果追加，不校验 ts 单调。"""
    log = tmp_path / "e.jsonl"
    append_event(log, Event(ts=time.time(), source="t", position="p",
                            scene="s", hazard="now", confidence="低", score=0.1))
    append_event(log, Event(ts=1.0, source="t", position="p",
                            scene="s", hazard="past", confidence="低", score=0.1))
    res = verify_chain(log)
    assert res["ok"] and res["count"] == 2


# ---------- T5 全用户旅程（一个晚上的故事） ----------

def test_evening_journey_end_to_end(tmp_path, capsys):
    from kitchen.cooking import inventory_from_photos, recommend_or_tell

    log = tmp_path / "events.jsonl"

    # ① 下班回家：拍台面盘点
    inv = inventory_from_photos(
        ["a.jpg", "b.jpg"],
        recognize=lambda p, **kw: {"ingredients": ["西红柿", "鸡蛋", "土豆"], "notes": ""})
    assert set(inv["ingredients"]) >= {"西红柿", "鸡蛋"} and inv["failed"] == 0

    # ② 推荐 + 开做（真菜谱数据，console 发声）
    rec = recommend_or_tell(inv["ingredients"])
    dish = rec["dishes"][0]
    sess = CookSession(dish, console_sinks())
    sess.start()
    sess.next()

    # ③ 人在灶台边巡检：灶 running、人在场 -> safe，low 事件落链
    hot_frame = {"scene": "灶台", "normal": False,
                 "appliances": [{"name": "燃气灶", "state": "running",
                                 "evidence": "蓝色火焰", "confidence": "高"}],
                 "hazards": [{"item": "灶在烧", "confidence": "高",
                              "score": 0.95}]}
    person_frame = {"scene": "厨房", "normal": True, "hazards": []}

    def analyze(frame):
        return hot_frame if frame.endswith("stove.jpg") else person_frame

    state = KitchenState()
    rep = patrol(lambda t: f"{t['id']}.jpg", analyze, DEFAULT_SINKS,
                 log_path=str(log), state=state, targets=KITCHEN_TARGETS)
    assert rep["risk"] == "safe" and rep["state"]["person_present"] is True

    # ④ 「我出门了」-> away；灶仍热，超折返宽限 -> danger，high 事件落链
    now = time.time()
    st = update_state(KitchenState(stove_hot=rep["fused"]["hot"],
                                   person_present=True),
                      rep["fused"]["hot"], False, ts=now, mode="away")
    assert risk_level(st, ts=now + AWAY_RETURN_GRACE_SEC + 1) == "danger"
    ev = Event(ts=now + AWAY_RETURN_GRACE_SEC + 1, source="journey",
               position="kitchen", scene="灶台", hazard="人离开但灶台还热",
               confidence="高", score=0.9, verdict={})
    ev.actions = run(ev, DEFAULT_SINKS)
    assert "push" in ev.actions                     # high 级处置真的触发
    append_event(log, ev)

    # ⑤ 折返关火：画面里人站在灶台边 -> safe 覆盖 away 标签
    st2 = update_state(st, 0.9, True, ts=now + 60)
    assert risk_level(st2, ts=now + 60) == "safe"

    # ⑥ 晚间简报：聚合含 danger 记录并渲染
    summary = daily_summary(str(log))
    assert summary["total"] >= 2 and "人离开但灶台还热" in summary["top_hazards"]
    voice, screen = render_briefing(summary, risk="danger", day_label="今天")
    assert "持续异常" in voice
    assert verify_chain(log)["ok"]


# ---------- T6 会话计时与完成后复活 ----------

def test_done_then_switch_revives_session(sinks):
    d = {"name": "回头菜", "steps": ["一", "二"], "mins": 5}
    s = CookSession(d, sinks)
    s.start(); s.next(); s.next(); s.next()
    assert s.done is True
    out = s.switch(1)                     # 完成后回头重做第 1 步
    assert "第1步" in out["voice"] and s.done is False and s.idx == 1
    assert "做到第1步" in s.status()["voice"]


def test_double_next_at_end_keeps_done(sinks):
    s = CookSession({"name": "完", "steps": ["一"], "mins": 2}, sinks)
    s.start(); s.next()
    a, b = s.next(), s.next()
    assert a["done"] and b["done"] and "做好了" in b["voice"]


@pytest.fixture
def sinks():
    return {"voice": lambda m: None, "screen": lambda m: None}
