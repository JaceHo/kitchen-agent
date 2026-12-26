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


def test_generic_user_text_helpers_cover_all_error_shapes():
    from kitchen.user_text import (friendly_live_error, friendly_notice,
                                   friendly_omni_status, friendly_recipe_text,
                                   friendly_spoken_text, friendly_status,
                                   looks_technical)
    for raw in (
        "巡检失败：RuntimeError: boom",
        "本机 Omni 服务启动异常：OSError: [Errno 2] ...",
        "实时问答失败：InvalidStatus: HTTP 404",
        "抓帧失败：CameraBusy",
        "播放失败：TypeError: expected str",
        "响应结构异常（ValueError）",
        "Expecting value: line 1 column 1 (char 0)",
    ):
        assert looks_technical(raw), raw
        for out in (friendly_status(raw), friendly_notice(raw),
                    friendly_recipe_text(raw), friendly_spoken_text(raw),
                    friendly_live_error(raw)):
            assert out and not looks_technical(out), (raw, out)
            assert not any(tok in out for tok in
                           ("RuntimeError", "OSError", "InvalidStatus",
                            "HTTP 404", "CameraBusy", "ValueError",
                            "Expecting value", "Errno", "JSON")), out
    # 正常的用户提示原样保留
    assert friendly_status("语音识别失败——没听清，再说一次") == "语音识别失败——没听清，再说一次"
    assert friendly_status("烹饪模式 · 第 2 步") == "烹饪模式 · 第 2 步"
    assert friendly_live_error("画面暂时不可用") == "画面暂时不可用"
    assert friendly_omni_status("正在听你说…") == "正在听你说…"
    assert friendly_omni_status("实时问答失败：mock_omni_disconnected") == "实时问答失败，请稍后再试"
    assert friendly_omni_status("实时问答不可用：RuntimeError") == "实时问答不可用，请稍后再试"


def test_board_ui_all_error_fields_and_canvas_sanitized(tmp_path):
    from tests.test_board_ui import _make_ui

    ui, _fake = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_status("巡检失败：RuntimeError: boom")
    ui.set_notice("首问没自动送达：tts: URLError", seconds=10.0)
    ui.set_dishes([], "推荐失败：ValueError: bad json")
    ui.set_live_frame(None, now=time.time(), error="抓帧失败：CameraBusy")
    ui.omni_state = "active"
    ui.omni_status = "本机 Omni 服务启动异常：OSError: [Errno 2]"
    ui.camera_message = "看台面失败：KeyError"
    ui.voice_prompt = "语音识别失败：JSONDecodeError"
    # 故意直接塞入历史遗留技术串：渲染层仍须守门
    ui.recipe_status = "响应结构异常（TypeError）"
    ui.alert = "[kitchen] 灶台判定失败转人工 (未知)"
    ui.audit_entries = [{
        "ts": time.time(), "kind": "patrol", "action": "round",
        "title": "巡检 · JSON 损坏", "summary": "判定失败（RuntimeError），转人工",
    }]
    ui.audit_sel = 0
    for page in ("recipe", "cooking", "recipe_home", "voice", "audit", "patrol", "omni"):
        ui.page = page
        ui.render()
        joined = "\n".join(t[2] for t in ui._disp.last.texts)
        for bad in ("RuntimeError", "OSError", "TypeError", "KeyError",
                    "ValueError", "JSON", "解析", "判定失败", "转人工",
                    "事件链", "InvalidStatus", "HTTP 404", "CameraBusy",
                    "Errno", "播放失败"):
            assert bad not in joined, (page, bad, joined)
    assert "CameraBusy" in ui.live_error  # 原始诊断仍保留在状态变量/审计中
    assert "RuntimeError" not in ui.status and "JSON" not in ui.notice


def test_voice_callout_and_board_sinks_sanitize_technical_text(tmp_path):
    from kitchen import board as board_mod
    from tests.test_board_ui import _make_ui

    ui, _fake = _make_ui(tmp_path)
    calls = []
    sinks = board_ui_build_sinks(ui, log_fn=calls.append)
    assert sinks["voice_callout"]("播放失败：RuntimeError: boom") is True
    assert any("<voice_callout>" in c and "RuntimeError" not in c for c in calls)

    class _FakeScreen:
        def __init__(self):
            self.lines = []
        def show(self, text):
            self.lines.append(text)
            return True
    class _FakeVoice:
        def __init__(self):
            self.lines = []
        def __call__(self, text, mode=None):
            self.lines.append(text)
            return True
    scr, voc = _FakeScreen(), _FakeVoice()
    board_sinks = board_mod.make_sinks(screen=scr, voice=voc, push=False)
    assert board_sinks["screen_alert"]("[厨房] 灶台判定失败转人工 (未知)") is True
    assert board_sinks["screen_alert"]("[厨房] 灶台明火 (高)") is True
    assert "JSON" not in scr.lines[0] and "转人工" not in scr.lines[0]
    assert scr.lines[1] == "[厨房] 灶台明火 (高)"
    assert board_sinks["voice_callout"]("播放失败：OSError: boom") is True
    assert "OSError" not in voc.lines[0] and "播放失败" not in voc.lines[0]


