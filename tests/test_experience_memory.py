#!/usr/bin/env python3
"""轻量 ExperientialMemory：派生、哈希链、删除/清空与坏链拒读。"""
from __future__ import annotations

import json
import os
import stat
import time

import pytest

from kitchen import audit_log
from kitchen import diet_memory
from kitchen import experience_memory as em


def _ts(y, m, d, hh=12):
    return time.mktime((y, m, d, hh, 0, 0, 0, 0, -1))


def _seed_diet(tmp_path, *, now_ts=None):
    base = now_ts or _ts(2026, 12, 20, 18)
    dm = diet_memory.DietMemory(tmp_path / "diet_log.jsonl", now_fn=lambda: base)
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=_ts(2026, 12, 19, 18))
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=_ts(2026, 12, 20, 12))
    dm.log_meal("蒜蓉青菜", 1.0, ts=_ts(2026, 12, 20, 18))
    return dm


def _seed_audit(tmp_path, now_ts=None):
    p = tmp_path / "audit.jsonl"
    rows = [
        {"ts": _ts(2026, 12, 18, 9), "kind": "select", "action": "preference",
         "title": "忌口更新", "summary": "避开辣",
         "meta": {"action": "set", "tags": ["辣"], "ingredients": []}},
        {"ts": _ts(2026, 12, 19, 10), "kind": "patrol", "action": "round",
         "title": "巡检", "summary": "警告", "meta": {"risk": "warn"}},
        {"ts": _ts(2026, 12, 19, 10), "kind": "patrol", "action": "ack",
         "title": "我在这里", "summary": "确认", "meta": {}},
        {"ts": _ts(2026, 12, 20, 10), "kind": "patrol", "action": "round",
         "title": "巡检", "summary": "安全", "meta": {"risk": "safe"}},
        {"ts": _ts(2026, 12, 20, 11), "kind": "patrol", "action": "round",
         "title": "巡检", "summary": "待判定", "meta": {"risk": "unknown"}},
    ]
    for r in rows:
        audit_log.append_audit(p, r)
    os.chmod(p, 0o600)
    return p


def test_derive_summary_frequent_dishes_gaps_preferences_and_ack_rate(tmp_path):
    _seed_diet(tmp_path)
    audit_p = _seed_audit(tmp_path)
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=audit_p,
        profile_path=tmp_path / "diet_profile.json",
        now_fn=lambda: _ts(2026, 12, 20, 20))
    sm = exp.refresh(preferences={"avoid_tags": ["辣", "香菜"],
                                  "avoid_ingredients": ["花生"]})
    assert sm["stored"] is True
    assert sm["sources"]["diet_entries"] == 3
    assert sm["frequent_dishes"][0]["dish"] == "西红柿炒鸡蛋"
    assert sm["frequent_dishes"][0]["count"] == 2
    assert sm["frequent_dishes"][0]["servings"] == 4.0
    assert sm["recurring_gaps"], "两天都只有这些菜，应出现反复缺口"
    assert all(g["days"] >= 1 and g["label"] for g in sm["recurring_gaps"])
    # 提醒确认率 = 1 次 ack / 2 轮 warn+unknown 提醒
    assert sm["alert_stats"] == {"alert_rounds": 2, "ack_count": 1,
                                 "confirmation_rate": 0.5}
    assert sm["preference_changes"][0]["tags"] == ["辣"]
    assert sm["preferences_snapshot"] == {
        "avoid_tags": ["辣", "香菜"], "avoid_ingredients": ["花生"]}
    text = exp.format_summary(sm)
    assert "最常做" in text and "西红柿炒鸡蛋" in text
    assert "提醒确认 1/2" in text and "非医疗建议" in text
    # 不存照片/音频字段
    entry = exp.entries()[0]
    blob = json.dumps(entry, ensure_ascii=False)
    assert "photo" not in blob and "audio" not in blob


