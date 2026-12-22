"""Dev-mode 六角度全面回归（2026-12-19）：补 S1–S6 / J1–J6 / A–F 矩阵的缺口。

G1 用例/数据真相层 · G2 用户旅程全链路 · G3 用户时序 ·
G4 系统时序（多进程并发落链）· G5 厨房时序（真实库计时流对齐）· G6 边界诚实性。
全部确定性可复算，不连模型、不依赖 :8081。
"""
import json
import multiprocessing as mp
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.cooking import (COMMON_INGREDIENTS, CookSession, coverage_stats,
                             inventory_from_photos, inventory_questions,
                             load_recipes, merge_inventory, recommend,
                             recommend_or_tell, recipe_needs)
from kitchen.events import Event, append_event, verify_chain
from kitchen.perception import fuse, to_state_inputs
from kitchen.state import KitchenState, risk_level, update_state

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


# ---------- G1 · 用例/数据真相层 ----------

def test_g1_library_is_product_truth():
    """全库 163 道：结构合法 + 官方覆盖口径达标（ratio=1.0 ≥ 0.95）。"""
    rs = load_recipes()
    assert len(rs) == 163
    for r in rs:
        assert r["name"] and recipe_needs(r) and 3 <= len(r["steps"]) <= 8
        assert r["mins"] > 0 and r.get("tags")
    s = coverage_stats(rs)
    assert s["ratio"] >= 0.95 and s["pass"] is True
    assert s["underused"] == []


def test_g1_every_common_ingredient_has_two_dishes():
    """每个常见食材 ≥2 道菜——「任意常见食材都不沉默」的数据底座。"""
    rs = load_recipes()
    pool = [x for g in COMMON_INGREDIENTS.values() for x in g]
    missing = [(item, sum(1 for r in rs if item in r["needs"]))
               for item in pool if sum(1 for r in rs if item in r["needs"]) < 2]
    assert not missing, missing


def test_g1_avoid_tags_and_collision_dedup():
    """忌口过滤生效；同一盘菜不重复占位。"""
    hot = recommend(["猪肉", "土豆", "青椒"], avoid_tags=("辣",), top_k=2)
    assert all("辣" not in d["tags"] for d in hot)
    two = recommend(["西红柿", "鸡蛋"], top_k=2)
    assert len(two) == 2 and two[0]["name"] != two[1]["name"]


def test_g1_next_batch_has_more_choices():
    """「换一批」= top_k=4：前两道之外还有第 3–4 名可换。"""
    first = recommend(["五花肉", "土豆", "青椒", "洋葱"], top_k=2)
    more = recommend(["五花肉", "土豆", "青椒", "洋葱"], top_k=4)
    assert len(more) >= len(first) >= 1
    assert [d["name"] for d in more[:len(first)]] == [d["name"] for d in first]


# ---------- G2 · 用户旅程全链路 ----------

def test_g2_cold_start_to_dinner_closing_loop():
    """第一次用：空→拍台面→补拍冰箱→口头补报→推荐→走菜→计时→收尾。"""
    out0 = recommend_or_tell([])
    assert out0["dishes"] == [] and "先拍" in out0["message"]

    def recognize(photo, **_kw):
        table = {"table.jpg": ["西红柿", "鸡蛋"], "fridge.jpg": ["豆腐"]}
        return {"ingredients": table.get(Path(photo).name, []), "notes": ""}

    inv = inventory_from_photos(["table.jpg", "fridge.jpg"], recognize=recognize,
                                api="http://unused/v1", model="m")
    assert inv["ingredients"] == ["西红柿", "鸡蛋", "豆腐"] and inv["failed"] == 0

    qs = inventory_questions(["西红柿"])
    assert qs and len(qs) <= 2
    merged = merge_inventory(inv["ingredients"], ["牛腩"])
    assert "牛腩" in merged and len(merged) == len(set(map(str.lower, merged)))

    rec = recommend_or_tell(merged)
    names = {r["name"] for r in load_recipes()}
    assert rec["dishes"] and all(d["name"] in names for d in rec["dishes"])

    dish = next(r for r in load_recipes() if r["name"] == rec["dishes"][0]["name"])
    s = CookSession(dish, SINKS)
    boot = s.start(now=1000.0)
    assert "省 15～25 元" in boot["voice"]
    seen, timers = [], []
    finished = ""
    while not s.done:
        out = s.next()
        if out["step"]:
            seen.append(out["step"])
        if out.get("timer"):
            timers.append(out["timer"]["at"])
        if out["done"]:
            finished = out["voice"]
    assert seen == dish["steps"]
    assert timers == [t["at"] for t in dish.get("timers", [])]
    assert "做好了" in finished                       # 收尾口播不丢
    assert s.status(now=1050.0)["done"] is True         # 完成后状态读数仍自洽