def board_ui_build_sinks(ui, *, log_fn):
    from kitchen import board_ui
    return board_ui.build_sinks(ui, push=False, voice=False, log_fn=log_fn)


def test_push_sinks_never_send_technical_hazard_text(monkeypatch):
    from kitchen import board as board_mod, notifier

    sent = []
    monkeypatch.setattr(notifier, "channel_ready", lambda: True)
    def fake_send(*a, **k):
        content = k.get("content", a[2] if len(a) > 2 else "")
        sent.append(content)
        return True
    monkeypatch.setattr(notifier, "send_wechat", fake_send)
    for sink in (board_mod.make_push_sink(), notifier.push_sink()):
        assert sink("[厨房] 灶台判定失败转人工 (未知)") is True
        assert sink("[厨房] 灶台明火 (高)") is True
    for i, text in enumerate(sent):
        assert "JSON" not in text and "转人工" not in text and "判定失败" not in text
        if i % 2 == 1:
            assert text == "[厨房] 灶台明火 (高)"


def test_diet_dialogue_exception_reply_has_no_class_name():
    from kitchen.diet_dialogue import DietDialogue

    class _BoomMemory:
        def entries(self): return []
    d = DietDialogue(_BoomMemory())
    def boom(*a, **k):
        raise RuntimeError("exploded")
    d._handle = boom
    r = d.handle("记一下这顿 西红柿炒鸡蛋 1人份")
    assert r["intent"] == "diet_error"
    assert "饮食记录这一步没成功" in r["reply"]
    assert "RuntimeError" not in r["reply"] and "exploded" not in r["reply"]
    assert r.get("error") == "RuntimeError"


def test_photo_delete_failure_message_and_event(tmp_path, monkeypatch):
    from kitchen.photo_inbox import PhotoInbox

    inbox = PhotoInbox(tmp_path)
    p = inbox.inbox_dir / "p.jpg"
    p.write_bytes(b"x")
    orig_unlink = Path.unlink
    def fail_unlink(self, *a, **k):
        if self == p:
            raise OSError("disk full")
        return orig_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", fail_unlink)
    r = inbox.delete("p.jpg")
    assert r["ok"] is False and r["reason"] == "delete_failed"
    assert "OSError" not in r["message"] and "disk full" not in r["message"]
    events = [json.loads(line) for line in inbox.events_path.read_text().splitlines() if line]
    assert any(e.get("kind") == "upload_delete_failed" and e.get("error") == "OSError"
               for e in events)


def test_console_http_and_audit_meta_never_expose_internal_errors(tmp_path):
    from kitchen import console as console_mod
    from tests.test_unified_console_cro import _Server

    assert "RuntimeError" not in console_mod._safe_error_message(
        RuntimeError("boom"))
    assert console_mod._safe_error_message(ValueError("食材名称不能为空")) == "食材名称不能为空"
    assert "Expecting value" not in console_mod._safe_error_message(
        ValueError("Expecting value: line 1 column 1 (char 0)"))
    item = {
        "ts": time.time(), "kind": "patrol", "action": "round",
        "title": "巡检 · JSON 损坏",
        "summary": "判定失败（RuntimeError），转人工",
        "meta": {"detail": [{"target_label": "灶台", "normal": False,
                             "summary": "JSON 损坏",
                             "hazards": ["判定失败转人工"]}]},
    }
    c = object.__new__(console_mod.ConsoleApp)
    out = c._audit_item(item, 1, "none", "", {})
    for bad in ("JSON", "RuntimeError", "转人工", "判定失败", "事件链"):
        assert bad not in out["title"] and bad not in out["summary"]
        assert bad not in out["meta"]["detail"][0]["summary"]
        assert all(bad not in h for h in out["meta"]["detail"][0]["hazards"])

    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        srv.app.dashboard = boom_dashboard
        st, _, body = srv.get("/api/dashboard")
        data = json.loads(body.decode("utf-8"))
        assert st == 500 and data["ok"] is False
        assert "ZeroDivisionError" not in data["error"]
        assert "division" not in data["error"]
        assert "JSON" not in data["error"]
        st, bad = srv.post_raw("/api/pantry/add", b"{bad", {"Content-Type": "application/json"})
        assert st == 400 and bad["ok"] is False
        assert "JSON" not in bad["error"] and "line 1" not in bad["error"]
    finally:
        srv.close()


def boom_dashboard(*a, **k):
    raise ZeroDivisionError("division by zero")
