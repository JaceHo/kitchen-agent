#!/usr/bin/env python3
"""按需视觉验证：只在三类事件触发、冷却/单飞、失败诚实 unknown。"""
from __future__ import annotations

import pytest

from kitchen import visual_verify as vv


def _frame(tmp_path, name="frame.jpg"):
    p = tmp_path / name
    p.write_bytes(b"fake-jpeg")
    return str(p)


def test_parse_vision_json_prefers_last_answer_object():
    text = ('先复述 schema：{"matches":"yes|no|unknown","confidence":"高|中|低"} '
            '答案：{"matches":"no","confidence":"中","observation":"还没切",'
            '"hint":"先切西红柿"}')
    d = vv._parse_vision_json(text)
    assert d["matches"] == "no" and d["observation"] == "还没切"
    assert vv._parse_vision_json("") is None
    assert vv._parse_vision_json("not json") is None


def test_norm_helpers():
    assert vv._norm_match("YES") == "yes"
    assert vv._norm_match("false") == "no"
    assert vv._norm_match("看不清") == "unknown"
    assert vv._norm_risk("正常") == "safe"
    assert vv._norm_risk("警告") == "warn"
    assert vv._norm_risk("DANGER") == "danger"
    assert vv._norm_risk("???") == "unknown"
    assert vv._norm_confidence("high") == "高"
    assert vv._norm_confidence(0.9) == "高"
    assert vv._norm_confidence("") == "未知"


def test_function_verify_step_no_frame_and_failure_honest(monkeypatch, tmp_path):
    res = vv.verify_step(None, dish="西红柿炒鸡蛋", step_idx=1, step_total=3,
                         step_text="切西红柿", trigger="step_change")
    assert res["checked"] is False and res["status"] == "skipped"
    assert res["reason"] == "no_frame" and res["matches"] == "unknown"
    res2 = vv.verify_step(_frame(tmp_path), dish="x", trigger="repeat")
    assert res2["checked"] is False and res2["reason"] == "trigger_not_allowed"
    # 模型失败 → error / unknown，不抛异常
    monkeypatch.setattr(vv, "_ask_vision_json", lambda *a, **k: "")
    res3 = vv.verify_step(_frame(tmp_path), dish="x", step_idx=1,
                          step_total=2, step_text="切菜", trigger="user_done")
    assert res3["checked"] is False and res3["status"] == "error"
    assert res3["reason"] == "vision_failed" and res3["matches"] == "unknown"
    # 坏 JSON → error
    monkeypatch.setattr(vv, "_ask_vision_json", lambda *a, **k: "不是JSON")
    res4 = vv.verify_step(_frame(tmp_path), dish="x", step_idx=1,
                          step_total=2, step_text="切菜", trigger="step_change")
    assert res4["checked"] is False and res4["reason"] == "bad_json"


def test_function_verify_step_parses_valid_json(monkeypatch, tmp_path):
    def fake(path, prompt, **kw):
        assert "切西红柿" in prompt and "第 1/3 步" in prompt
        return ('{"matches":"yes","confidence":"高","observation":"番茄已切开",'
                '"hint":""}')
    monkeypatch.setattr(vv, "_ask_vision_json", fake)
    res = vv.verify_step(_frame(tmp_path), dish="西红柿炒鸡蛋", step_idx=1,
                         step_total=3, step_text="切西红柿", trigger="step_change")
    assert res["checked"] is True and res["status"] == "checked"
    assert res["matches"] == "yes" and res["confidence"] == "高"
    assert "番茄" in res["observation"] and res["latency_ms"] >= 0


def test_selective_verifier_triggers_calls_and_throttles(tmp_path):
    calls = []
    clock = {"t": 1000.0}

    def call_fn(path, payload):
        calls.append((path, dict(payload)))
        return {"matches": "yes", "confidence": "高",
                "observation": "看到切菜的刀和番茄"}

    ver = vv.SelectiveVisualVerifier(
        call_fn=call_fn, min_interval=30.0, now_fn=lambda: clock["t"])
    frame = _frame(tmp_path)
    res = ver.verify_step(frame, dish="西红柿炒鸡蛋", step_idx=1,
                          step_total=3, step_text="切西红柿", trigger="user_done")
    assert res["checked"] is True and res["matches"] == "yes"
    assert calls and calls[0][1]["trigger"] == "user_done"
    assert ver.stats["calls"] == 1
    # 冷却期内再请求 → skipped cooldown，不调用模型
    clock["t"] += 10
    res2 = ver.verify_step(frame, dish="西红柿炒鸡蛋", step_idx=2,
                           step_total=3, step_text="炒蛋", trigger="step_change")
    assert res2["status"] == "skipped" and res2["reason"] == "cooldown"
    assert len(calls) == 1 and ver.stats["skipped"] == 1
    # 冷却结束 → 调用
    clock["t"] += 21
    res3 = ver.verify_step(frame, dish="西红柿炒鸡蛋", step_idx=2,
                           step_total=3, step_text="炒蛋", trigger="step_change")
    assert res3["status"] == "checked" and len(calls) == 2
    # 无帧/非法触发不调用模型
    assert ver.verify_step(None, trigger="step_change")["reason"] == "no_frame"
    assert ver.verify_step(frame, trigger="tick")["reason"] == "trigger_not_allowed"
    assert len(calls) == 2


def test_selective_verifier_marks_busy_and_exceptions(tmp_path):
    state = {"ver": None, "busy_seen": False}

    def call_fn(path, payload):
        state["busy_seen"] = bool(state["ver"]._busy)
        raise RuntimeError("vlm timeout")

    ver = vv.SelectiveVisualVerifier(call_fn=call_fn, min_interval=0)
    state["ver"] = ver
    res = ver.verify_step(_frame(tmp_path), dish="x", step_idx=1,
                          step_total=2, step_text="s", trigger="step_change")
    assert state["busy_seen"] is True
    assert res["checked"] is False and res["status"] == "error"
    assert res["reason"] == "verifier_exception"
    assert res["matches"] == "unknown"
    assert ver.stats["errors"] == 1
    assert ver._busy is False


def test_selective_risk_verifier_consistency_and_no_call_for_safe_frames(tmp_path):
    calls = []

    def risk_fn(path, payload):
        calls.append(dict(payload))
        return {"risk": "danger", "confidence": "高",
                "evidence": "灶上有明火且无人在场", "summary": "建议关火"}

    ver = vv.SelectiveVisualVerifier(risk_call_fn=risk_fn, min_interval=0)
    frame = _frame(tmp_path)
    res = ver.verify_risk(frame, risk_before="safe", risk_after="warn",
                          trigger="risk_change")
    assert res["checked"] is True and res["risk"] == "danger"
    assert res["consistent"] is False
    assert calls and calls[0]["risk_after"] == "warn"
    assert ver.verify_risk(None, risk_before="safe", risk_after="warn")["reason"] == "no_frame"
    assert ver.verify_risk(frame, risk_before="safe", risk_after="warn",
                           trigger="tick")["reason"] == "trigger_not_allowed"
    assert len(calls) == 1


def test_verifier_describe_is_honest_about_selective_mode(tmp_path):
    ver = vv.SelectiveVisualVerifier(call_fn=lambda p, x: {"matches": "unknown"},
                                     min_interval=5)
    desc = ver.describe()
    assert desc["selective"] is True and desc["min_interval"] == 5
    assert desc["stats"]["calls"] == 0 and desc["last_result"] is None