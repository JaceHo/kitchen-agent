"""用户旅程 / 故事线 / 时序 综合测试（2026-12-18 第四轮：dev mode 全面用例）。

六条线，全部确定性（fake clock），只有 J6 真模型可选跑：
J1 首次使用旅程：空库存 -> 补拍合并 -> 推荐 -> 会话走完 -> done
J2 离家三连巡：safe -> warn -> danger，升级链与分级处置对齐
J3 厨房时序：灶温衰减自愈 + unknown 不伪造（沿用旧值）
J4 打断故事线：做饭会话进行中插入 danger 告警，会话不丢步；「我在这里」降级
J5 断网恢复时序：轮内失败降级 -> 恢复 -> 证据链不断
J6 真模型 e2e：本地 :8081 在线才跑（skipif）
"""
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import state as st  # noqa: E402
from kitchen.actions import DEFAULT_SINKS, run  # noqa: E402
from kitchen.cooking import (CookSession, console_sinks, merge_inventory,
                             recommend_or_tell)  # noqa: E402
from kitchen.events import Event, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402

T0 = 1700000000.0


class FakeClock:
    def __init__(self):
        self.now = T0

    def time(self):
        return self.now


def _capture(target):
    return target["id"]


def _mk_analyze(script):
    """script: frame->verdict dict 的函数。"""
    return lambda frame: script(frame)


def _stove_verdict(hot_state="running", present=True, conf="高"):
    return {
        "scene": "厨房", "normal": True, "hazards": [],
        "appliances": ([{"appliance": "燃气灶", "state": hot_state,
                         "evidence": "火焰", "confidence": conf}]
                       if hot_state else []),
    }


def _person_verdict(present):
    # person 目标：normal=True 表示人在场正常；False 表示画面无人
    return {"scene": "", "normal": present, "hazards": [], "appliances": []}


# ---------- J1 首次使用 ----------

def test_j1_first_run_journey():
    # 1) 空库存：不沉默，先引导盘点
    out = recommend_or_tell([])
    assert out["dishes"] == [] and "还没看到食材" in out["message"]
    # 2) 补拍两帧合并去重（视觉+口头）
    inv = merge_inventory([], ["西红柿", "鸡蛋"])
    inv = merge_inventory(inv, ["番茄", "小葱"])       # 番茄=西红柿 归一
    assert len(inv) == 3
    rec = recommend_or_tell(inv)
    assert rec["dishes"], "有货应推出菜"
    dish = rec["dishes"][0]
    # 3) 会话走完整道菜
    sess = CookSession(dish, console_sinks())
    sess.start()
    steps = 0
    while not sess.next()["done"]:
        steps += 1
        assert steps <= len(dish["steps"]) + 1
    assert steps == len(dish["steps"])


# ---------- J2 离家三连巡 ----------