def test_refresh_is_append_only_only_on_change_and_chain_verifies(tmp_path):
    _seed_diet(tmp_path)
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=tmp_path / "audit.jsonl",
        profile_path=tmp_path / "diet_profile.json",
        now_fn=lambda: _ts(2026, 12, 20, 20))
    first = exp.refresh()
    assert first["stored"] is True and first["snapshot_count"] == 1
    rows1 = exp.entries()
    assert len(rows1) == 1 and rows1[0]["kind"] == "experience_snapshot"
    # 同样的数据再刷新不追加（append-only 不重复堆快照）
    second = exp.refresh()
    assert second["stored"] is False and second["snapshot_count"] == 1
    assert len(exp.entries()) == 1
    health = exp.verify()
    assert health["ok"] is True and health["count"] == 1
    # 新饮食记录 → 摘要变化 → 追加第二条且链可复核
    dm = diet_memory.DietMemory(tmp_path / "diet_log.jsonl",
                                now_fn=lambda: _ts(2026, 12, 21, 12))
    dm.log_meal("蒜蓉青菜", 2.0, ts=_ts(2026, 12, 21, 12))
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=_ts(2026, 12, 21, 18))
    exp2 = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=tmp_path / "audit.jsonl",
        profile_path=tmp_path / "diet_profile.json",
        now_fn=lambda: _ts(2026, 12, 21, 20))
    third = exp2.refresh()
    assert third["stored"] is True and third["snapshot_count"] == 2
    assert len(exp2.entries()) == 2
    assert exp2.verify()["ok"] is True
    assert stat.S_IMODE(exp2.log_path.stat().st_mode) == 0o600
    assert exp2.latest()["frequent_dishes"][0]["dish"] == "西红柿炒鸡蛋"


def test_preference_delta_between_snapshots(tmp_path):
    _seed_diet(tmp_path)
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=tmp_path / "audit.jsonl",
        profile_path=tmp_path / "diet_profile.json",
        now_fn=lambda: _ts(2026, 12, 20, 20))
    exp.refresh(preferences={"avoid_tags": ["辣"],
                             "avoid_ingredients": ["花生"]})
    sm2 = exp.refresh(preferences={"avoid_tags": ["辣", "香菜"],
                                   "avoid_ingredients": []})
    assert sm2["stored"] is True
    assert sm2["preference_delta"] == {
        "added_tags": ["香菜"], "removed_tags": [],
        "added_ingredients": [], "removed_ingredients": ["花生"]}
    text = exp.format_summary(sm2)
    assert "新避开" in text and "香菜" in text


def test_remove_last_clear_do_not_touch_diet_or_audit(tmp_path):
    _seed_diet(tmp_path)
    audit_p = _seed_audit(tmp_path)
    diet_rows_before = (tmp_path / "diet_log.jsonl").read_bytes()
    audit_before = audit_p.read_bytes()
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=audit_p,
        profile_path=tmp_path / "diet_profile.json",
        now_fn=lambda: _ts(2026, 12, 20, 20))
    exp.refresh()
    assert exp.remove_last() is True
    assert exp.entries() == []
    assert exp.remove_last() is False
    exp.refresh()
    assert len(exp.entries()) == 1
    assert exp.clear() == 1
    assert exp.latest() is None
    assert (tmp_path / "diet_log.jsonl").read_bytes() == diet_rows_before
    assert audit_p.read_bytes() == audit_before


