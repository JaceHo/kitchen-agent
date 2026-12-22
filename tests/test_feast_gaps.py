#!/usr/bin/env python3
"""第十五轮·厨房总时序与边界 L1–L6（2026-12-20）：dev mode，全确定性、不连模型。

L1 厨房时序「只有声音没有画面」：音频旁证不能把上一轮确认的灶热清零（假 safe）
L2 用户故事「晨报与当前态打架」：warn/unknown 时语音不能报「一切正常」
L3 场景「一桌两锅同时响」：计时播报带菜名；有 say 用 say；末步不催下一步
L4 用户旅程「回头重做带计时的步」：重挂锚点、重新计满、到点要再响
L5 用户使用 case「今晚吃什么/拍照盘点」脏入口：忌口别名、top_k=0、脏识别器、per_q=0
L6 系统时序「分析层缓存复用同一 verdict」：patrol 不得原地改写共享对象/非 dict 兜底
"""
import copy
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.briefing import render_briefing  # noqa: E402
from kitchen.cooking import (CookSession, inventory_from_photos,  # noqa: E402
                             inventory_questions, load_recipes, recommend)
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


def _recipe(name: str) -> dict:
    for r in load_recipes():
        if r.get("name") == name:
            return r
    raise KeyError(name)


def _dish(name: str, steps: list[str], timers: list[dict] | None = None) -> dict:
    return {"name": name, "steps": steps, "timers": timers or [], "mins": 10}


def _sinks(voices: list[str]) -> dict:
    return {"voice": voices.append, "screen": lambda m: None}


# ---------- L1 只有声音没有画面：音频旁证不得清零灶热 ----------

def test_l1_audio_only_keeps_previous_hot_not_zero():
    fused = fuse([], [{"kind": "sizzle", "confidence": "高"}])
    assert fused["states"] == {} and fused["heard"]
    hot, present = to_state_inputs(fused, person_present=False)
    assert hot == -1.0, "纯音频旁证必须返回 -1（无有效视觉证据），不能返回 0.0 假 safe"
    assert present is False
    # 完全没证据同样 unknown
    assert to_state_inputs(fuse([], []), False)[0] == -1.0


def test_l1_visual_evidence_still_decides_hot_and_off():
    # 视觉明确 off：允许清零
    off = fuse([{"appliance": "燃气灶", "state": "off", "confidence": "高"}], [])
    assert to_state_inputs(off, True) == (0.0, True)
    # 视觉 running（真实 parse_verdict 用 name 键）+ 音频：正常给热度
    run = fuse([{"name": "燃气灶", "state": "running", "confidence": "高"}],
               [{"kind": "sizzle", "confidence": "中"}])
    hot, present = to_state_inputs(run, False)
    assert hot >= 0.7 and present is False


def test_l1_patrol_audio_only_does_not_reset_state_hot():
    now = time.time()
    st = KitchenState(stove_hot=0.8, person_present=False,
                      person_absent_since=now - 1, updated_ts=now,
                      last_risk="danger", mode="home")

    def cap(t):
        return t["id"]

    def ana(frame):
        if frame == "stove":
            return {"scene": "灶台", "hazards": [], "normal": True,
                    "appliances": []}              # 画面没给器具判定
        if frame == "person":
            return {"scene": "人", "hazards": [], "normal": True,
                    "person_present": False}
        return {"scene": "水槽", "hazards": [], "normal": True}

    rep = patrol(cap, ana, SINKS, state=st, mode="home",
                 audio_events=[{"kind": "sizzle", "confidence": "高"}])
    assert rep["state"]["stove_hot"] >= 0.7, rep["state"]   # 旧热度保持，不被清零
    assert rep["risk"] in ("warn", "danger"), rep["risk"]


# ---------- L2 晨报与当前态打架：warn/unknown 不能说「一切正常」 ----------

