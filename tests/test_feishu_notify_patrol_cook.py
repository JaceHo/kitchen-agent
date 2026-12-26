#!/usr/bin/env python3
"""灶灵飞书通知回归：巡检高危告警 + 做菜模式计时/提醒到点都必须发得出去、文案可读。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import actions, board, board_ui, notifier  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.events import Event  # noqa: E402


def test_patrol_high_alert_pushes_readable_feishu_body():
    ev = Event(ts=1.0, source="patrol", position="kitchen", scene="灶台",
               hazard="灶台明火未关", confidence="高", score=0.95)
    sent: list[str] = []

    def push(msg):
        sent.append(msg)
        return True

    done = actions.run(ev, {
        "screen_alert": lambda m: True,
        "voice_callout": lambda m: True,
        "push": push,
    })
    assert done == ["screen_alert", "voice_callout", "push"]
    assert len(sent) == 1
    body = sent[0]
    assert "位置：厨房" in body
    assert "隐患：灶台明火未关" in body
    assert "置信度：高" in body
    assert "请及时查看" in body
    assert "[" not in body and "(高)" not in body


def test_patrol_push_text_never_leaks_technical_diagnostic():
    ev = Event(ts=1.0, source="patrol", position="kitchen", scene="灶台",
               hazard="灶台判定失败转人工", confidence="未知", score=0.0)
    body = actions.push_alert_text(ev)
    assert "JSON" not in body and "转人工" not in body and "判定失败" not in body
    assert "情况：" in body and "请人工确认" in body


def test_push_sink_titles_for_patrol_and_cook(monkeypatch):
    calls = []
    monkeypatch.setattr(notifier, "channel_ready", lambda *a, **k: True)
    monkeypatch.setattr(notifier, "send_wechat",
                        lambda channel=None, title="", content="":
                        calls.append((channel, title, content)) or True)
    assert board.make_push_sink(kind="patrol")("位置：厨房\n隐患：明火\n请及时查看。") is True
    assert board.make_push_sink(kind="cook")("菜品：冬瓜排骨汤\n第1步计时到了") is True
    assert board.make_push_sink()("补图请求") is True
    assert calls[0][1] == "灶灵 · 巡检告警"
    assert calls[1][1] == "灶灵 · 做菜提醒"
    assert calls[2][1] == "灶灵"
    assert "隐患：明火" in calls[0][2]
    assert "冬瓜排骨汤" in calls[1][2]


def test_cook_reminder_content_formats_step_timer_and_alarm():
    dish = {"name": "冬瓜排骨汤", "steps": ["焯水", "炖煮"],
            "timers": [{"at": 1, "sec": 600}]}
    content = notifier.cook_reminder_content(
        "冬瓜排骨汤",
        [{"at": 1, "sec": 600,
          "voice": "「冬瓜排骨汤」第1步的计时到了（10分钟）——该进行下一步了。"}])
    assert content.splitlines() == [
        "菜品：冬瓜排骨汤",
        "第1步的计时到了（10分钟）——该进行下一步了。",
    ]
    alarm = notifier.cook_reminder_content(
        "冬瓜排骨汤",
        [{"at": None, "kind": "alarm", "id": 1, "sec": 120,
          "voice": "提醒：2分钟到了，看看火候或锅里的情况。"}])
    assert alarm.splitlines() == [
        "菜品：冬瓜排骨汤",
        "提醒：2分钟到了，看看火候或锅里的情况。",
    ]
    assert notifier.cook_reminder_content("", []) == ""
    assert CookSession is not None  # 保持导入面，提示做菜会话是提醒来源


def test_build_sinks_registers_cook_push(monkeypatch):
    ui = SimpleNamespace(alert_sink=lambda msg: True, page="patrol")
    sinks = board_ui.build_sinks(ui, push=True, voice=False,
                                 log_fn=lambda msg: None)
    assert "push" in sinks and "cook_push" in sinks
    assert callable(sinks["cook_push"])
    sinks2 = board_ui.build_sinks(ui, push=False, voice=False,
                                  log_fn=lambda msg: None)
    assert "push" not in sinks2 and "cook_push" not in sinks2


def test_notify_cook_reminders_sends_and_records_ui_event(tmp_path):
    log = tmp_path / "ui_events.jsonl"
    dish = {"name": "冬瓜排骨汤", "steps": ["焯水", "炖煮"],
            "timers": [{"at": 1, "sec": 600}]}
    cook = CookSession(dish, {"voice": lambda m: None})
    sent = []

    def push(content):
        sent.append(content)
        return True

    due = [{"at": 1, "sec": 600,
            "voice": "「冬瓜排骨汤」第1步的计时到了（10分钟）——该进行下一步了。"}]
    assert board_ui.notify_cook_reminders(
        cook, due, push, ui_log=str(log), async_send=False) is True
    assert sent and "冬瓜排骨汤" in sent[0] and "第1步的计时到了" in sent[0]
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert rows and rows[-1]["event"] == "cook_notify"
    assert rows[-1]["ok"] is True and rows[-1]["fired"] == [1]


def test_notify_cook_reminders_failure_and_missing_channel_never_break(tmp_path):
    log = tmp_path / "ui_events.jsonl"
    cook = CookSession({"name": "冬瓜排骨汤", "steps": ["焯水"]}, {})
    due = [{"at": None, "kind": "alarm", "id": 2, "sec": 120,
            "voice": "提醒：2分钟到了，看看火候或锅里的情况。"}]

    def bad_push(content):
        raise RuntimeError("network boom")

    assert board_ui.notify_cook_reminders(
        cook, due, bad_push, ui_log=str(log), async_send=False) is False
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["event"] == "cook_notify" and rows[-1]["ok"] is False
    assert board_ui.notify_cook_reminders(cook, due, None) is False
    assert board_ui.notify_cook_reminders(cook, [], bad_push) is False


def test_notify_cook_reminders_async_does_not_block(tmp_path):
    log = tmp_path / "ui_events.jsonl"
    cook = CookSession({"name": "冬瓜排骨汤", "steps": ["焯水"]}, {})
    sent = []
    due = [{"at": None, "kind": "alarm", "id": 1, "sec": 60,
            "voice": "提醒：1分钟到了，看看火候或锅里的情况。"}]
    assert board_ui.notify_cook_reminders(
        cook, due, lambda content: sent.append(content) or True,
        ui_log=str(log), async_send=True) is True
    deadline = time.time() + 2.0
    while time.time() < deadline and not sent:
        time.sleep(0.01)
    assert sent and "1分钟到了" in sent[0]


def test_ui_loop_step_timer_due_sends_cook_push(tmp_path, monkeypatch):
    """真走 run_ui_loop：做菜第 1 步计时到点 → cook_push 收到飞书正文并写 cook_notify。"""
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_hardware_dev_angles import (_base_kwargs, _make_ui, _press,
                                          _recipe_ready)
    ui, touch = _make_ui()
    dish = {"name": "冬瓜排骨汤", "mins": 10,
            "needs": ["排骨"], "missing": [],
            "steps": ["排骨焯水", "小火炖煮"],
            "timers": [{"at": 1, "sec": 1, "say": "该撇沫了"}]}
    _recipe_ready(ui, [dict(dish)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    sent: list[str] = []
    state = {"sent_at": 0.0, "t0": time.time()}

    def push(content):
        sent.append(content)
        state["sent_at"] = time.time()
        return True

    def done():
        return ((state["sent_at"] and time.time() - state["sent_at"] > 0.4)
                or time.time() - state["t0"] > 8.0)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"scene": "灶台", "normal": True,
                                     "hazards": [], "summary": "正常",
                                     "confidence": "高", "person_present": True},
        need_exit=done,
        **_base_kwargs(tmp_path, live_interval=0.02, live_frame_fn=lambda: None,
                       sinks={"log_only": lambda m: None, "cook_push": push}))
    assert sent, "动手计时到点没有触发 cook_push"
    assert "冬瓜排骨汤" in sent[0] and "第1步的计时到了" in sent[0]
    log = tmp_path / "ui_events.jsonl"
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("event") == "cook_notify" and r.get("ok") is True
               and r.get("fired") == [1] for r in rows), rows