def test_j2_left_home_escalation_journey(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr("kitchen.patrol.time", clock)
    log = tmp_path / "events.jsonl"
    attended = _mk_analyze(lambda f: (
        _stove_verdict("running", conf="高") if f == "stove" else _person_verdict(True)))
    away = _mk_analyze(lambda f: (
        _stove_verdict("running", conf="高") if f == "stove" else _person_verdict(False)))

    # 第 1 轮：人在家看着火 —— safe，无额外告警
    s = st.KitchenState()
    rep1 = patrol(_capture, attended, DEFAULT_SINKS, log_path=str(log), state=s)
    assert rep1["risk"] == "safe" and rep1["next_state"].mode == "home"
    s = rep1["next_state"]

    # 第 2 轮：喊「我出门了」，人不在 —— warn（折返宽限内），mid 级处置
    clock.now = T0 + 10
    rep2 = patrol(_capture, away, DEFAULT_SINKS, log_path=str(log), state=s,
                  mode="away")
    assert rep2["risk"] == "warn"
    s = rep2["next_state"]

    # 第 3 轮：仍无人、超 30s 宽限 —— danger，high 级处置落地
    clock.now = T0 + 60
    rep3 = patrol(_capture, away, DEFAULT_SINKS, log_path=str(log), state=s,
                  mode="away")
    assert rep3["risk"] == "danger"
    lines = log.read_text().splitlines()
    assert len(lines) == 3 * 3 + 2          # 9 条目标事件 + warn/danger 两条风险事件
    evs = [__import__("json").loads(l) for l in lines]
    danger = next(e for e in evs if "风险danger" in e["hazard"])
    assert set(danger["actions"]) >= {"screen_alert", "voice_callout", "push"}
    warn = next(e for e in evs if "风险warn" in e["hazard"])
    assert set(warn["actions"]) >= {"screen_alert", "manual_confirm"}
    # 时序：warn 事件必须早于 danger 事件（升级顺序不可颠倒）
    assert evs.index(warn) < evs.index(danger)
    assert verify_chain(log)["ok"]


# ---------- J3 灶温衰减 + unknown 不伪造 ----------

def test_j3_cooling_and_unknown_passthrough(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr("kitchen.patrol.time", clock)
    s = st.update_state(st.KitchenState(), 0.9, True, ts=T0)
    # unknown 帧（模型没给有效证据）：hot=-1，状态机沿用 0.9，不伪造安全
    fused_unknown = {"states": {}, "heard": [], "hot": 0.0, "cooking": False,
                     "confidence": "unknown"}
    from kitchen.perception import to_state_inputs
    hot, _ = to_state_inputs(fused_unknown, person_present=False)
    assert hot == -1.0
    # 40 分钟无新证据：灶温自然衰减到 < 阈值 -> safe（自愈）
    late = T0 + 60 * 40
    assert st.risk_level(s, ts=late) == "safe"
    # 但 5 分钟时仍热且人已离开 -> danger（home 模式超 grace）
    s2 = st.update_state(st.KitchenState(), 0.9, False, ts=T0)
    assert st.risk_level(s2, ts=T0 + st.PERSON_GRACE_SEC + 10) == "danger"


# ---------- J4 打断：会话进行中插入告警 ----------

def test_j4_interleave_safety_with_cooking():
    msgs = []
    sinks = {"screen_alert": msgs.append, "voice_callout": msgs.append,
             "push": msgs.append, "manual_confirm": msgs.append,
             "log_only": msgs.append}
    dish = {"name": "并发行", "mins": 8,
            "steps": ["热油", "下菜", "翻炒", "出锅"], "timers": []}
    sess = CookSession(dish, console_sinks())
    sess.start(); sess.next()
    idx_before = sess.idx
    # 并行发生：灶台 danger（如干烧）
    ev = Event(ts=T0, source="patrol", position="kitchen", scene="灶台",
               hazard="锅具干烧", confidence="高", score=0.9,
               verdict={}, evidence="fixture.jpg")
    acts = run(ev, sinks)
    assert set(acts) >= {"screen_alert", "voice_callout", "push"}
    assert any("干烧" in m for m in msgs)
    # 会话不丢步：告警不打断做菜状态机
    assert sess.idx == idx_before
    out = sess.next()
    assert "第2步" in out["voice"] and not out["done"]
    # 用户被喊话后确认「我在这里」：危险降级（人在环路闭环）
    s = st.update_state(st.KitchenState(), 0.9, False, ts=T0, mode="away")
    s = st.acknowledge(s, ts=T0)
    assert st.risk_level(s, ts=T0 + 10) == "safe"


# ---------- J5 断网恢复 ----------

def test_j5_outage_and_recovery_journey(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr("kitchen.patrol.time", clock)
    log = tmp_path / "events.jsonl"
    ok = _mk_analyze(lambda f: _stove_verdict("off"))

    def dead(f):
        raise ConnectionError("API down")

    patrol(_capture, ok, DEFAULT_SINKS, log_path=str(log))          # 轮1 正常
    rep2 = patrol(_capture, dead, DEFAULT_SINKS, log_path=str(log))  # 轮2 断网降级
    assert rep2["points"] == 3
    assert len(rep2["abnormal"]) == 3                                  # 全目标转人工
    rep3 = patrol(_capture, ok, DEFAULT_SINKS, log_path=str(log))     # 轮3 恢复
    assert rep3["abnormal"] == []                                      # 恢复正常
    lines = log.read_text().splitlines()
    assert len(lines) == 9                                             # 3 轮 × 3 目标
    assert verify_chain(log)["ok"]                                     # 降级不断链
    r2ev = __import__("json").loads(lines[3])
    assert "判定失败转人工" in r2ev["hazard"]


# ---------- J6 真模型 e2e（本地 llama.cpp 在线才跑） ----------

def test_j6_real_model_e2e(tmp_path):
    sock = socket.socket()
    sock.settimeout(2)
    if sock.connect_ex(("127.0.0.1", 8081)) != 0:
        pytest.skip("本地 llama.cpp :8081 未启动")
    from kitchen.vision import analyze_image
    img = ROOT / "tests/fixtures/ingredients3.jpg"
    v = analyze_image(str(img))
    assert isinstance(v.get("normal"), bool) or "summary" in v
    log = tmp_path / "events.dev.jsonl"
    rep = patrol(lambda t: str(img), analyze_image, DEFAULT_SINKS, log_path=str(log))
    assert rep["points"] == 3
    assert verify_chain(log)["ok"]
