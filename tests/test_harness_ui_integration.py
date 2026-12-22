#!/usr/bin/env python3
"""UI 主循环 × Harness / 经验记忆 / 按需视觉验证（dev mode，确定性 fake maix）。"""
from __future__ import annotations

import json
import queue
import time
from pathlib import Path

import pytest

from test_board_ui import _make_ui
from kitchen import audit_log, board_ui, diet_memory, experience_memory
from kitchen.state import KitchenState


def _events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _wait_for(pred, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def _press(rect):
    x, y = rect[0] + 2, rect[1] + 2
    return [(x, y, True), (x, y, False)]


def test_harness_ready_and_experience_memory_voice_lifecycle(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    q = queue.Queue()
    q.put("记一下这顿 西红柿炒鸡蛋")
    q.put("我的饮食习惯")
    q.put("清空经验记录")
    spoken = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q,
        need_exit=lambda: q.empty() and len(spoken) >= 3,
    )
    assert _wait_for(lambda: any("已清空饮食经验摘要" in s for s in spoken)), spoken
    ev = _events(tmp_path)
    ready = [e for e in ev if e["event"] == "harness_ready"]
    assert any(
        set(["start_cook", "cook_next", "log_meal", "gap_recommend",
             "acknowledge_alert"]) <= set(e.get("actions") or [])
        and set(["start_cook", "cook_next", "log_meal", "gap_recommend",
                 "acknowledge_alert"]) == set(e.get("public_actions") or [])
        and isinstance(e.get("available_actions"), list)
        for e in ready)
    assert any(e["event"] == "experience_loaded" for e in ev)
    assert any(e["event"] == "diet_logged" for e in ev)
    assert any(e["event"] == "experience_query" for e in ev)
    assert any(e["event"] == "experience_cleared" for e in ev)
    # 真实 UI 主循环里 harness_cycle 也带按页面裁剪的动作视图
    cycles = [e for e in ev if e["event"] == "harness_cycle"]
    assert cycles and all("available_actions" in e for e in cycles)
    assert any(set(e.get("action_views") or {}) == {"patrol", "recipe", "audit"}
               for e in cycles if e.get("kind") == "diet_changed")
    # 经验查询回复里包含 Action Memory 聚合（常用份数），但不含原始语音原文
    exp_reply = [s for s in spoken if "最常做" in s and "西红柿炒鸡蛋" in s]
    assert exp_reply, spoken
    assert any("常用2人份" in s for s in exp_reply), exp_reply
    assert all("记一下这顿 西红柿炒鸡蛋" not in s for s in exp_reply)
    # 清空经验摘要后：经验文件/摘要为空，饮食记录仍在且链可复核
    exp = experience_memory.ExperienceMemory(
        tmp_path / experience_memory.DEFAULT_LOG_NAME,
        diet_path=tmp_path / diet_memory.DEFAULT_LOG_NAME)
    assert exp.latest() is None
    dm = diet_memory.DietMemory(tmp_path / diet_memory.DEFAULT_LOG_NAME)
    assert len(dm.entries()) == 1 and dm.verify()["ok"] is True
    assert ui.experience_summary is None
    # 审计：经验清空只写 diet 审计，不动饮食日志；审计链可复核
    a_entries = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert any(e["kind"] == "diet" and e["action"] == "experience_clear"
               for e in a_entries)
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


def test_visual_step_verify_fires_on_step_changes_and_done_not_every_tick(tmp_path):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"jpeg")
    ui.page = "recipe"
    live = tmp_path / "live.jpg"
    dishes = [{"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
               "steps": ["西红柿切块", "炒鸡蛋"], "missing": []}]
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=str(live))
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    clicks = 3  # start -> step1, next -> step2, next -> done
    ui._touch.events = sum((_press(ui.button_rects()["recipe_step"])
                            for _ in range(clicks)), [])
    calls = []

    def fake_step(path, payload):
        calls.append((path, dict(payload)))
        return {"matches": "yes", "confidence": "高",
                "observation": f"看到第{payload.get('step_idx')}步"}

    def fake_risk(path, payload):
        raise AssertionError("步骤流程不应调用风险复核")

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        live_interval=0.0,
        visual_verify_fn=fake_step, visual_risk_verify_fn=fake_risk,
        visual_verify_async=False, step_verify_min_interval=0.0,
        need_exit=lambda: len(ui._touch.events) == 0,
    )
    assert ui.cook is not None and ui.cook.done is True
    assert len(calls) == 3, calls
    assert [c[1]["trigger"] for c in calls] == ["step_change", "step_change",
                                                 "user_done"]
    ev = _events(tmp_path)
    vv = [e for e in ev if e["event"] == "visual_verify"]
    assert len(vv) == 3 and all(e["status"] == "checked" for e in vv)
    assert all(e["matches"] == "yes" for e in vv)
    # 每轮主循环不重复跑模型：只随 3 次状态变化触发
    assert len(calls) == 3
    a_entries = audit_log.read_audit(tmp_path / "audit.jsonl")
    verifies = [e for e in a_entries if e["kind"] == "cook" and e["action"] == "verify"]
    assert len(verifies) == 3
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


