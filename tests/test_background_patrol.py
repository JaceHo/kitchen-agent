#!/usr/bin/env python3
"""P0-1：烹饪页/实时问答/复盘页期间后台巡检不停摆，告警不吞。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from test_board_ui import _make_ui  # noqa: E402

FRAME = str(ROOT / "tests" / "fixtures" / "ingredients1.jpg")


def _danger_verdict(path):
    return {
        "normal": False,
        "hazards": [{"item": "明火离人", "confidence": "高", "score": 0.9}],
        "summary": "灶台有明火且无人",
        "confidence": "高",
        "person_present": False,
        "appliances": [{"appliance": "燃气灶", "state": "running",
                        "evidence": "明火", "confidence": "高"}],
    }


def _away_danger_state():
    now = time.time()
    return KitchenState(mode="away", stove_hot=1.0, person_present=False,
                        away_since=now - 120.0, person_absent_since=now - 120.0,
                        updated_ts=now, last_risk="safe")


def _run_bg(tmp_path, ui, state, *, voice_sink=None):
    st = {"n": 0}

    def need_exit():
        st["n"] += 1
        return bool(ui.alert) or st["n"] > 300

    sinks = {"screen_alert": ui.alert_sink, "log_only": lambda m: None}
    if voice_sink is not None:
        sinks["voice_callout"] = voice_sink
    board_ui.run_ui_loop(
        ui, lambda t: (_ for _ in ()).throw(AssertionError("应复用 live_frame_fn")),
        _danger_verdict,
        targets=[{"id": "stove", "label": "灶台"},
                 {"id": "person", "label": "人在场"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=state, mode="away", interval=0, rounds=0,
        live_interval=999, live_frame_fn=lambda: FRAME,
        sinks=sinks, need_exit=need_exit,
    )


def test_recipe_page_background_patrol_detects_danger_and_global_alert(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    _run_bg(tmp_path, ui, _away_danger_state())
    assert ui.risk == "danger", ui.risk
    assert ui.alert, "后台巡检告警必须落到全局告警条"
    events = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert '"kind": "patrol"' in events and '"round"' in events
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any(str(ui.alert)[:12] in t for t in texts), "烹饪页必须显示全局告警条"


def test_omni_active_background_patrol_defers_voice_but_keeps_screen_alert(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.omni_state = "active"
    ui.omni_status = "正在听你说…"
    spoken = []
    _run_bg(tmp_path, ui, _away_danger_state(),
            voice_sink=lambda msg: spoken.append(msg))
    assert ui.risk == "danger"
    assert ui.alert, "实时问答期间也必须有可见告警"
    assert spoken == [], "Omni 活跃时巡检语音必须延后，避免和实时问答抢扬声器"
    ev = (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8")
    assert "patrol_voice_deferred" in ev