# ---------- G3 · 用户时序 ----------

def test_g3_interruptions_do_not_move_timer_anchor():
    """做菜途中插话（做到哪了/重复）不重置计时锚点——到点仍按真实起点响。"""
    d = {"name": "插话菜", "steps": ["一", "二"], "mins": 5,
         "timers": [{"at": 1, "sec": 10}]}
    s = CookSession(d, SINKS)
    s.start(now=1000.0)
    s.next()
    s.handle("还要多久", now=1002.0)
    s.handle("重复", now=1003.0)
    assert s.tick(now=1010.0) != []
    assert s.tick(now=1011.0) == []


def test_g3_late_next_after_timer_fired_keeps_progress():
    """计时响过之后才喊下一步：进度正常推进，已响计时不重播。"""
    d = {"name": "迟到菜", "steps": ["一", "二", "三"], "mins": 5,
         "timers": [{"at": 1, "sec": 2}]}
    s = CookSession(d, SINKS)
    s.start(now=1000.0)
    s.next()
    assert s.tick(now=1003.0) != []
    out = s.handle("下一步", now=1004.0)
    assert out["step"] == "二" and s.idx == 2
    assert s.tick(now=1005.0) == []


def test_g3_switch_to_timer_step_arms_timer_immediately():
    """跳到带计时的一步：计时随步骤挂上。"""
    d = {"name": "跳步菜", "steps": ["一", "二", "三"], "mins": 8,
         "timers": [{"at": 3, "sec": 5}]}
    s = CookSession(d, SINKS)
    s.start(now=1000.0)
    out = s.switch(3)
    assert out.get("timer", {}).get("at") == 3
    assert s.tick(now=1006.0) != []


def test_g3_finished_session_switch_revives_redo():
    """做完后：再喊「下一步」保持完成态（幂等收尾）；「换第几步」回头重做=会话复活。"""
    d = {"name": "回锅菜", "steps": ["一", "二"], "mins": 2}
    s = CookSession(d, SINKS)
    s.start(now=1000.0)
    s.next(); s.next()
    assert s.done is False
    s.next()                                          # 越过末步 → 收尾
    assert s.done is True
    out = s.handle("下一步", now=1001.0)
    assert out["done"] is True and "做好了" in out["voice"]   # 不跳步、不静默
    back = s.switch(1)                                # 回头重做第 1 步 → 复活
    assert back["done"] is False and back["step"] == "一"


# ---------- G4 · 系统时序：多进程并发落链 ----------

def _writer(args):
    path, base = args
    for i in range(25):
        append_event(path, Event(ts=base + i * 0.01, source="proc",
                                 position="kitchen", scene=f"s{i}",
                                 hazard=None, confidence="高"))
    return 0


def test_g4_multiprocess_concurrent_chain_intact(tmp_path):
    """4 进程 × 25 条并发追加：100 条全入链，SHA-256 哈希链复核通过。"""
    log = tmp_path / "concurrent.jsonl"
    base = time.time()
    with mp.Pool(4) as p:
        p.map(_writer, [(str(log), base)] * 4)
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(lines) == 100
    assert verify_chain(str(log))["ok"] is True