def test_corrupt_chain_refuses_read_and_write_but_clear_recovers(tmp_path):
    _seed_diet(tmp_path)
    log = tmp_path / "experience_log.jsonl"
    exp = em.ExperienceMemory(log, diet_path=tmp_path / "diet_log.jsonl",
                              profile_path=tmp_path / "diet_profile.json",
                              now_fn=lambda: _ts(2026, 12, 20, 20))
    exp.refresh()
    # 篡改摘要但不改 hash → 坏链
    lines = log.read_text(encoding="utf-8").splitlines()
    obj = json.loads(lines[0])
    obj["summary"]["frequent_dishes"] = []
    lines[0] = json.dumps(obj, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert exp.verify()["ok"] is False
    assert exp.entries(strict=True) == []
    assert exp.latest() is None
    with pytest.raises(ValueError, match="experience_chain_broken"):
        exp.refresh()
    # 可显式清空重开
    exp.clear()
    assert exp.verify()["ok"] is True
    sm = exp.refresh()
    assert sm["stored"] is True


def test_empty_sources_no_spurious_snapshot(tmp_path):
    exp = em.ExperienceMemory(tmp_path / "experience_log.jsonl",
                              diet_path=tmp_path / "diet_log.jsonl",
                              audit_path=tmp_path / "audit.jsonl",
                              profile_path=tmp_path / "diet_profile.json",
                              now_fn=lambda: _ts(2026, 12, 20, 20))
    sm = exp.refresh()
    assert sm["stored"] is False and sm["snapshot_count"] == 0
    assert not (tmp_path / "experience_log.jsonl").exists()
    assert "还没有" in exp.format_summary(sm)


def test_memory_only_store_and_describe_storage(tmp_path):
    exp = em.ExperienceMemory(None, now_fn=lambda: _ts(2026, 12, 20, 20))
    exp.refresh(preferences={"avoid_tags": ["辣"]})
    assert exp.entries()
    d = exp.describe_storage()
    assert d["log_format"] == "append_only_sha256_chain"
    assert "experience" in d["disclaimer"] or "经验" in d["disclaimer"]

def test_frequent_dishes_decay_by_recency_and_view_caps(tmp_path):
    now = _ts(2026, 12, 20, 20)
    dm = diet_memory.DietMemory(tmp_path / "diet_log.jsonl",
                                now_fn=lambda: now)
    dm.log_meal("蒜蓉青菜", 1.0, ts=_ts(2026, 11, 25, 12))   # 25 天前
    dm.log_meal("西红柿炒鸡蛋", 1.0, ts=_ts(2026, 12, 20, 12))  # 今天
    out = tmp_path / "experience_log.jsonl"
    exp = em.ExperienceMemory(
        out, diet_path=tmp_path / "diet_log.jsonl",
        audit_path=tmp_path / "audit.jsonl",
        profile_path=tmp_path / "diet_profile.json",
        now_fn=lambda: now)
    sm = exp.refresh()
    dishes = sm["frequent_dishes"]
    assert dishes[0]["dish"] == "西红柿炒鸡蛋"  # 今天权重 1.0 > 25天前 ~0.29
    assert dishes[0]["recency_score"] == 1.0
    old = [d for d in dishes if d["dish"] == "蒜蓉青菜"][0]
    assert 0 < old["recency_score"] < 0.4
    assert sm["decay"]["frequent_half_life_days"] == 14
    # 常做菜最多 8 条（派生视图截断，不改原始日志）
    dm2 = diet_memory.DietMemory(tmp_path / "diet_log_many.jsonl",
                                 now_fn=lambda: now)
    names = [r["name"] for r in __import__("kitchen.cooking", fromlist=["x"]).load_recipes()]
    for name in names[:10]:
        dm2.log_meal(name, 1.0, ts=now)
    exp2 = em.ExperienceMemory(
        tmp_path / "experience_many.jsonl",
        diet_path=tmp_path / "diet_log_many.jsonl",
        profile_path=tmp_path / "diet_profile.json", now_fn=lambda: now)
    sm2 = exp2.derive_summary()
    assert len(sm2["frequent_dishes"]) == em.MAX_FREQUENT_DISHES == 8
    assert len(dm2.entries()) == 10


def test_preference_changes_90_day_window_decay_and_cap(tmp_path):
    now = _ts(2026, 12, 20, 20)
    audit_p = tmp_path / "audit.jsonl"
    rows = [
        {"ts": _ts(2026, 9, 10, 9), "kind": "select", "action": "preference",
         "meta": {"action": "set", "tags": ["旧辣"], "ingredients": []}},
        {"ts": _ts(2026, 11, 30, 9), "kind": "select", "action": "preference",
         "meta": {"action": "set", "tags": ["新辣"], "ingredients": []}},
    ]
    for i in range(12):
        rows.append({"ts": _ts(2026, 12, 1 + (i % 18), 9), "kind": "select",
                     "action": "preference",
                     "meta": {"action": "set", "tags": [f"辣{i}"],
                              "ingredients": []}})
    for r in rows:
        audit_log.append_audit(audit_p, r)
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=audit_p,
        now_fn=lambda: now)
    sm = exp.derive_summary()
    tags = [t for p in sm["preference_changes"] for t in p["tags"]]
    assert "旧辣" not in tags  # 超过 90 天过滤
    assert len(sm["preference_changes"]) == em.MAX_PREFERENCE_CHANGES == 8
    assert any(0 < float(p.get("weight") or 0) <= 1.0
               for p in sm["preference_changes"])
    assert sm["preference_lookback_days"] == 90


