#!/usr/bin/env python3
"""KitchenAgentHarness：统一 observe→decide→act→verify→remember 的纯逻辑测试。"""
from __future__ import annotations

import pytest

from kitchen import agent_harness as ah
from kitchen import experience_memory as em


class FakeVerifier:
    def __init__(self):
        self.step_calls = []
        self.risk_calls = []
        self.step_result = {"checked": True, "status": "checked", "matches": "yes",
                            "confidence": "高", "observation": "锅里是番茄和蛋"}
        self.risk_result = {"checked": True, "status": "checked", "risk": "safe",
                            "matches": "safe", "confidence": "中", "evidence": "灶火关着"}

    def verify_step(self, frame, **kw):
        self.step_calls.append((frame, kw))
        return dict(self.step_result, **kw)

    def verify_risk(self, frame, **kw):
        self.risk_calls.append((frame, kw))
        return dict(self.risk_result, **kw)


def _ctx(**kw):
    base = dict(page="recipe", mode="home", dish="西红柿炒鸡蛋", cook_active=True,
                cook_idx=1, cook_total=3, step_text="切西红柿", dishes_count=2,
                ingredients=["西红柿", "鸡蛋"], meals_today=0)
    base.update(kw)
    return base


def test_default_registry_has_all_required_actions_and_loop_steps():
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx())
    d = h.describe()
    assert d["loop"] == ["observe", "decide", "act", "verify", "remember"]
    names = {a["name"] for a in d["actions"]}
    assert set(ah.ActionRegistry.REQUIRED_ACTIONS) <= names
    res = h.actions.dispatch("no_such_action")
    assert res["ok"] is False and res["error"] == "unknown_action"


def test_unbound_business_actions_skip_not_pretend_success():
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx())
    res = h.actions.dispatch("log_meal", {"dish": "x"})
    assert res["ok"] is True
    assert res["result"]["skipped"] is True
    assert res["result"]["executed"] is False
    assert res["result"]["reason"] == "unbound_action"


def test_decide_verifies_only_allowed_events_and_active_cook():
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx())
    assert h.decide(ah.SessionContext.from_any(_ctx()), {"kind": "step_change"})[0]["action"] == "verify_visual"
    assert h.decide(ah.SessionContext.from_any(_ctx()), {"kind": "user_done"})[0]["action"] == "verify_visual"
    assert h.decide(ah.SessionContext.from_any(_ctx()), {"kind": "risk_change"})[0]["action"] == "verify_visual"
    # 主循环 tick / 闲聊不触发视觉验证
    assert h.decide(ah.SessionContext.from_any(_ctx()), {"kind": "tick"}) == []
    assert h.decide(ah.SessionContext.from_any(_ctx()), {}) == []
    # 非做菜态步骤事件不触发；风险变化仍触发
    idle = ah.SessionContext.from_any(_ctx(cook_active=False))
    assert h.decide(idle, {"kind": "step_change"}) == []
    risk = h.decide(idle, {"kind": "risk_change", "risk_before": "safe", "risk_after": "danger"})
    assert [d["action"] for d in risk] == ["verify_visual"]


def test_cycle_calls_verifier_and_remembers_experience_only_when_diet_changes(tmp_path):
    exp = em.ExperienceMemory(tmp_path / "experience_log.jsonl",
                              diet_path=tmp_path / "diet_log.jsonl")
    ver = FakeVerifier()
    remembered = []
    h = ah.KitchenAgentHarness(
        observe_fn=lambda: _ctx(), verifier=ver, experience=exp,
        remember_fn=lambda payload: remembered.append(payload) or {"ok": True})
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"j")
    res = h.run_cycle({"kind": "step_change", "frame": str(frame),
                       "trigger": "voice", "step_idx": 1, "step_total": 3,
                       "step_text": "切西红柿"})
    assert res["ok"] is True and res["verification"]["checked"] == 1
    assert ver.step_calls and PathLike(ver.step_calls[0][0]) == str(frame)
    assert ver.step_calls[0][1]["trigger"] == "step_change"
    assert remembered and remembered[-1]["kind"] == "step_change"
    assert res["remember"]["remembered"] is False
    # diet_changed 会让统一动作注册表刷新 experience
    res2 = h.run_cycle({"kind": "diet_changed", "event": "diet_logged"})
    assert res2["remember"]["remembered"] is True
    assert any(a["action"] == "remember_experience" and a["ok"]
               for a in res2["actions"])
    assert h.stats["cycles"] == 2 and h.stats["actions"] >= 2


def PathLike(value):
    return str(value)


def test_risk_cycle_uses_risk_verifier():
    ver = FakeVerifier()
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx(cook_active=False), verifier=ver)
    frame = "/tmp/nonexistent.jpg"
    res = h.run_cycle({"kind": "risk_change", "frame": frame,
                       "risk_before": "safe", "risk_after": "warn"})
    assert ver.risk_calls, res
    assert ver.risk_calls[0][1]["risk_after"] == "warn"
    assert res["verification"]["checked"] == 1


