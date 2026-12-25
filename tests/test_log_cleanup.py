"""历史 events/audit/ui_events 去重压缩测试（2026-12-25）。"""
from __future__ import annotations

import json
from pathlib import Path

from kitchen import audit_log, events, log_health

# 2026-12-25 20:00:00 +08:00 附近，确保同一天
T0 = 1798200000.0


def _patrol_event(ts, *, target="stove", normal=True, hazard="",
                  confidence="低", summary="正常", actions=None):
    return {
        "ts": ts, "source": "patrol", "position": "kitchen",
        "scene": "灶台", "hazard": hazard, "confidence": confidence,
        "score": 0, "actions": ["log_only"] if actions is None else actions,
        "evidence": f"/tmp/f_{ts}.jpg", "note": "",
        "verdict": {"target_id": target, "target_label": target,
                    "normal": normal, "summary": summary,
                    "hazards": []},
    }


def test_compact_events_drops_normal_and_collapses_same_day_duplicates():
    rows = []
    for i in range(5):
        rows.append(_patrol_event(T0 + i, normal=True, actions=["log_only"]))
    for i in range(4):  # 同一目标同一天同一异常：保留首末两条
        rows.append(_patrol_event(T0 + 10 + i, normal=False,
                                  hazard="电线杂乱", confidence="高",
                                  summary="电线杂乱", actions=[]))
    for i in range(3):  # unknown 同样同日去重
        rows.append(_patrol_event(T0 + 20 + i, normal=False,
                                  hazard="灶台判定失败转人工",
                                  confidence="未知", summary="JSON 损坏",
                                  actions=[]))
    rows.append({"ts": T0 + 30, "source": "voice", "position": "kitchen",
                 "scene": "语音", "hazard": "明火离人", "confidence": "高",
                 "score": 0, "actions": ["voice_callout"],
                 "verdict": {}, "evidence": "", "note": ""})
    rows.append(_patrol_event(T0 + 86400 + 1, normal=False,
                              hazard="电线杂乱", confidence="高",
                              summary="第二天同一隐患", actions=[]))
    kept, stats = log_health.compact_events(rows)
    assert stats["dropped_normal"] == 5
    assert stats["dropped_duplicate"] == 3  # 4→2, 3→2
    assert len(kept) == 6
    # 顺序保持：保留首个与末个异常 timestamp，非 patrol 事件不丢
    ts_list = [r["ts"] for r in kept]
    assert ts_list == sorted(ts_list)
    assert T0 + 10 in ts_list and T0 + 13 in ts_list
    assert T0 + 20 in ts_list and T0 + 22 in ts_list
    assert any(r["source"] == "voice" for r in kept)
    assert T0 + 86400 + 1 in ts_list


def test_compact_audit_keeps_manual_nonpatrol_and_collapses_rounds_verify():
    rows = []
    for i in range(5):
        rows.append({"ts": T0 + i, "kind": "patrol", "action": "round",
                     "title": "巡检 · 安全", "summary": "今天家里一切正常。",
                     "meta": {"risk": "safe", "abnormal": []}})
    for i in range(3):
        rows.append({"ts": T0 + 20 + i, "kind": "patrol", "action": "round",
                     "title": "巡检 · 待判定", "summary": "判定存疑",
                     "meta": {"risk": "unknown", "abnormal": ["灶台"]}})
    rows.append({"ts": T0 + 30, "kind": "patrol", "action": "round",
                 "title": "巡检 · 安全 · 手动", "summary": "本轮无新事件。",
                 "meta": {"risk": "safe", "manual": True}})
    for i in range(4):
        rows.append({"ts": T0 + 40 + i, "kind": "patrol", "action": "verify",
                     "title": "风险画面复核", "summary": "",
                     "meta": {"status": "error", "risk_before": "safe",
                              "risk_after": "unknown",
                              "reason": "risk_change"}})
    rows.append({"ts": T0 + 50, "kind": "cook", "action": "step",
                 "title": "排骨焯水", "summary": "下一步", "meta": {}})
    rows.append({"ts": T0 + 51, "kind": "cook", "action": "step",
                 "title": "排骨焯水", "summary": "下一步", "meta": {}})
    kept, stats = log_health.compact_audit(rows)
    assert len(kept) == 9
    assert stats["dropped_duplicate"] == 6
    # 手动、非巡检 cook 两条均保留
    assert sum(1 for a in kept if a["kind"] == "cook") == 2
    assert sum(1 for a in kept if (a.get("meta") or {}).get("manual")) == 1
    assert sum(1 for a in kept if a["action"] == "round") == 5
    assert sum(1 for a in kept if a["action"] == "verify") == 2