def test_visual_step_verify_skips_honestly_without_frame(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    dishes = [{"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
               "steps": ["西红柿切块", "炒鸡蛋"], "missing": []}]
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=None)
    ui.set_live_frame(None)
    ui.frame_path = None
    ui.recipe_frame = None
    ui.render()
    ui._touch.events = _press(ui.button_rects()["recipe_step"])
    calls = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        visual_verify_fn=lambda path, payload: calls.append((path, payload)),
        visual_verify_async=False, step_verify_min_interval=0.0,
        need_exit=lambda: len(ui._touch.events) == 0,
    )
    assert calls == []
    ev = _events(tmp_path)
    assert not any(e["event"] == "visual_verify" for e in ev)
    assert any(e["event"] == "harness_cycle"
               and e.get("kind") == "step_change" for e in ev)


def test_visual_risk_verify_fires_on_risk_change(tmp_path):
    ui, _ = _make_ui(tmp_path)
    stove_frame = tmp_path / "stove.jpg"
    person_frame = tmp_path / "person.jpg"
    stove_frame.write_bytes(b"jpeg")
    person_frame.write_bytes(b"jpeg")
    calls = {"stove": 0, "risk": 0}

    def capture(target):
        return str(stove_frame if target.get("id") == "stove" else person_frame)

    def analyze(path):
        if "person" in str(path):
            return {"scene": "厨房", "normal": True,
                    "person_present": calls["stove"] == 0,
                    "hazards": [], "summary": "ok", "confidence": "高"}
        calls["stove"] += 1
        if calls["stove"] == 1:
            return {"scene": "灶台", "normal": True, "hazards": [],
                    "appliances": [], "summary": "灶台正常", "confidence": "高"}
        return {"scene": "灶台", "normal": False,
                "hazards": [{"item": "明火无人", "confidence": "高", "score": 0.9}],
                "appliances": [{"name": "燃气灶", "state": "running",
                                "evidence": "蓝色火焰", "confidence": "高"}],
                "summary": "灶台明火无人", "confidence": "高"}

    def fake_risk(path, payload):
        calls["risk"] += 1
        return {"risk": "warn", "confidence": "高",
                "evidence": "画面有明火", "summary": "复核到风险"}

    board_ui.run_ui_loop(
        ui, capture, analyze,
        targets=[{"id": "stove", "label": "灶台"},
                 {"id": "person", "label": "人在场"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"),
        mode="home", interval=0, rounds=3,
        sinks={"log_only": lambda m: None},
        visual_risk_verify_fn=fake_risk,
        visual_verify_async=False, step_verify_min_interval=0.0,
    )
    assert calls["stove"] == 3
    # 只有风险状态改变那一次触发复核，不是每轮巡检都跑
    assert calls["risk"] == 1, calls
    ev = _events(tmp_path)
    risk_v = [e for e in ev if e["event"] == "visual_verify"
              and e.get("reason") == "risk_change"]
    assert len(risk_v) == 1 and risk_v[0]["status"] == "checked"
    a_entries = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert any(e["kind"] == "patrol" and e["action"] == "verify" for e in a_entries)
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


def test_visual_step_verify_default_async_does_not_block_ui_and_drains_result(tmp_path):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"jpeg")
    ui.page = "recipe"
    dishes = [{"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
               "steps": ["西红柿切块", "炒鸡蛋"], "missing": []}]
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=str(frame))
    ui.set_live_frame(str(frame), now=1.0)
    ui.render()
    ui._touch.events = _press(ui.button_rects()["recipe_step"])
    started = {"flag": False}
    calls = []
    live_hits = {"n": 0}

    def fake_step(path, payload):
        started["flag"] = True
        time.sleep(0.25)
        calls.append(dict(payload))
        return {"matches": "yes", "confidence": "高", "observation": "ok"}

    def live():
        if started["flag"]:
            live_hits["n"] += 1
        return None

    t0 = time.time()
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        live_interval=0.01, live_frame_fn=live,
        visual_verify_fn=fake_step,
        visual_verify_async=True, step_verify_min_interval=0.0,
        need_exit=lambda: (len(ui._touch.events) == 0
                           and any(e["event"] == "visual_verify"
                                   for e in _events(tmp_path)))
        or time.time() - t0 > 4.0,
    )
    assert len(calls) == 1, calls
    assert live_hits["n"] >= 1, "后台 VLM 验证期间主循环应继续刷新预览/处理触摸"
    ev = _events(tmp_path)
    assert any(e["event"] == "visual_verify" and e["status"] == "checked"
               for e in ev)
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


def test_patrol_page_experience_phrase_not_swallowed_by_recipe_mode(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"
    q = queue.Queue()
    q.put("常吃什么")
    spoken = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q,
        need_exit=lambda: q.empty() and len(spoken) >= 1,
    )
    assert ui.page == "patrol", "经验查询不应被宽菜谱意图切页吞掉"
    ev = _events(tmp_path)
    assert any(e["event"] == "experience_query" for e in ev)
    assert any("还没有" in s or "最常做" in s for s in spoken), spoken
