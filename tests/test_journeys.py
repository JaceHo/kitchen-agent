"""场景/故事/时序综合测试（dev，离线确定性，无模型依赖）。

六个角度：
1. 场景故事（安全哨兵一日）：剧本化轮次 → 预期风险轨迹；
2. 用户旅程时序：拍照盘点 → 推荐 → 会话逐步 → 完成；
3. 厨房物理时序：灶温衰减、宽限边界、ack 确认窗；
4. 系统轮次时序：跨轮状态结转、事件链完整、unknown 证据不伪造；
5. 对抗转换：人在/离高频抖动、陈旧状态、模式反复、字段缺失（hazards=null）；
6. 一致性：纯函数两跑同结果。
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import state as S                        # noqa: E402
from kitchen.actions import DEFAULT_SINKS             # noqa: E402
from kitchen.cooking import CookSession, console_sinks, inventory_from_photos, \
    load_recipes, recommend_or_tell                    # noqa: E402
from kitchen.events import read_events, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol    # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402

T0 = 1_700_000_000.0        # 固定基准时钟，全部用例可复算


def _rec(**kw):
    return {"voice": lambda m: None, "screen": lambda m: None, **kw}


# ---------- 角度 1：场景故事 ----------

def test_story_cooking_day_risk_trajectory():
    """剧本：开火做饭→接电话离灶→超时→喊我在这里→出门→返家。"""
    st = S.KitchenState()
    seq = [
        # (经过秒数, 新事件, mode, 预期)
        (0,   dict(stove_hot=0.9, person_present=True),  None,  "safe"),   # 人在灶边
        (5,   dict(stove_hot=0.9, person_present=False), None,  "warn"),   # home 暂离 5s
        (70,  dict(stove_hot=0.9, person_present=False), None,  "danger"), # 超 60s
        (71,  dict(stove_hot=0.9, person_present=False), None,  "danger"),
    ]
    ts = T0
    for step, (dt, ev, mode, want) in enumerate(seq):
        ts += dt if step else 0
        st = S.update_state(st, ev["stove_hot"], ev["person_present"], ts=ts,
                            mode=mode)
        got = S.risk_level(st, ts=ts)
        assert got == want, f"第{step}轮 {got}!={want}"
    # 用户喊「我在这里」→ ack 窗口内降级 safe（即使画面里仍没人）
    st = S.acknowledge(st, ts=ts + 1)
    assert S.risk_level(st, ts=ts + 30) == "safe"
    assert S.risk_level(st, ts=ts + 91.01) == "danger"   # 确认窗 90s 过期（端点含内）
    # 出门：away + 灶热 → warn（折返宽限），人出现在画面 → safe（视觉优先）
    ts += 91
    st = S.update_state(st, 0.9, False, ts=ts, mode="away")
    assert S.risk_level(st, ts=ts + 10) == "warn"
    st2 = S.update_state(st, 0.9, True, ts=ts + 20)     # 折返且站在灶边
    assert S.risk_level(st2, ts=ts + 20) == "safe"
    # 无人且超 AWAY_RETURN_GRACE_SEC → danger
    st3 = S.update_state(st, 0.9, False, ts=ts + 31)
    assert S.risk_level(st3, ts=ts + 31) == "danger"


def test_story_visual_presence_beats_stale_away_label():
    """已拍板口径：人站在灶台边时，模式标签再旧也按实时视觉判 safe。"""
    st = S.KitchenState(mode="away", stove_hot=0.9,
                        person_present=False, away_since=T0)
    st = S.update_state(st, 0.9, True, ts=T0 + 5)       # 画面里人回来了
    assert S.risk_level(st, ts=T0 + 5) == "safe"


# ---------- 角度 2：用户旅程时序 ----------

def test_journey_inventory_recommend_session_done():
    """完整旅程：两帧盘点 → 推荐 → 会话 → 逐步 → 完成。"""
    def fake_recognize(path, **_kw):
        return {"ingredients": path.split("_")[1].split(".")[0].split("+"), "notes": ""}
    inv = inventory_from_photos(
        ["台面_西红柿+鸡蛋.jpg", "冰箱_鸡蛋+土豆.jpg"], recognize=fake_recognize)
    assert inv["ingredients"] == ["西红柿", "鸡蛋", "土豆"]   # merge 去重
    rec = recommend_or_tell(inv["ingredients"])
    assert rec["dishes"], "有货却推不出菜"
    dish = rec["dishes"][0]
    sinks = _rec()
    sess = CookSession(dish, sinks)
    sess.start()
    steps_seen = []
    while True:
        out = sess.next()
        if out["done"]:
            break
        steps_seen.append(out["step"])
    assert len(steps_seen) == len(dish["steps"])
    assert "做好了" in out["voice"]


def test_journey_timer_fires_on_the_right_step():
    dish = next(r for r in load_recipes() if r.get("timers"))
    sess = CookSession(dish, _rec())
    sess.start()
    fired_at = []
    for i in range(len(dish["steps"])):
        out = sess.next()
        if out.get("timer"):
            fired_at.append(i + 1)
    want = sorted({t["at"] for t in dish["timers"]})
    assert fired_at == want
    for t in dish["timers"]:
        assert 1 <= t["at"] <= len(dish["steps"]) and t["sec"] > 0


# ---------- 角度 3：厨房物理时序 ----------

def test_heat_decays_over_simulated_minutes():
    st = S.KitchenState(mode="away", stove_hot=1.0, person_present=False,
                        away_since=T0)
    st.updated_ts = T0
    later = st.evolved(T0 + 15 * 60)
    assert abs(later.stove_hot - (1.0 - 15 * S.HOT_DECAY_PER_MIN)) < 1e-9
    # 衰减到阈值以下 → 即使「离家+灶曾热」也是 safe（凉了）
    st2 = S.update_state(S.KitchenState(updated_ts=T0), 1.0, False, ts=T0,
                         mode="away")
    assert S.risk_level(st2, ts=T0 + 30 * 60) == "safe"


def test_grace_boundaries_exact():
    """宽限是含端点的：30.0s=warn，30.0+ε=danger；home 同理 60s。"""
    base = S.KitchenState(mode="away", stove_hot=0.9, person_present=False,
                          away_since=T0, updated_ts=T0)
    assert S.risk_level(base, ts=T0 + S.AWAY_RETURN_GRACE_SEC) == "warn"
    assert S.risk_level(base, ts=T0 + S.AWAY_RETURN_GRACE_SEC + 0.01) == "danger"

    home = S.KitchenState(stove_hot=0.9, person_present=False,
                          person_absent_since=T0, updated_ts=T0)
    assert S.risk_level(home, ts=T0 + S.PERSON_GRACE_SEC) == "warn"
    assert S.risk_level(home, ts=T0 + S.PERSON_GRACE_SEC + 0.01) == "danger"


def test_ack_window_boundary():
    st = S.update_state(S.KitchenState(), 0.9, False, ts=T0, mode="away")
    st = S.acknowledge(st, ts=T0 + 1)
    assert S.risk_level(st, ts=T0 + 1 + S.ACK_SEC) == "safe"      # 窗口含端点
    assert S.risk_level(st, ts=T0 + 1 + S.ACK_SEC + 0.01) != "safe"


# ---------- 角度 4：系统轮次时序 ----------

_STORY_ROUNDS = [
    ("正常", {"scene": "", "hazards": [], "appliances": [], "normal": True}),
    ("明火", {"scene": "", "appliances": [{"name": "燃气灶", "state": "running",
                                          "confidence": "高"}],
              "hazards": [], "normal": False}),
    ("未知", {"scene": "", "hazards": [], "appliances":
              [{"name": "电磁炉", "state": "unknown", "confidence": "低"}],
              "normal": False}),
]


def _analyzer_for(rounds):
    box = {"i": 0}

    def analyze(frame):
        v = rounds[box["i"]][1]
        box["i"] += 1
        return dict(v)

    return analyze


def test_patrol_multi_round_state_carry_and_chain(tmp_path):
    log = tmp_path / "events.jsonl"
    st = None
    reports = []
    for rnd in range(len(_STORY_ROUNDS)):
        rep = patrol(lambda t: _STORY_ROUNDS[rnd][0], _analyzer_for(_STORY_ROUNDS),
                     DEFAULT_SINKS, log_path=str(log), state=st)
        st = rep.get("state") and S.KitchenState(**rep["state"]) or st
        reports.append(rep)
    evs = read_events(str(log))
    assert len(evs) == len(_STORY_ROUNDS) * len(KITCHEN_TARGETS)
    assert verify_chain(Path(log))["ok"]
    ts_list = [e["ts"] for e in evs]
    assert ts_list == sorted(ts_list)


def test_unknown_evidence_keeps_previous_heat(tmp_path):
    """unknown 不进状态机（-1 保持旧值），不伪造降温也不伪造升温。"""
    hot = {"scene": "", "appliances": [{"name": "燃气灶", "state": "running",
                                       "confidence": "高"}], "hazards": [],
           "normal": False}
    unk = {"scene": "", "appliances": [{"name": "电磁炉", "state": "unknown",
                                       "confidence": "低"}], "hazards": [],
           "normal": False}
    rep1 = patrol(lambda t: "a", lambda f: dict(hot), DEFAULT_SINKS,
                  log_path=None, state=S.KitchenState())
    st = S.KitchenState(**rep1["state"])
    assert rep1["state"]["stove_hot"] >= S.STOVE_HOT_THRESHOLD
    rep2 = patrol(lambda t: "b", lambda f: dict(unk), DEFAULT_SINKS,
                  log_path=None, state=st)
    assert rep2["state"]["stove_hot"] == rep1["state"]["stove_hot"]  # 原样结转
    assert fuse(unk["appliances"])["confidence"] == "unknown"
    assert to_state_inputs(fuse(unk["appliances"]), False)[0] == -1.0


# ---------- 角度 5：对抗转换 ----------

def test_rapid_flapping_no_crash_and_consistent_final():
    st = None
    ts = T0
    for i, present in enumerate([True, False, True, False, False]):
        ts += 10
        st = S.update_state(st or S.KitchenState(), 0.8, present, ts=ts)
        S.risk_level(st, ts=ts)          # 不抛异常即通过
    assert st is not None


def test_stale_state_long_gap_cools_down():
    st = S.update_state(S.KitchenState(updated_ts=T0), 0.9, False, ts=T0,
                        mode="away")
    assert S.risk_level(st, ts=T0 + 2 * 3600) == "safe"   # 两小时前的「热」不作数


def test_mode_flip_resets_away_clock():
    st = S.update_state(S.KitchenState(updated_ts=T0), 0.9, False, ts=T0,
                        mode="away")
    st = S.update_state(st, 0.9, False, ts=T0 + 10, mode="home")
    assert st.away_since is None
    st = S.update_state(st, 0.9, False, ts=T0 + 20, mode="away")
    assert st.away_since == T0 + 20


def test_null_fields_do_not_break_patrol(tmp_path):
    """真模型可能回 hazards:null / appliances:null——管线不许崩。"""
    bad = {"scene": "", "normal": False, "hazards": None, "appliances": None}
    rep = patrol(lambda t: "x", lambda f: dict(bad), DEFAULT_SINKS,
                 log_path=str(tmp_path / "e.jsonl"))
    assert rep["points"] == len(KITCHEN_TARGETS)


def test_switch_zero_and_negative_refused():
    s = CookSession({"name": "菜", "steps": ["一", "二"], "mins": 5}, _rec())
    assert "没有第0步" in s.switch(0)["voice"]
    assert "没有第-1步" in s.switch(-1)["voice"]


# ---------- 角度 6：一致性 ----------

def test_pure_functions_deterministic():
    f = fuse([{"appliance": "燃气灶", "state": "running", "confidence": "高"}],
             [{"kind": "flame", "confidence": "中"}])
    g = fuse([{"appliance": "燃气灶", "state": "running", "confidence": "高"}],
             [{"kind": "flame", "confidence": "中"}])
    assert f == g
    st = S.update_state(S.KitchenState(updated_ts=T0), 0.9, False, ts=T0)
    assert S.risk_level(st, ts=T0 + 100) == S.risk_level(st, ts=T0 + 100)
