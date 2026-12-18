"""场景/旅程级全面探针（dev mode，2026-12-18 第四轮）。

六组角度：用户旅程 / 用户时序边界 / 厨房时序（会话内）/ 系统时序与证据链 /
系统可用性解耦 / 简报时间窗。确定性假时钟为主；live 组在本地 llama.cpp :8081
不可达时自动 SKIP。全部断言可复算。

合并说明：并行会话曾产出同题的 tests/test_user_journeys.py（含两处错误断言），
已按「同题不重复」原则并入本文件后删除。
"""
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import DEFAULT_SINKS  # noqa: E402
from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import (CookSession, console_sinks, inventory_from_photos,  # noqa: E402
                             parse_command, recommend_or_tell)
from kitchen.events import Event, append_event, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import (ACK_SEC, AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,  # noqa: E402
                           STOVE_HOT_THRESHOLD, KitchenState, acknowledge,
                           risk_level, update_state)

T0 = 1_700_000_000.0          # 固定「系统起点」，一切时序可复算


def _hot(person: bool, mode: str | None = None, stove: float = 0.9):
    return update_state(KitchenState(), stove, person, ts=T0, mode=mode)


# ─────────── A · 用户旅程：技能一（一天）+ 语音驱动模式 ───────────

def test_journey_away_overstay_return_without_word():
    st = _hot(True)                                       # 在家做饭
    assert risk_level(st, ts=T0) == "safe"
    st = update_state(st, 0.9, False, ts=T0 + 60, mode="away")   # 「我出门了」
    assert risk_level(st, ts=T0 + 70) == "warn"                    # 折返宽限内
    assert risk_level(st, ts=T0 + 60 + AWAY_RETURN_GRACE_SEC + 1) == "danger"
    back = update_state(st, -1.0, True, ts=T0 + 90)      # 折返，没喊「我回来了」
    assert risk_level(back, ts=T0 + 91) == "safe"        # 实时视觉优先于陈旧模式标签
    assert back.mode == "away"


def test_journey_ack_window_expires_into_danger():
    st = _hot(False, mode="away")
    acked = acknowledge(st, ts=T0 + 10)
    assert risk_level(acked, ts=T0 + 10 + ACK_SEC - 1) == "safe"
    assert risk_level(acked, ts=T0 + 10 + ACK_SEC + 1) == "danger"
    assert acked.person_present is False                  # ack 不伪造视觉信号


def test_journey_voice_commands_drive_mode():
    st = _hot(True)
    st = update_state(st, 0.9, False, ts=T0 + 10, mode="away")
    assert st.mode == "away"
    st = update_state(st, 0.9, True, ts=T0 + 11, mode="home")   # 「我回来了」
    assert st.mode == "home" and st.person_present
    assert risk_level(st, ts=T0 + 12) == "safe"


# ─────────── B · 用户时序边界（表驱动） ───────────

@pytest.mark.parametrize("mode,delta,expect", [
    ("away", AWAY_RETURN_GRACE_SEC - 1, "warn"),
    ("away", AWAY_RETURN_GRACE_SEC + 1, "danger"),
    ("home", PERSON_GRACE_SEC - 1, "warn"),
    ("home", PERSON_GRACE_SEC + 1, "danger"),
])
def test_user_timing_grace_boundaries(mode, delta, expect):
    st = _hot(False, mode=mode)
    assert risk_level(st, ts=T0 + delta) == expect


# ─────────── C · 厨房时序：衰减 / unknown / 阈值 / 冷却 ───────────

def test_stove_cooling_curve_and_floor():
    st = _hot(True)
    assert st.evolved(T0 + 300).stove_hot == pytest.approx(0.9 - 0.04 * 5)   # 夹具热度 0.9，300s→0.7
    assert st.evolved(T0 + 36_000).stove_hot == 0.0
    away = _hot(False, mode="away")
    assert risk_level(away, ts=T0 + 60 * 20) == "safe"   # 凉了不再报警


def test_unknown_frame_keeps_heat():
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      person_absent_since=T0, updated_ts=T0)
    held = update_state(st, -1.0, False, ts=T0 + 600)   # 断帧：不清零、不伪造
    assert held.stove_hot > 0


def test_threshold_inclusive_only_at_zero_elapsed():
    edge = KitchenState(mode="away", stove_hot=STOVE_HOT_THRESHOLD,
                        person_present=False, away_since=T0, updated_ts=T0)
    assert risk_level(edge, ts=T0) == "warn"             # >= 判热；刚离家在宽限内
    hot = KitchenState(mode="away", stove_hot=0.6, person_present=False,
                       away_since=T0, updated_ts=T0)
    assert risk_level(hot, ts=T0 + AWAY_RETURN_GRACE_SEC) == "warn"
    assert risk_level(hot, ts=T0 + AWAY_RETURN_GRACE_SEC + 1) == "danger"


