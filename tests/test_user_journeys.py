"""用户用例全面测试（dev mode）：场景 / 故事 / 用户旅程 / 用户时序 /
系统时序 / 厨房时序 —— 六组角度，确定性假时钟为主，真模型链路为可选 live。

对应老板要求（2026-12-18）：「场景，故事，用户旅程，用户时序，系统时序，厨房时序」。
所有断言可复算；live 组在本地 llama.cpp :8081 不可达时自动 SKIP。
"""
import json
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import DEFAULT_SINKS, run  # noqa: E402
from kitchen.cooking import (CookSession, console_sinks, dish_name, parse_command,
                             recommend_or_tell)  # noqa: E402
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402
from kitchen.state import (ACK_SEC, AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,
                           KitchenState, acknowledge, risk_level, update_state)  # noqa: E402

T0 = 1700000000.0          # 固定「系统起点」，一切时序可复算


def _hot(person: bool, mode: str | None = None, stove: float = 0.8):
    st = KitchenState()
    st = update_state(st, stove, person, ts=T0, mode=mode)
    return st


# ─────────────────────────── A · 用户旅程：技能一（一天） ───────────────────────────

def test_journey_safety_day_arc(tmp_path):
    """故事：早晨正常做饭 → 出门忘关火 → 升级 → 确认 → 冷却 → 回家。"""
    st = _hot(True)                                       # 在家做饭
    assert risk_level(st, ts=T0) == "safe"
    st = update_state(st, 0.9, False, ts=T0 + 60, mode="away")   # 「我出门了」
    assert risk_level(st, ts=T0 + 70) == "warn"           # 折返宽限内
    assert risk_level(st, ts=T0 + 60 + AWAY_RETURN_GRACE_SEC + 1) == "danger"
    st_ack = acknowledge(st, ts=T0 + 90)                  # 用户途中喊「我在这里」
    assert risk_level(st_ack, ts=T0 + 91) == "safe"
    late = T0 + 60 * 40                                   # 40 分钟后灶凉
    assert risk_level(st_ack, ts=late) == "safe"


def test_journey_safety_voice_commands_drive_mode():
    """语音指令驱动模式切换：「我出门了」→ away；「我回来了」→ home。"""
    st = _hot(True)
    st = update_state(st, 0.9, False, ts=T0 + 10, mode="away")
    assert st.mode == "away"
    st = update_state(st, 0.9, True, ts=T0 + 11, mode="home")
    assert st.mode == "home" and st.person_present
    assert risk_level(st, ts=T0 + 12) == "safe"


# ─────────────────────────── B · 用户旅程：技能二（一顿饭） ───────────────────────────

def test_journey_cooking_decide_before_cooking(tmp_path):
    """故事：拍一下台面 → 推荐（先于拿菜）→ 备菜 → 分步教学 → 计时 → 完成存档。"""
    rec = recommend_or_tell(["西红柿", "鸡蛋", "土豆"])
    assert len(rec["dishes"]) == 2                        # 两菜方向
    dish = rec["dishes"][0]

    sinks = {"voice": lambda m: None, "screen": lambda m: None}
    sess = CookSession(dish, sinks)
    sess.start()
    timers = []
    done = False
    for _ in range(len(sess.steps) + 1):                  # 多喊一次 → done
        out = sess.next()
        if out.get("timer"):
            timers.append(out["timer"])
        done = out["done"]
    assert done

    log = tmp_path / "events.dev.jsonl"
    ev = Event(ts=T0, source="voice", position="kitchen",
               scene=dish_name(dish), hazard="", confidence="高",
               score=0.0, verdict={"steps": len(sess.steps), "timers": timers},
               actions=["say"], evidence="")
    append_event(log, ev)
    assert verify_chain(log)["ok"] is True


# ─────────────────────────── C · 用户时序边界（表驱动） ───────────────────────────

@pytest.mark.parametrize("mode,person,delta,expect", [
    ("away", False, AWAY_RETURN_GRACE_SEC - 1, "warn"),
    ("away", False, AWAY_RETURN_GRACE_SEC + 1, "danger"),
    ("home", False, PERSON_GRACE_SEC - 1, "warn"),
    ("home", False, PERSON_GRACE_SEC + 1, "danger"),
])
def test_user_timing_grace_boundaries(mode, person, delta, expect):
    st = _hot(person, mode=mode)
    assert risk_level(st, ts=T0 + delta) == expect


def test_ack_window_boundary():
    # 口径（第四轮并发探针后）：acknowledge 只开确认窗、不伪造视觉信号；
    # 窗口内 safe；窗口过后回归正常规则（此处 away 超宽限 → danger）。
    st = _hot(False, mode="away")
    st = acknowledge(st, ts=T0 + 50)
    assert st.person_present is False                       # 语音确认不改视觉信号
    assert risk_level(st, ts=T0 + 50 + ACK_SEC - 1) == "safe"
    assert risk_level(st, ts=T0 + 50 + ACK_SEC + 1) == "danger"
    # 窗内人站回灶台边：视觉优先，双重保险
    st_back = update_state(st, 0.9, True, ts=T0 + 60)
    assert risk_level(st_back, ts=T0 + 61) == "safe"


def test_stove_cooling_curve():
    st = _hot(False, mode="away")
    hot = st.stove_hot
    cooled = st.evolved(T0 + 60 * 20)                    # 20 分钟
    assert cooled.stove_hot < hot
    assert risk_level(st, ts=T0 + 60 * 20) == "safe"      # 凉了不再报警