def test_compact_ui_events_collapses_same_day_noise_keeps_first_last():
    rows = [
        {"ts": T0 + i, "event": "voice_heard", "source": "ambient",
         "text": "I."} for i in range(10)
    ]
    rows.append({"ts": T0 + 20, "event": "patrol_cadence",
                 "interval_sec": 60})
    rows.append({"ts": T0 + 86400, "event": "voice_heard",
                 "source": "ambient", "text": "I."})
    kept, stats = log_health.compact_ui_events(rows)
    assert len(kept) == 4
    assert stats["dropped_duplicate"] == 8


def test_compact_data_logs_rechains_backups_and_is_idempotent(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    ev_path, au_path = data / "events.jsonl", data / "audit.jsonl"
    ui_path = data / "ui_events.jsonl"
    # 写入带哈希链的原始日志
    for i in range(4):
        events.append_event(ev_path, events.Event(
            ts=T0 + i, source="patrol", position="kitchen", scene="灶台",
            hazard="", confidence="低", actions=["log_only"],
            verdict={"target_id": "stove", "normal": True}))
    for i in range(3):
        events.append_event(ev_path, events.Event(
            ts=T0 + 10 + i, source="patrol", position="kitchen", scene="灶台",
            hazard="电线杂乱", confidence="高", actions=[],
            verdict={"target_id": "stove", "normal": False}))
    for i in range(4):
        log_health.append_jsonl(au_path, {
            "ts": T0 + i, "kind": "patrol", "action": "round",
            "title": "巡检 · 安全", "summary": "今天家里一切正常。",
            "meta": {"risk": "safe"}, "photo": ""}, chain=True)
    log_health.append_jsonl(au_path, {
        "ts": T0 + 20, "kind": "cook", "action": "step",
        "title": "排骨焯水", "summary": "下一步", "meta": {},
        "photo": ""}, chain=True)
    for i in range(5):
        log_health.append_jsonl(ui_path, {
            "ts": T0 + i, "event": "voice_heard", "source": "ambient",
            "text": "I."}, chain=False)

    # dry-run 不改文件
    dry = log_health.compact_data_logs(data, apply=False)
    assert dry["changed"] is False and dry["dropped_total"] == 10
    assert not list(data.glob("*.bak"))

    rep = log_health.compact_data_logs(data, apply=True)
    assert rep["changed"] is True
    by_name = {Path(f["file"]).name: f for f in rep["files"]}
    assert by_name["events.jsonl"]["after"] == 2       # 异常保留首末，normal 全删
    assert by_name["audit.jsonl"]["after"] == 3        # safe 首末 + cook
    assert by_name["ui_events.jsonl"]["after"] == 2    # 同文本首末
    assert by_name["events.jsonl"]["backup"]
    assert Path(by_name["events.jsonl"]["backup"]).is_file()
    assert (data / "log_cleanup_report.json").is_file()

    # 重链后仍可复核，并能在末尾继续追加
    assert events.verify_chain(ev_path)["ok"] is True
    assert audit_log.verify_audit_chain(au_path)["ok"] is True
    events.append_event(ev_path, events.Event(
        ts=T0 + 99, source="patrol", position="kitchen", scene="灶台",
        hazard="明火离人", confidence="高", actions=["voice_callout"],
        verdict={"target_id": "stove", "normal": False}))
    assert events.verify_chain(ev_path)["ok"] is True
    log_health.append_jsonl(au_path, {
        "ts": T0 + 99, "kind": "cook", "action": "step",
        "title": "下一步", "summary": "测试", "meta": {},
        "photo": ""}, chain=True)
    assert audit_log.verify_audit_chain(au_path)["ok"] is True

    # 再跑一次是幂等的：不再丢行、不再产生备份
    backups_before = sorted(data.glob("*.bak"))
    rep2 = log_health.compact_data_logs(data, apply=True)
    assert rep2["changed"] is False
    assert sorted(data.glob("*.bak")) == backups_before
