"""用户界面永不出现 JSON 解析错误；药品/杂物误报不再上屏（真实板端 2026-12-26）。

根因链（/maixapp/zaoling/data/events.jsonl 实测）：
1. MiniCPM-V 把 appliances 数组写成 ["none", "state": "unknown", ...] 非法结构
   → parse_verdict 判「JSON 损坏」→ patrol 转「灶台判定失败转人工」→ 屏显详情
   直接打印「JSON 损坏/解析失败」。
2. 提示词示例含「药品瓶罐/电线杂乱」+ 低置信无 evidence 的 hazards 仍进
   abnormal/summary → 屏显「需要留意：药品瓶罐杂乱」。
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import spoken_alert_text  # noqa: E402
from kitchen.events import Event, read_events  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol, summarize  # noqa: E402
from kitchen.user_text import (friendly_patrol_alert, friendly_patrol_detail,  # noqa: E402
                               friendly_patrol_summary, friendly_spoken_alert)
from kitchen.vision import PROMPT, parse_verdict  # noqa: E402


MALFORMED_RAW = (
    '{"scene":"屏幕显示的应用列表界面","person_present":true,'
    '"appliances":["none","state":"unknown",'
    '"evidence":"屏幕显示的应用图标列表，无电器器具","confidence":"低"],'
    '"hazards":[],"normal":true,"summary":"屏幕显示应用列表，无厨房安全隐患。"}'
)


def test_malformed_appliances_array_is_repaired_not_json_error():
    v = parse_verdict(MALFORMED_RAW)
    assert v["scene"] == "屏幕显示的应用列表界面"
    assert v["normal"] is True and v["hazards"] == []
    assert v["summary"] != "JSON 损坏"
    assert v["appliances"] == [{
        "name": "none", "state": "unknown",
        "evidence": "屏幕显示的应用图标列表，无电器器具",
        "confidence": "低",
    }]


def test_truncated_vlm_output_is_salvaged():
    raw = MALFORMED_RAW[:MALFORMED_RAW.index('"normal":')] + '"normal":'
    v = parse_verdict(raw)
    assert v["summary"] not in ("JSON 损坏", "解析失败")
    assert v["scene"] == "屏幕显示的应用列表界面"
    assert v["person_present"] is True
    assert v["normal"] is True
    assert v["appliances"] and v["appliances"][0]["name"] == "none"


def test_garbage_input_still_reports_internal_failure_for_audit():
    assert parse_verdict("")["summary"] == "解析失败"
    assert parse_verdict("我看了一眼")["summary"] == "解析失败"
    assert parse_verdict('{"a": }')["summary"] == "JSON 损坏"


def test_prompt_no_longer_biases_med_bottle_or_wire_clutter():
    assert "药品" not in PROMPT
    assert "电线杂乱" not in PROMPT
    assert "不属于安全隐患" in PROMPT or "不属于厨房安全隐患" in PROMPT
    assert "空数组 []" in PROMPT


def test_low_confidence_ungrounded_hazards_are_logged_not_alerted(tmp_path):
    log = tmp_path / "events.jsonl"

    def analyze(_frame):
        return {
            "scene": "桌面杂物", "person_present": True, "appliances": [],
            "hazards": [
                {"item": "药品瓶罐杂乱", "confidence": "低", "evidence": "",
                 "action": "", "score": 0.3},
                {"item": "电线缠绕", "confidence": "低", "evidence": "",
                 "action": "", "score": 0.3},
                {"item": "不明容器", "confidence": "低", "evidence": "",
                 "action": "", "score": 0.3},
            ],
            "normal": False,
            "summary": "桌面上摆放着多种药品及杂物，存在药品瓶罐杂乱及电线缠绕的隐患。",
        }

    rep = patrol(lambda t: "frame.jpg", analyze, {},
                 log_path=str(log), targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == []
    assert "药品" not in rep["summary"] and "需要留意" not in rep["summary"]
    assert "一切正常" in rep["summary"] or "未见明确" in rep["summary"]
    detail = rep["detail"][0]
    assert detail["normal"] is True
    assert len(detail["_filtered_low_hazards"]) == 3
    evs = read_events(str(log))
    assert all("药品" not in e["hazard"] and "电线" not in e["hazard"] for e in evs)


def test_normal_clutter_summary_is_neutralized(tmp_path):
    def analyze(_frame):
        return {"scene": "桌面杂物", "person_present": True, "appliances": [],
                "hazards": [], "normal": True,
                "summary": "桌面摆放个人药瓶与杂物，无厨房安全隐患"}

    rep = patrol(lambda t: "f.jpg", analyze, {},
                 log_path=str(tmp_path / "e.jsonl"), targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == []
    assert "药瓶" not in rep["summary"] and "杂物" not in rep["summary"]
    assert "一切正常" in rep["summary"] or "未见" in rep["summary"]


def test_contradictory_normal_false_with_safe_summary_is_coerced(tmp_path):
    """真板部署后实测：normal:false + hazards:[] + summary:未见厨房安全隐患。"""
    def analyze(_frame):
        return {"scene": "桌面杂物", "person_present": True, "appliances": [],
                "hazards": [], "normal": False,
                "summary": "未见厨房安全隐患"}

    rep = patrol(lambda t: "f.jpg", analyze, {},
                 log_path=str(tmp_path / "e.jsonl"), targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == []
    assert rep["detail"][0]["normal"] is True
    assert "一切正常" in rep["summary"]
    assert "需要留意" not in rep["summary"]


def test_grounded_real_hazard_still_alerts(tmp_path):
    def analyze(_frame):
        return {"scene": "灶台", "person_present": True, "appliances": [],
                "hazards": [{"item": "锅具干烧", "confidence": "高",
                             "evidence": "锅内无液体冒烟", "action": "关火"}],
                "normal": False, "summary": "锅具干烧"}

    rep = patrol(lambda t: "f.jpg", analyze, {},
                 log_path=str(tmp_path / "e.jsonl"), targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == ["灶台"]
    assert "锅具干烧" in rep["summary"]


def test_spoken_alert_never_says_internal_error_terms():
    for hazard in ("灶台判定失败转人工", "JSON 损坏", "JSON 解析错误", ""):
        ev = Event(ts=1.0, source="patrol", position="kitchen", scene="",
                   hazard=hazard, confidence="未知", score=0.0)
        text = spoken_alert_text(ev)
        for bad in ("JSON", "json", "解析", "损坏", "判定失败", "转人工"):
            assert bad not in text, (hazard, text)
        assert "画面暂时看不清" in text


def test_ui_text_helpers_sanitize_technical_strings():
    assert "JSON" not in friendly_patrol_summary("JSON 损坏")
    assert "判定失败" not in friendly_patrol_detail("采集/判定失败（RuntimeError），转人工确认")
    assert "事件链" not in friendly_patrol_summary("判定存疑（无具体条目，见事件链）")
    assert "转人工" not in friendly_patrol_alert("[kitchen] 灶台判定失败转人工 (未知)")
    assert "转人工" not in friendly_spoken_alert("灶台判定失败转人工", "未知")
    # 正常用户文案原样保留
    assert friendly_patrol_summary("灶台明火离人，请立即查看") == "灶台明火离人，请立即查看"
    assert friendly_patrol_alert("[kitchen] 灶台明火 (高)") == "[kitchen] 灶台明火 (高)"


def test_board_ui_summary_detail_and_canvas_never_show_json(tmp_path):
    from tests.test_board_ui import _make_ui

    ui, _fake = _make_ui(tmp_path)
    ui.page = "patrol"
    ui.set_report({
        "ts": time.time(), "risk": "unknown",
        "summary": "判定存疑（无具体条目，见事件链）",
        "detail": [{"target_label": "人在场", "normal": False,
                    "summary": "JSON 损坏"}],
    })
    ui.alert_sink("[kitchen] 人在场判定失败转人工 (未知)")
    ui.render()
    assert "JSON" not in ui.summary and "事件链" not in ui.summary
    assert "JSON" not in ui.detail[0]["summary"]
    texts = [t[2] for t in ui._disp.last.texts]
    joined = "\n".join(texts)
    for bad in ("JSON", "解析失败", "判定失败", "转人工", "事件链"):
        assert bad not in joined, (bad, joined)


def test_console_audit_summary_sanitized():
    from kitchen import console as console_mod

    c = object.__new__(console_mod.ConsoleApp)
    item = c._audit_item({
        "ts": time.time(), "kind": "patrol", "action": "round",
        "title": "巡检 · 待判定", "summary": "JSON 损坏",
    }, 1, "none", "", {})
    assert "JSON" not in item["summary"]
    assert item["summary"]