# ─────────────────────────── D · 系统时序与证据链 ───────────────────────────

def test_system_timing_chain_order_and_integrity(tmp_path):
    log = tmp_path / "chain.jsonl"
    t = T0
    for i, hz in enumerate(["明火离人", "水龙头未关", "", ""]):
        ev = Event(ts=t, source="vision", position="kitchen",
                   scene="巡检", hazard=hz, confidence="中",
                   score=0.6, verdict={}, actions=["screen_alert"], evidence="f.jpg")
        append_event(log, ev)
        t += 1
    chain = verify_chain(log)
    assert chain == {"ok": True, "count": 4, "broken_at": None}
    lines = log.read_text().splitlines()
    assert [json.loads(x)["ts"] for x in lines] == sorted(json.loads(x)["ts"] for x in lines)
    assert all(json.loads(lines[i])["prev_hash"] == json.loads(lines[i - 1])["hash"]
               for i in range(1, 4))


def test_chain_tamper_detected(tmp_path):
    log = tmp_path / "chain.jsonl"
    for i in range(3):
        append_event(log, Event(ts=T0 + i, source="vision", position="kitchen",
                                scene="s", hazard=f"h{i}", confidence="低"))
    lines = log.read_text().splitlines()
    mid = json.loads(lines[1])
    mid["hazard"] = "篡改"
    lines[1] = json.dumps(mid, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rep = verify_chain(log)
    assert rep["ok"] is False and rep["broken_at"] == 2


def test_two_events_same_second_are_distinguishable(tmp_path):
    log = tmp_path / "chain.jsonl"
    a = append_event(log, Event(ts=T0, source="vision", position="kitchen",
                                scene="s", hazard="A", confidence="低"))
    b = append_event(log, Event(ts=T0, source="vision", position="kitchen",
                                scene="s", hazard="B", confidence="低"))
    assert a != b


# ─────────────────────────── E · 厨房时序（会话内） ───────────────────────────

def _timed_dish():
    return {"name": "计时菜", "needs": ["鸡蛋"], "mins": 15,
            "steps": ["打蛋", "下锅煎 3 分钟", "翻面再煎 2 分钟", "出锅"],
            "timers": [{"at": 2, "sec": 180}, {"at": 3, "sec": 120}]}


def test_kitchen_timing_timer_alignment():
    s = CookSession(_timed_dish(), {"voice": lambda m: None})
    s.start()
    r1 = s.next()
    assert r1["timer"] is None                            # 第1步无计时
    r2 = s.next()
    assert r2["timer"] == {"at": 2, "sec": 180}           # 计时挂在第2步
    r3 = s.next()
    assert r3["timer"] == {"at": 3, "sec": 120}


def test_kitchen_timing_switch_recomputes_timer():
    s = CookSession(_timed_dish(), {"voice": lambda m: None})
    s.start(); s.next(); s.next(); s.next()               # 走到第3步末
    back = s.switch(2)
    assert back["timer"] == {"at": 2, "sec": 180}        # 回到第2步计时不丢
    assert s.idx == 2


def test_kitchen_timing_timer_beyond_steps_is_inert():
    d = _timed_dish()
    d["timers"] = [{"at": 9, "sec": 60}]                  # 指向不存在的步骤
    s = CookSession(d, {"voice": lambda m: None})
    s.start()
    outs = [s.next() for _ in range(len(d["steps"]))]
    assert all(o.get("timer") is None for o in outs)


def test_two_dishes_sessions_are_independent():
    a, b = _timed_dish(), {"name": "第二道", "needs": ["土豆"], "mins": 8,
                           "steps": ["切", "炒"], "timers": []}
    sa, sb = CookSession(a, {"voice": lambda m: None}), CookSession(b, {"voice": lambda m: None})
    sa.start(); sa.next()
    sb.start()
    assert sb.idx == 0 and sb.done is False               # 新会话状态重置
    assert sa.idx == 1                                    # 旧会话不受影响


# ─────────────────────────── F · 全链路（dev 真模型，可选 live） ───────────────────────────

def _llama_up() -> bool:
    try:
        socket.create_connection(("127.0.0.1", 8081), timeout=2).close()
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _llama_up(), reason="本地 llama.cpp :8081 不在跑（非 live 环境）")
def test_live_e2e_patrol_and_session(tmp_path):
    """dev 模式真实链路：真模型判帧 → 证据链落盘 → 语音指令驱动会话。"""
    from kitchen.vision import analyze_image
    from kitchen.patrol import KITCHEN_TARGETS, patrol

    img = str(ROOT / "tests/fixtures/ingredients3.jpg")
    log = tmp_path / "events.dev.jsonl"
    rep = patrol(lambda t: img, analyze_image, DEFAULT_SINKS, log_path=str(log))
    # 不传 state 时如实 unknown（patrol 口径：无状态机输入不编造风险等级）
    assert rep["risk"] in ("safe", "warn", "danger", "unknown")
    assert verify_chain(log)["ok"] is True

    rec = recommend_or_tell(["鸡蛋"])
    sess = CookSession(rec["dishes"][0], console_sinks())
    sess.start()
    act, arg = parse_command("下一步")
    assert act == "next"
    sess.next()
