"""第八轮·告警与边界矩阵（2026-12-18）：W1-W6，dev mode。

W1 告警边缘触发：持续 danger 不轰炸；warn→danger→safe→danger 各响一次
W2 简报边界：空日志 / risk=unknown 渲染不崩、有话术
W3 预筛协议：首帧必析、微变跳过、剧变必析、阈值边界、降本读数
W4 双会话独立：两个 CookSession 交错指令互不串扰（防抖窗实例级）
W5 home 离场计时：人回画面清零、再离场重计（对称 away 的 X2）
W6 profile×端点矩阵：dev 兜底 / qa+prod 拒绝冒充（子进程）
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.prefilter import call_budget, should_analyze  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


def _analyze(person_normal):
    def _a(frame):
        return {"scene": "kitchen", "hazards": [], "normal": person_normal,
                "appliances": [{"name": "燃气灶", "state": "running",
                                "confidence": "高", "evidence": "probe"}]}
    return _a


# ---------- W1 告警边缘触发 ----------

def test_w1_persistent_danger_does_not_flood(tmp_path):
    log = tmp_path / "flood.jsonl"
    state = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                         person_absent_since=time.time() - 120,
                         updated_ts=time.time())
    risks = []
    for _ in range(3):                          # 连续三轮 danger
        r = patrol(lambda t: "f.jpg", _analyze(False), {},
                   log_path=str(log), state=state)
        risks.append(r["risk"])
        state = r["next_state"]
    assert risks == ["danger"] * 3
    lines = [__import__("json").loads(l) for l in log.read_text().splitlines()]
    danger_alarms = [e for e in lines if e["verdict"].get("risk") == "danger"]
    assert len(danger_alarms) == 1, f"同级别重复告警 {len(danger_alarms)} 条"


def test_w1_escalation_and_recovery_each_fire_once(tmp_path):
    log = tmp_path / "edge.jsonl"
    targets = [KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]]

    def run_round(present, absent_secs, st):
        s2 = KitchenState(mode="home", stove_hot=0.9, person_present=present,
                          person_absent_since=(time.time() - absent_secs
                                               if not present else None),
                          updated_ts=time.time(),
                          last_risk=getattr(st, "last_risk", "safe"))
        return patrol(lambda t: "f.jpg", _analyze(present), {},
                      log_path=str(log), state=s2, targets=targets)

    r1 = run_round(False, 10, KitchenState())      # warn（宽限内）
    r2 = run_round(False, 120, r1["next_state"])   # 升级 danger
    r3 = run_round(True, 0, r2["next_state"])      # 恢复 safe
    r4 = run_round(False, 120, r3["next_state"])   # 再次 danger
    assert [r1["risk"], r2["risk"], r3["risk"], r4["risk"]] == \
        ["warn", "danger", "safe", "danger"]
    lines = [__import__("json").loads(l) for l in log.read_text().splitlines()]
    prefixes = [e["hazard"].split("：")[0] for e in lines if "风险" in e["hazard"]]
    assert prefixes == ["风险warn", "风险danger", "风险解除（原danger）",
                        "风险danger"], prefixes   # 每级跃迁只一条


# ---------- W2 简报边界 ----------

def test_w2_empty_log_speaks_and_nonempty_marks_unknown(tmp_path):
    empty = daily_summary("/nonexistent/log.jsonl")
    voice, screen = render_briefing(empty, risk="unknown")
    assert "无记录" in screen or "没有" in voice          # 空日有话术，不沉默
    from kitchen.events import Event, append_event
    log = tmp_path / "d.jsonl"
    append_event(log, Event(ts=time.time(), source="patrol", position="k",
                           scene="s", hazard="探针", confidence="低"))
    _, screen2 = render_briefing(daily_summary(str(log)), risk="unknown")
    assert "unknown" in screen2                             # 有记录时如实标注未知级


# ---------- W3 预筛协议 ----------

def test_w3_prefilter_protocol():
    assert should_analyze(None, 0.5) is True              # 首帧必析
    assert should_analyze(0.5, 0.52) is False             # 微变跳过
    assert should_analyze(0.5, 0.75) is True              # 剧变必析
    assert should_analyze(0.5, 0.5 + 0.08) is False       # 恰在阈值内（<=）
    assert should_analyze(0.5, 0.5 + 0.080001) is True    # 刚过阈值
    b = call_budget(total_frames=100, analyzed=25)
    assert b["skipped"] == 75 and b["save_pct"] == 75.0
    assert call_budget(0, 0)["save_pct"] == 0.0           # 除零兜底


# ---------- W4 双会话独立 ----------

def test_w4_two_sessions_do_not_cross_talk():
    d1 = {"name": "菜A", "steps": ["a1", "a2", "a3"], "mins": 3}
    d2 = {"name": "菜B", "steps": ["b1", "b2"], "mins": 2}
    s1, s2 = CookSession(d1, {}), CookSession(d2, {})
    s1.start(now=1000.0)
    s2.start(now=1000.0)
    a = s1.handle("下一步", now=1000.0)
    b = s2.handle("下一步", now=1000.5)
    c = s1.handle("下一步", now=1000.9)                     # s1 防抖窗内重复
    assert "a1" in a["voice"] and "b1" in b["voice"]
    assert c.get("deduped") and s1.idx == 1 and s2.idx == 1


# ---------- W5 home 离场计时重置 ----------

def test_w5_home_absence_timer_restarts_on_return():
    from kitchen.state import PERSON_GRACE_SEC, update_state
    t0 = 1000.0
    st = KitchenState(mode="home", stove_hot=0.9, person_present=True,
                      updated_ts=t0)
    away1 = update_state(st, 0.9, False, ts=t0 + 10)      # 离家
    back = update_state(away1, 0.9, True, ts=t0 + 30)      # 回来
    assert back.person_absent_since is None                # 旧计时作废
    away2 = update_state(back, 0.9, False, ts=t0 + 40)     # 又走
    assert away2.person_absent_since == t0 + 40            # 重新起算
    from kitchen.state import risk_level
    assert risk_level(away2, ts=t0 + 40 + PERSON_GRACE_SEC + 1) == "danger"


# ---------- W6 profile × 端点矩阵 ----------

@pytest.mark.parametrize("env,inject,expect_refuse", [
    ("dev", None, False),
    ("qa", "", True),
    ("qa", "http://map.internal/v1", False),
    ("prod", "", True),
])
def test_w6_endpoint_matrix(env, inject, expect_refuse):
    code = ("import sys; sys.path.insert(0, '.');"
            "from kitchen import settings;"
            "print('EP', settings.model_endpoint('http://127.0.0.1:8081/v1'))")
    e = dict(os.environ, KITCHEN_ENV=env)
    if inject is not None:
        e["MAP_API_BASE"] = inject
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=e,
                       capture_output=True, text=True)
    out = r.stdout + r.stderr
    if expect_refuse:
        assert r.returncode != 0 and "拒绝用 dev 端点冒充" in out
    else:
        assert r.returncode == 0
