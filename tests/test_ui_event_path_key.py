"""omni 打断/探测事件 payload 含 path 字段时不得与 _append_ui_event 参数冲突崩溃。"""
import json

from kitchen import board_ui


def test_append_ui_event_allows_path_and_event_keys_in_props(tmp_path, monkeypatch):
    monkeypatch.setattr(board_ui.qa_trace, "mirror_ui_event", lambda *a, **k: None)
    ui_log = tmp_path / "ui_events.jsonl"
    board_ui._append_ui_event(str(ui_log), "omni_barge_probe", path="builtin",
                              rms=3.0, far=True)
    board_ui._append_ui_event(str(ui_log), "omni_interrupted", reason="voice",
                              path="builtin", event="near")
    rows = [json.loads(line) for line in ui_log.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["event"] == "omni_barge_probe"
    assert rows[0]["path"] == "builtin" and rows[0]["far"] is True
    assert rows[1]["event"] == "omni_interrupted"
    assert rows[1]["path"] == "builtin"