def test_l2_warn_never_says_all_normal():
    v0, s0 = render_briefing({"total": 3, "high": 0, "top_hazards": []},
                             risk="warn")
    assert "一切正常" not in v0, v0
    assert "预警" in v0 and "状态：warn" in s0
    v1, _ = render_briefing({"total": 3, "high": 1,
                             "top_hazards": ["灶台干烧"]}, risk="warn")
    assert "一切正常" not in v1 and "灶台干烧" in v1 and "预警" in v1


def test_l2_unknown_is_honest_not_reassuring():
    v0, s0 = render_briefing({"total": 2, "high": 0, "top_hazards": []},
                             risk="unknown")
    assert "一切正常" not in v0 and "未知" in v0
    assert "状态：unknown" in s0
    v1, _ = render_briefing({"total": 2, "high": 1,
                             "top_hazards": ["水槽积水"]}, risk="unknown")
    assert "一切正常" not in v1 and "水槽积水" in v1


def test_l2_safe_and_danger_still_intact():
    v, s = render_briefing({"total": 2, "high": 0, "top_hazards": []},
                           risk="safe")
    assert "一切正常" in v and "状态：safe" in s
    vd, sd = render_briefing({"total": 0, "high": 0, "top_hazards": []},
                             risk="danger")
    assert "异常" in vd and "状态：danger" in sd


# ---------- L3 一桌两锅同时响：菜名 / say / 末步 ----------

def test_l3_timer_announcement_names_dish_and_uses_say():
    voices: list[str] = []
    s = CookSession(_recipe("西红柿炒鸡蛋"), _sinks(voices))
    s.start(now=100.0)
    s.next(now=100.0)                    # 第1步
    s.next(now=100.0)                    # 第2步，timer at=2 sec=60 say=鸡蛋该盛出来了
    assert s.tick(now=159.0) == []       # 未到点
    fired = s.tick(now=160.0)
    assert len(fired) == 1
    msg = fired[0]["voice"]
    assert "「西红柿炒鸡蛋」" in msg and "计时到了" in msg
    assert "鸡蛋该盛出来了" in msg
    assert "1分钟" in msg
    assert s.tick(now=200.0) == []       # 幂等不重复


def test_l3_last_step_no_say_does_not_urge_next_step():
    voices: list[str] = []
    rec = _dish("凉拌苦菊", ["洗苦菊", "调汁", "拌匀"], [{"at": 3, "sec": 60}])
    s = CookSession(rec, _sinks(voices))  # 3 步，最后一步 timer 60s 无 say
    s.start(now=0.0)
    for _ in range(3):
        s.next(now=0.0)
    fired = s.tick(now=60.0)
    assert len(fired) == 1
    msg = fired[0]["voice"]
    assert "「凉拌苦菊」" in msg
    assert "检查火候，准备出锅" in msg
    assert "该进行下一步了" not in msg    # 已到末步不能催下一步


def test_l3_mid_step_no_say_still_guides_next_step():
    voices: list[str] = []
    dish = _dish("回锅测试", ["下锅", "装盘"], [{"at": 1, "sec": 10}])
    s = CookSession(dish, _sinks(voices))
    s.start(now=0.0)
    s.next(now=0.0)                      # 第1步（非末步）带计时
    fired = s.tick(now=10.0)
    assert len(fired) == 1
    msg = fired[0]["voice"]
    assert "「回锅测试」" in msg and "该进行下一步了" in msg


def test_l3_two_dishes_firing_together_are_distinguishable():
    va: list[str] = []
    vb: list[str] = []
    sa = CookSession(_recipe("西红柿炒鸡蛋"), _sinks(va))
    sa.start(now=0.0)
    sa.next(now=0.0)
    sa.next(now=0.0)
    sb = CookSession(_recipe("可乐鸡翅"), _sinks(vb))   # timer at=4 sec=900 say=该收汁了
    sb.start(now=0.0)
    for _ in range(4):
        sb.next(now=0.0)
    fa = sa.tick(now=60.0)
    fb = sb.tick(now=900.0)
    assert len(fa) == 1 and len(fb) == 1
    assert "「西红柿炒鸡蛋」" in fa[0]["voice"] and "「可乐鸡翅」" in fb[0]["voice"]
    assert fa[0]["voice"] != fb[0]["voice"]
    assert "鸡蛋该盛出来了" in fa[0]["voice"]
    assert "该收汁了" in fb[0]["voice"]


