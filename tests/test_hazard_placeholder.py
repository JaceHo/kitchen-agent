"""巡检 VLM 把提示词占位词「隐患名」当真实隐患返回的回归测试。"""
import json

from kitchen.actions import spoken_alert_text
from kitchen.events import Event
from kitchen.perception import is_placeholder_hazard, repair_hazard_item
from kitchen.vision import PROMPT, parse_verdict


def test_prompt_does_not_contain_placeholder_example():
    assert '"item":"隐患名"' not in PROMPT
    assert "禁止原样输出" in PROMPT


def test_parse_verdict_repairs_placeholder_from_evidence():
    raw = json.dumps({
        "scene": "桌面杂物", "person_present": True, "appliances": [],
        "hazards": [{
            "item": "隐患名", "confidence": "高",
            "evidence": "瓶罐摆放杂乱，电线缠绕",
            "action": "建议整理桌面，避免绊倒风险",
        }],
        "normal": False, "summary": "桌面杂物堆放，存在整理隐患",
    }, ensure_ascii=False)
    v = parse_verdict(raw)
    h = v["hazards"][0]
    assert h["item"] == "瓶罐摆放杂乱，电线缠绕"
    assert h["item_repaired"] is True
    assert h["confidence"] == "高"
    assert h["score"] == 0.9


def test_parse_verdict_placeholder_without_evidence_never_high_alert():
    raw = json.dumps({
        "scene": "桌面", "hazards": [{
            "item": "隐患名", "confidence": "高", "evidence": "", "action": "",
        }], "normal": False, "summary": "",
    }, ensure_ascii=False)
    h = parse_verdict(raw)["hazards"][0]
    assert h["item"] == ""
    assert h["confidence"] == "低"
    assert h["score"] == 0.0


def test_real_hazard_item_is_not_modified():
    raw = json.dumps({
        "scene": "灶台", "hazards": [{
            "item": "药品瓶罐", "confidence": "高", "evidence": "灶台边有药瓶",
            "action": "移走",
        }], "normal": False, "summary": "药品瓶罐靠近灶台",
    }, ensure_ascii=False)
    h = parse_verdict(raw)["hazards"][0]
    assert h["item"] == "药品瓶罐"
    assert "item_repaired" not in h


def test_spoken_alert_never_says_placeholder():
    ev = Event(ts=1.0, source="patrol", position="kitchen", scene="桌面杂物",
               hazard="隐患名", confidence="高", score=0.9,
               verdict={"summary": "桌面杂物堆放，存在整理隐患"})
    text = spoken_alert_text(ev)
    assert "隐患名" not in text
    assert "巡检提醒：" in text
    assert "桌面杂物堆放" in text


def test_placeholder_helper_variants():
    for s in ("隐患名", "具体隐患", "<隐患>", "{item}", "  隐患名  "):
        assert is_placeholder_hazard(s)
    for s in ("药品瓶罐", "瓶罐遮挡", "明火离人"):
        assert not is_placeholder_hazard(s)
    item, repaired = repair_hazard_item("隐患名", evidence="气瓶倒置。后续说明")
    assert repaired and item == "气瓶倒置"