def test_g4_ts_monotonic_nondecreasing_in_chain(tmp_path):
    """同一写入者视角下事件 ts 非降（系统时序可读性底线）。"""
    log = tmp_path / "mono.jsonl"
    t0 = time.time()
    for i in range(5):
        append_event(log, Event(ts=t0 + i, source="patrol", position="kitchen",
                                scene="灶台", hazard="隐患%d" % i, confidence="高"))
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    ts = [e["ts"] for e in lines]
    assert ts == sorted(ts)


# ---------- G5 · 厨房时序：真实库计时流对齐 ----------

def test_g5_real_recipe_timer_flow_alignment():
    """真实菜谱中带 ≥2 计时的菜：走完会话，tick 触发集合 == 菜谱挂点集合。"""
    rs = load_recipes()
    dish = next(r for r in rs if len(r.get("timers", [])) >= 2)
    s = CookSession(dish, SINKS)
    s.start(now=1000.0)
    armed = []
    while not s.done:
        out = s.next()
        if out.get("timer"):
            armed.append(out["timer"]["at"])
            fired = s.tick(now=s._t0 + out["timer"]["sec"] + 1)
            assert any(f["at"] == out["timer"]["at"] for f in fired)
    assert armed == [t["at"] for t in dish["timers"]]
    assert s.tick(now=s._t0 + 10 ** 6) == []


def test_g5_data_audit_all_timer_hooks_in_range():
    """硬闸：所有 timers.at ∈ [1, len(steps)] 且 sec>0（真实库 163 道）。"""
    bad = [(r["name"], t) for r in load_recipes() for t in r.get("timers", [])
           if not (1 <= t.get("at", 0) <= len(r["steps"])) or t.get("sec", 0) <= 0]
    assert not bad, bad


# ---------- G6 · 边界诚实性 ----------

def test_g6_no_evidence_keeps_old_heat():
    """画面 unknown + 静音：送状态机 -1（保持旧热度），绝不伪造 0=假 safe。"""
    f = fuse([], [])
    hot, _present = to_state_inputs(f, person_present=False)
    assert hot == -1
    st = KitchenState(stove_hot=0.9, updated_ts=1000.0)
    new = update_state(st, hot, False, ts=1000.0)     # 同刻 → 无衰减，-1 不得改写旧值
    assert new.stove_hot == 0.9
    low = update_state(new, 0.2, False, ts=1000.0)    # 弱证据不得盖过热历史
    assert low.stove_hot == 0.9
    assert risk_level(low, ts=1000.0) != "safe"       # 旧热度仍在，不伪造安全


def test_g6_extreme_constraint_never_invents_dishes():
    """只剩罕见食材：推不出就明说缺什么，推荐集合永远 ⊆ 本地库（不编新菜）。"""
    out = recommend_or_tell(["只在库外说的怪食材"])
    assert out["dishes"] == []
    names = {r["name"] for r in load_recipes()}
    for avail in (["西红柿"], ["土豆", "海底捞底料"], ["鸡蛋", "芒果"]):
        got = recommend(avail, top_k=4)
        assert all(d["name"] in names for d in got)


def test_g6_snapshot_restore_honest_state():
    """续做快照：idx/done 如实恢复；已完成的会话恢复后仍是完成态。"""
    dishes = load_recipes()
    d = next(x for x in dishes if len(x["steps"]) >= 4)
    s = CookSession(d, SINKS)
    s.start(now=1000.0)
    s.next(); s.next()
    snap = s.to_dict()
    assert snap["idx"] == 2
    s2 = CookSession.restore(snap, dishes, SINKS)
    assert s2.idx == 2 and s2.done is False
    assert s2.next()["step"] == d["steps"][2]
    assert s2.next()["step"] == d["steps"][3]
    while not s2.done:
        s2.next()
    s3 = CookSession.restore(s2.to_dict(), dishes, SINKS)
    assert s3.done is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