# ---------- L4 回头重做带计时的步：重挂锚点、重新计满、再响 ----------

def test_l4_switch_back_rearms_timer_from_now():
    voices: list[str] = []
    dish = _dish("回锅测试", ["热锅", "焖煮", "装盘"],
                 [{"at": 2, "sec": 5}])
    s = CookSession(dish, _sinks(voices))
    s.start(now=1000.0)
    s.next(now=1000.0)
    r = s.next(now=1000.0)
    assert "计时5秒" in r["voice"]
    assert s.tick(now=1004.0) == []
    assert len(s.tick(1005.0)) == 1      # 第一次到点响
    assert s.tick(now=1006.0) == []      # 已响不重复
    # 用户发现焖煮过头/没熟，喊「换到第2步」重做
    rs = s.switch(2, now=2000.0)
    assert "计时5秒" in rs["voice"]       # 口播再次承诺计时
    st = s.status(now=2004.0)
    assert "已过点" not in st["voice"]
    assert s.tick(now=2004.0) == [], "重做必须从重做时刻重新计满 5 秒"
    again = s.tick(now=2005.0)
    assert len(again) == 1 and "第2步的计时到了" in again[0]["voice"]
    assert s.tick(now=2006.0) == []
    # 再次 start 重做整道菜：挂锚偏移也清零，从新起点计满
    s.start(now=3000.0)
    s.next(now=3000.0)
    s.next(now=3000.0)
    assert s.tick(now=3004.0) == []
    assert len(s.tick(now=3005.0)) == 1


def test_l4_handle_switch_command_rearms_after_fired():
    voices: list[str] = []
    dish = _dish("回锅测试", ["热锅", "焖煮", "装盘"],
                 [{"at": 2, "sec": 5}])
    s = CookSession(dish, _sinks(voices))
    s.handle("开始", now=100.0)          # 第1步
    s.handle("下一步", now=102.0)        # 第2步（避开 1.2s 防抖），锚点 102，到点 107
    assert len(s.tick(now=107.0)) == 1
    assert s.tick(now=107.0) == []
    r = s.handle("换到第2步", now=200.0)  # 回头重做，锚点 200，到点 205
    assert "计时5秒" in r["voice"]
    assert s.tick(now=204.0) == []
    again = s.tick(now=205.0)
    assert len(again) == 1 and "第2步的计时到了" in again[0]["voice"]
    assert len(again[0]["voice"]) > 0 and "回锅测试" in again[0]["voice"]


# ---------- L5 今晚吃什么 / 拍照盘点：脏入口边界 ----------

def test_l5_avoid_tags_accepts_alias():
    hits = recommend(["西红柿", "鸡蛋"], avoid_tags=("家常菜",))
    assert hits, "别名过滤不该把候选全误杀"
    assert all("家常" not in h["tags"] for h in hits), hits
    canon = recommend(["西红柿", "鸡蛋"], avoid_tags=("家常",))
    assert [h["name"] for h in hits] == [h["name"] for h in canon]


def test_l5_recommend_top_k_dirty_values():
    assert recommend(["西红柿", "鸡蛋"], top_k=0) == []
    assert recommend(["西红柿", "鸡蛋"], top_k=-3) == []
    assert recommend(["西红柿", "鸡蛋"], top_k="0") == []
    assert len(recommend(["西红柿", "鸡蛋"], top_k="bad")) >= 1
    assert len(recommend(["西红柿", "鸡蛋"], top_k=None)) >= 1