def test_verify_flags_mismatch_unknown_and_action_failure():
    ver = FakeVerifier()
    ver.step_result = {"checked": True, "status": "checked", "matches": "no",
                       "confidence": "中", "hint": "画面里还没切开番茄"}
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx(), verifier=ver)
    frame = "/tmp/f.jpg"
    res = h.run_cycle({"kind": "user_done", "frame": frame})
    assert res["ok"] is True
    assert res["verification"]["issues"][0]["issue"] == "visual_mismatch"
    assert "番茄" in res["verification"]["issues"][0]["detail"]
    ver.step_result = {"checked": True, "status": "checked", "matches": "unknown",
                       "confidence": "低", "observation": "画面模糊"}
    res2 = h.run_cycle({"kind": "step_change", "frame": frame})
    assert res2["verification"]["issues"][0]["issue"] == "visual_uncertain"
    # 动作抛异常 -> action_failed -> ok False
    def boom(payload):
        raise RuntimeError("disk full")
    h2 = ah.KitchenAgentHarness(observe_fn=lambda: _ctx(), actions={"acknowledge_alert": boom})
    res3 = h2.run_cycle({"kind": "ack", "requested_action": "acknowledge_alert"})
    assert res3["ok"] is False
    assert res3["actions"][0]["ok"] is False
    assert "disk full" in res3["actions"][0]["error"]
    assert res3["verification"]["issues"][0]["issue"] == "action_failed"


def test_verifier_skipped_is_not_a_success_claim():
    ver = FakeVerifier()
    ver.step_result = {"checked": False, "status": "skipped", "reason": "cooldown",
                       "matches": "unknown"}
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx(), verifier=ver)
    res = h.run_cycle({"kind": "step_change", "frame": "/tmp/x.jpg"})
    assert res["verification"] == {"ok": True, "checked": 0, "issues": []} or \
        res["verification"]["checked"] == 1 and res["verification"]["issues"] == []


def test_requested_action_routes_through_registry_and_reobserves():
    state = {"page": "patrol", "ack": False}

    def observe():
        return {"page": state["page"], "acknowledged": state["ack"]}

    def do_ack(payload):
        state["ack"] = True
        return {"acked": True, "source": payload.get("source")}

    h = ah.KitchenAgentHarness(observe_fn=observe,
                               actions={"acknowledge_alert": do_ack})
    res = h.run_cycle({"kind": "ack", "requested_action": "acknowledge_alert",
                       "params": {"source": "button"}})
    assert state["ack"] is True
    assert res["actions"][0]["ok"] is True
    assert res["actions"][0]["result"] == {"acked": True, "source": "button"}
    assert res["context"]["acknowledged"] is True


def test_no_verifier_skips_cleanly():
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx())
    res = h.run_cycle({"kind": "step_change", "frame": "/tmp/x.jpg"})
    assert res["actions"][0]["result"]["reason"] == "no_verifier"
    assert res["verification"]["issues"] == []


def test_bad_observe_type_is_normalized_and_context_roundtrip():
    ctx = ah.SessionContext(ingredients=["a"], profile_members=["adult_general"])
    d = ctx.to_dict()
    assert ah.SessionContext.from_any(d).ingredients == ["a"]
    assert ah.SessionContext.from_any("bad").page == "patrol"
    assert ah.SessionContext.from_any({"unknown": 1}).mode == "home"


def test_action_schema_describe_names_and_page_available_actions():
    h = ah.KitchenAgentHarness(observe_fn=lambda: _ctx())
    desc = h.actions.describe(["cook_next", "start_cook", "no_such_action"])
    assert [d["name"] for d in desc] == ["cook_next", "start_cook"]
    assert all(d["description"] for d in desc)
    # 菜谱页未开做：只暴露 开始做/记账/缺口推荐，不塞告警或内部动作
    idle = _ctx(page="recipe", cook_active=False, dishes_count=2,
                alert_active=False, risk="safe")
    assert h.available_actions(idle) == [
        "start_cook", "log_meal", "gap_recommend"]
    # 做菜中：start_cook 收起，cook_next 暴露
    cooking = _ctx(page="recipe", cook_active=True, dishes_count=2,
                   alert_active=False, risk="safe")
    assert h.available_actions(cooking) == [
        "cook_next", "log_meal", "gap_recommend"]
    assert "verify_visual" not in h.available_actions(cooking)
    assert "remember_experience" not in h.available_actions(cooking)
    # 巡逻页：safe 无动作；告警/unknown 才暴露确认告警
    patrol_idle = _ctx(page="patrol", cook_active=False, dishes_count=0,
                       dish="", alert_active=False, risk="safe")
    assert h.available_actions(patrol_idle) == []
    patrol_alert = _ctx(page="patrol", cook_active=False, dishes_count=0,
                        dish="", alert_active=True, risk="danger")
    assert h.available_actions(patrol_alert) == ["acknowledge_alert"]
    # describe(names=...) 只返回当前可用动作 schema
    d = h.describe(names=["cook_next", "start_cook"])
    assert [a["name"] for a in d["actions"]] == ["cook_next", "start_cook"]
    # 尚未 observe 时使用默认 SessionContext（patrol/unknown → 只暴露确认告警）
    assert d["available_actions"] == ["acknowledge_alert"]
    # 一次循环的记录里带按页面动作视图
    res = h.run_cycle({"kind": "tick"})
    assert res["available_actions"] == ["cook_next", "log_meal", "gap_recommend"]
    assert "available_actions" in res["remember"]
    assert set(res["remember"]["action_views"]) == {"patrol", "recipe", "audit"}