# ─────────── D · 系统时序与证据链 ───────────

def test_system_timing_chain_order_same_second_distinguishable(tmp_path):
    log = tmp_path / "chain.jsonl"
    t = T0
    for i in range(4):
        append_event(log, Event(ts=t, source="vision", position="kitchen",
                                scene="巡检", hazard=f"h{i}", confidence="中",
                                score=0.6, verdict={}, actions=["screen_alert"],
                                evidence="f.jpg"))
        t += 1
    a = append_event(log, Event(ts=T0, source="vision", position="kitchen",
                                scene="s", hazard="A", confidence="低"))
    b = append_event(log, Event(ts=T0, source="vision", position="kitchen",
                                scene="s", hazard="B", confidence="低"))
    assert a != b                                       # 同一秒两条仍可区分
    assert verify_chain(log) == {"ok": True, "count": 6, "broken_at": None}
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [e["ts"] for e in lines[:4]] == sorted(e["ts"] for e in lines[:4])
    assert all(lines[i]["prev_hash"] == lines[i - 1]["hash"] for i in range(1, 6))


def test_chain_tamper_detected_and_missing_head(tmp_path):
    log = tmp_path / "e.jsonl"
    for i in range(3):
        append_event(log, Event(ts=T0 + i, source="vision", position="kitchen",
                                scene="s", hazard=f"h{i}", confidence="中"))
    lines = log.read_text().splitlines()
    mid = json.loads(lines[1]); mid["hazard"] = "被篡改"
    lines[1] = json.dumps(mid, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n")
    rep = verify_chain(log)
    assert not rep["ok"] and rep["broken_at"] == 2
    log.write_text("\n".join(lines[1:]) + "\n")          # 抽掉首行
    assert verify_chain(log)["broken_at"] == 1


def test_concurrent_append_does_not_break_chain(tmp_path):
    log = tmp_path / "concurrent.jsonl"

    def worker(k):
        for i in range(25):
            append_event(log, Event(ts=T0 + k * 25 + i, source="t",
                                    position="kitchen", scene="s",
                                    hazard=f"{k}-{i}", confidence="低"))

    ths = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
    [t.start() for t in ths]; [t.join() for t in ths]
    res = verify_chain(log)
    assert res["ok"] and res["count"] == 100, res


# ─────────── E · 厨房时序（会话内）：计时器对齐与隔离 ───────────

def _timed_dish():
    return {"name": "计时菜", "needs": ["鸡蛋"], "mins": 15,
            "steps": ["打蛋", "下锅煎 3 分钟", "翻面再煎 2 分钟", "出锅"],
            "timers": [{"at": 2, "sec": 180}, {"at": 3, "sec": 120}]}


def test_kitchen_timing_timer_alignment_and_switch_recompute():
    s = CookSession(_timed_dish(), {"voice": lambda m: None})
    s.start()
    assert s.next()["timer"] is None                     # 第1步无计时
    assert s.next()["timer"] == {"at": 2, "sec": 180}    # 计时挂在第2步
    s.next(); s.next()                                   # 走到第4步
    back = s.switch(2)
    assert back["timer"] == {"at": 2, "sec": 180}        # 回到第2步计时不丢
    assert s.idx == 2


def test_kitchen_timing_timer_beyond_steps_is_inert():
    d = _timed_dish(); d["timers"] = [{"at": 9, "sec": 60}]
    s = CookSession(d, {"voice": lambda m: None})
    s.start()
    outs = [s.next() for _ in range(len(d["steps"]))]
    assert all(o.get("timer") is None for o in outs)


def test_two_dishes_sessions_are_independent():
    a = _timed_dish()
    b = {"name": "第二道", "needs": ["土豆"], "mins": 8,
         "steps": ["切", "炒"], "timers": []}
    sa, sb = CookSession(a, {}), CookSession(b, {})
    sa.start(); sa.next(); sb.start()
    assert sb.idx == 0 and sb.done is False              # 新会话状态重置
    assert sa.idx == 1                                   # 旧会话不受影响


# ─────────── F · 做菜旅程（盘点→推荐→会话→简报） ───────────

def test_cooking_journey_inventory_recommend_session_briefing(tmp_path, capsys):
    frames = {"a": ["西红柿", "鸡蛋"], "b": ["番茄", "鸡蛋", "土豆"]}

    def fake_recognize(path, **kw):
        name = Path(path).stem
        if name == "bad":
            raise ConnectionError("camera busy")
        return {"ingredients": frames[name]}

    inv = inventory_from_photos(["a.jpg", "b.jpg", "bad.jpg"],
                                recognize=fake_recognize)
    assert inv["failed"] == 1 and inv["sources"] == 3
    assert set(inv["ingredients"]) == {"西红柿", "鸡蛋", "土豆"}   # 去重 + 别名归一

    rec = recommend_or_tell(inv["ingredients"])
    assert len(rec["dishes"]) == 2                        # 两菜方向
    sess = CookSession(rec["dishes"][0], console_sinks())
    sess.start()
    timers, done = [], False
    for cmd in ["下一步", "下一步", "重复", "换第1步", "还要多久"]:
        act, arg = parse_command(cmd)
        out = {"next": sess.next, "repeat": sess.repeat}.get(act,
               lambda: sess.status())()
        if out.get("timer"):
            timers.append(out["timer"])
        done = out["done"]
    for _ in range(len(sess.steps) + 1):
        out = sess.next()
        if out.get("timer"):
            timers.append(out["timer"])
        done = out["done"]
    assert done
    assert "【语音】" in capsys.readouterr().out
    if sess.timers:
        assert timers                                       # 计时器确实挂到步骤上

    log = tmp_path / "day.jsonl"
    append_event(log, Event(ts=T0, source="vision", position="kitchen",
                            scene="灶台", hazard="明火离人", confidence="高",
                            score=0.9))
    append_event(log, Event(ts=T0 + 60, source="vision", position="kitchen",
                            scene="水槽", hazard="", confidence="低"))
    summ = daily_summary(str(log), since_ts=T0 - 1)
    assert summ["total"] == 2 and summ["high"] == 1
    voice, _ = render_briefing(summ, risk="danger")
    assert "尽快回去查看" in voice and verify_chain(log)["ok"]


# ─────────── G · 系统可用性解耦：巡检与做菜交错 + 相机抽风 ───────────

def test_interleaved_patrol_and_cooking_survive_camera_glitch(tmp_path, capsys):
    log = tmp_path / "interleave.jsonl"
    img = str(ROOT / "tests/fixtures/ingredients3.jpg")
    calls = {"n": 0}

    def flaky_analyze(frame):
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError("model slow")
        return {"scene": "台面", "hazards": [], "normal": True, "appliances": []}

    rep = patrol(lambda t: img, flaky_analyze, DEFAULT_SINKS, log_path=str(log),
                 targets=KITCHEN_TARGETS[:2])
    assert rep["points"] == 2 and rep["abnormal"] == ["水槽"]
    assert rep["risk"] == "unknown"                       # 无 state 如实报 unknown
    evs = [json.loads(l) for l in log.read_text().splitlines()]
    assert any("判定失败转人工" in e["hazard"] for e in evs)
    assert verify_chain(log)["ok"]

    sess = CookSession({"name": "并行菜", "steps": ["一", "二"], "mins": 4},
                       console_sinks())
    sess.start(); sess.next()
    assert "【语音】" in capsys.readouterr().out


# ─────────── H · 简报时间窗边界 ───────────

def test_briefing_window_boundaries(tmp_path):
    now = T0 + 86_400
    log = tmp_path / "win.jsonl"
    for ts in (now - 86_401, now - 86_399, now + 3_600):  # 窗外 / 窗内 / 未来戳
        append_event(log, Event(ts=ts, source="vision", position="kitchen",
                                scene="s", hazard="x", confidence="低"))
    assert daily_summary(str(log), since_ts=now - 86_400)["total"] == 2  # 信任设备时钟
    exact = tmp_path / "exact.jsonl"
    append_event(exact, Event(ts=now - 86_400, source="v", position="kitchen",
                              scene="s"))
    assert daily_summary(str(exact), since_ts=now - 86_400)["total"] == 1
    empty_voice, _ = render_briefing({"total": 0, "by_confidence": {},
                                      "top_hazards": [], "high": 0})
    assert "巡逻一下" in empty_voice


# ─────────── I · live：dev 真模型全链路（可选） ───────────

def _llama_up() -> bool:
    try:
        socket.create_connection(("127.0.0.1", 8081), timeout=2).close()
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _llama_up(), reason="本地 llama.cpp :8081 不在跑")
def test_live_e2e_patrol_and_session(tmp_path):
    from kitchen.vision import analyze_image

    img = str(ROOT / "tests/fixtures/ingredients3.jpg")
    log = tmp_path / "events.dev.jsonl"
    rep = patrol(lambda t: img, analyze_image, DEFAULT_SINKS, log_path=str(log),
                 state=KitchenState(person_present=True, updated_ts=T0))
    assert rep["risk"] in ("safe", "warn", "danger")
    assert verify_chain(log)["ok"]

    rec = recommend_or_tell(["鸡蛋"])
    sess = CookSession(rec["dishes"][0], console_sinks())
    sess.start()
    assert parse_command("下一步") == ("next", None)
    sess.next()