def test_action_memory_servings_steps_voice_counts_and_no_raw_text(tmp_path):
    now = _ts(2026, 12, 20, 20)
    dm = diet_memory.DietMemory(tmp_path / "diet_log.jsonl",
                                now_fn=lambda: now)
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=_ts(2026, 12, 19, 12))
    dm.log_meal("西红柿炒鸡蛋", 2.0, ts=_ts(2026, 12, 20, 12))
    dm.log_meal("蒜蓉青菜", 1.0, ts=_ts(2026, 12, 20, 18))
    audit_p = tmp_path / "audit.jsonl"
    secret = "原始语音文本不应入库"
    audit_rows = [
        {"ts": _ts(2026, 12, 19, 18), "kind": "cook", "action": "start",
         "meta": {"dish": "西红柿炒鸡蛋", "via": "button"}},
        {"ts": _ts(2026, 12, 19, 18), "kind": "cook", "action": "step",
         "meta": {"dish": "西红柿炒鸡蛋", "via": "voice", "text": secret}},
        {"ts": _ts(2026, 12, 19, 19), "kind": "cook", "action": "step",
         "meta": {"dish": "西红柿炒鸡蛋", "via": "button"}},
        {"ts": _ts(2026, 12, 19, 20), "kind": "cook", "action": "done",
         "meta": {"dish": "西红柿炒鸡蛋", "via": "voice"}},
        {"ts": _ts(2026, 12, 20, 12), "kind": "select", "action": "switch_dish",
         "meta": {"dish": "蒜蓉青菜", "source": "voice", "text": secret}},
        {"ts": _ts(2026, 12, 20, 18), "kind": "diet", "action": "correct",
         "meta": {"event": "diet_corrected", "source": "voice"}},
    ]
    for r in audit_rows:
        audit_log.append_audit(audit_p, r)
    ui_p = tmp_path / "ui_events.jsonl"
    ui_rows = [
        {"ts": _ts(2026, 12, 19, 18), "event": "voice_select",
         "source": "voice", "text": secret},
        {"ts": _ts(2026, 12, 19, 19), "event": "diet_logged",
         "source": "ambient", "text": secret},
        {"ts": _ts(2026, 12, 19, 20), "event": "voice_empty",
         "source": "ambient"},
        {"ts": _ts(2026, 12, 19, 21), "event": "voice_select_rejected",
         "source": "voice"},
        {"ts": _ts(2026, 12, 19, 22), "event": "voice_heard",
         "source": "ambient", "text": secret},
    ]
    ui_p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                            for r in ui_rows), encoding="utf-8")
    exp = em.ExperienceMemory(
        tmp_path / "experience_log.jsonl",
        diet_path=tmp_path / "diet_log.jsonl", audit_path=audit_p,
        profile_path=tmp_path / "diet_profile.json",
        ui_events_path=ui_p, now_fn=lambda: now)
    sm = exp.refresh()
    a = sm["action_stats"]
    assert a["window_days"] == 30
    assert a["common_servings"] == {"servings": 2.0, "avg": 1.67,
                                    "samples": 3}
    assert a["step_advance"]["step"] == 2
    assert a["step_advance"]["done"] == 1
    assert a["step_advance"]["start"] == 1
    assert a["step_advance"]["button"] == 2
    assert a["step_advance"]["voice"] == 2
    counts = {x["action"]: x["count"] for x in a["action_counts"]}
    assert counts["select.switch_dish"] == 1
    assert counts["diet.correct"] == 1
    assert a["voice_commands"] == {
        "success": 2, "failed": 1, "empty": 1, "total": 4,
        "success_rate": 0.5}
    text = exp.format_summary(sm)
    assert "常用2人份" in text and "步骤按钮2/语音2" in text
    assert "换菜1次" in text and "改份数1次" in text
    assert "语音成功2/4" in text
    # 只存聚合计数：不落原文/照片/音频
    blob = json.dumps(exp.entries()[0], ensure_ascii=False)
    assert secret not in blob
    assert "photo" not in blob and "audio" not in blob
    assert '"text"' not in blob
    d = exp.describe_storage()
    assert d["frequent_half_life_days"] == 14
    assert d["preference_lookback_days"] == 90
    assert d["ui_events_path"].endswith("ui_events.jsonl")