def test_l5_inventory_from_photos_dirty_recognizer():
    def rec_str(p, **k):
        return {"ingredients": "西红柿"}

    inv = inventory_from_photos(["a.jpg"], recognize=rec_str)
    assert inv["ingredients"] == ["西红柿"], inv      # 不逐字拆成 西/红/柿
    assert inv["failed"] == 0

    def rec_none(p, **k):
        return {"ingredients": None}

    inv2 = inventory_from_photos(["b.jpg"], recognize=rec_none)
    assert inv2["ingredients"] == []

    def rec_dirty(p, **k):
        return {"ingredients": [None, {"x": 1}, " ", "鸡蛋", "西红柿", True]}

    inv3 = inventory_from_photos(["c.jpg"], recognize=rec_dirty)
    assert inv3["ingredients"] == ["鸡蛋", "西红柿"], inv3

    def rec_non_dict(p, **k):
        return ["西红柿"]

    inv4 = inventory_from_photos(["d.jpg"], recognize=rec_non_dict)
    # 非 dict 是识别器形状失败（等价于解析失败），必须计入 failed 账（第七轮口径）
    assert inv4["ingredients"] == [] and inv4["failed"] == 1


def test_l5_inventory_questions_dirty_params():
    qs = inventory_questions([], per_q=0)             # 旧实现 range step=0 抛 ValueError
    assert qs and all(q.strip() for q in qs)
    assert inventory_questions(None, max_q=0, per_q=2) == []
    qs_fallback = inventory_questions([None, "西红柿", " "], max_q=1, per_q="x")
    assert len(qs_fallback) == 1
    assert "None" not in qs_fallback[0]
    assert "西红柿" not in qs_fallback[0]             # 已见不重复问
    assert inventory_questions([], max_q=-1)          # 负数兜底为默认，不崩


# ---------- L6 共享 verdict 缓存对象：patrol 不得原地改写 ----------

def test_l6_patrol_does_not_mutate_shared_verdict_object():
    shared = {"scene": "厨房", "hazards": [
        {"item": "油锅冒烟", "confidence": "中", "score": 0.6}],
        "normal": False, "summary": "测试"}
    snap = copy.deepcopy(shared)

    def cap(t):
        return t["id"]

    def ana(frame):
        return shared                 # 分析层缓存：同帧复用同一个 dict

    rep = patrol(cap, ana, SINKS, targets=KITCHEN_TARGETS)
    assert shared == snap, "patrol 不得把 target_label/target_id/position 写回共享对象"
    detail = rep["detail"]
    assert len(detail) == 3
    assert [v["target_id"] for v in detail] == ["stove", "sink", "person"]
    assert [v["target_label"] for v in detail] == ["灶台", "水槽", "人在场"]
    assert len({id(v) for v in detail}) == 3, "每个目标必须是独立副本"
    assert all(v["scene"] == "厨房" and v["hazards"][0]["item"] == "油锅冒烟"
               for v in detail)
    assert rep["abnormal"] == ["灶台", "水槽", "人在场"]


def test_l6_shared_cache_with_state_machine_finds_right_targets():
    now = time.time()
    st = KitchenState(stove_hot=0.0, person_present=False,
                      person_absent_since=now - 1, updated_ts=now, mode="home")
    shared = {"scene": "灶台", "hazards": [], "normal": True,
              "appliances": [{"appliance": "燃气灶", "state": "running",
                              "confidence": "高"}],
              "person_present": False}
    snap = copy.deepcopy(shared)
    rep = patrol(lambda t: t["id"], lambda f: shared, SINKS,
                 state=st, mode="home")
    assert shared == snap
    assert [v["target_id"] for v in rep["detail"]] == ["stove", "sink", "person"]
    assert rep["state"]["stove_hot"] >= 0.8          # 共享对象仍被正确当灶台判定用
    assert rep["risk"] != "safe"


def test_l6_patrol_non_dict_verdict_degrades_not_crashes():
    for bad in (None, ["噪音"], "字符串"):
        rep = patrol(lambda t: t["id"], lambda f, b=bad: b, SINKS,
                     targets=KITCHEN_TARGETS)
        assert rep["points"] == 3 and len(rep["detail"]) == 3
        assert rep["abnormal"] == ["灶台", "水槽", "人在场"]
        assert all("判定失败" in v["summary"] for v in rep["detail"])
        assert [v["target_id"] for v in rep["detail"]] == ["stove", "sink", "person"]