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
    sample_img = tmp_path / "recipe_live.jpg"
    sample_img.write_bytes(b"jpg")
    ui.recipe_frame = str(sample_img)
    touch.events = _press(ui.button_rects()["recipe_step"])
    sent: list[tuple] = []
    state = {"sent_at": 0.0, "t0": time.time()}

    def push(content):
        sent.append(("text", content, None))
        state["sent_at"] = time.time()
        return True

    def push_img(content, image_path=None):
        sent.append(("image", content, image_path))
        state["sent_at"] = time.time()
        return True

    push.send_with_image = push_img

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
    assert sent[0][0] == "image" and sent[0][2] == str(sample_img)
    assert "冬瓜排骨汤" in sent[0][1] and "第1步的计时到了" in sent[0][1]
    log = tmp_path / "ui_events.jsonl"
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("event") == "cook_notify" and r.get("ok") is True
               and r.get("fired") == [1] for r in rows), rows


# ── 图文告警（低清小图）回归 ─────────────────────────────────────────────

def _big_test_image(tmp_path: Path):
    from PIL import Image
    im = Image.effect_noise((1200, 900), 70).convert("RGB")
    p = tmp_path / "big_camera_frame.jpg"
    im.save(p, format="JPEG", quality=95)
    return p


def test_prepare_push_image_compresses_to_small_jpeg(tmp_path):
    big = _big_test_image(tmp_path)
    raw_size = big.stat().st_size
    prepared = notifier.prepare_push_image(str(big))
    assert prepared is not None
    data, name = prepared
    assert name.endswith(".jpg")
    assert 0 < len(data) < raw_size
    assert len(data) <= 120_000
    from PIL import Image
    import io
    with Image.open(io.BytesIO(data)) as im:
        assert max(im.size) <= notifier.PUSH_IMAGE_MAX_SIDE
        assert im.format == "JPEG"
    assert notifier.prepare_push_image(str(tmp_path / "missing.jpg")) is None


def test_send_feishu_with_image_uploads_compressed_image_and_posts_post(tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "sec_test")
    monkeypatch.setenv("FEISHU_OPEN_ID", "ou_test")
    big = _big_test_image(tmp_path)
    raw_size = big.stat().st_size
    monkeypatch.setattr(notifier, "_feishu_token", lambda a, s: "tok")
    uploaded = []

    def fake_upload(token, data, filename="zaoling.jpg"):
        uploaded.append((token, data, filename))
        return "img_v3_test_key"

    monkeypatch.setattr(notifier, "_feishu_upload_image", fake_upload)
    api_calls = []

    def fake_api(url, payload, token="", timeout=5):
        api_calls.append((url, payload, token))
        return {"code": 0}

    monkeypatch.setattr(notifier, "_feishu_api", fake_api)
    assert notifier.send_feishu_with_image(
        title="灶灵 · 做菜提醒",
        content="菜品：冬瓜排骨汤\n第1步的计时到了（10分钟）——该进行下一步了。",
        image_path=str(big)) is True
    assert len(uploaded) == 1 and uploaded[0][0] == "tok"
    assert len(uploaded[0][1]) < raw_size
    url, payload, token = api_calls[0]
    assert token == "tok" and payload["msg_type"] == "post"
    post = json.loads(payload["content"])
    blocks = post["zh_cn"]["content"]
    assert post["zh_cn"]["title"] == "灶灵 · 做菜提醒"
    assert blocks[0][0]["tag"] == "text" and "冬瓜排骨汤" in blocks[0][0]["text"]
    assert blocks[1][0]["tag"] == "img" and blocks[1][0]["image_key"] == "img_v3_test_key"


def test_send_feishu_with_image_falls_back_to_text_when_upload_or_post_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "sec_test")
    monkeypatch.setenv("FEISHU_OPEN_ID", "ou_test")
    monkeypatch.setattr(notifier, "_feishu_token", lambda a, s: "tok")
    monkeypatch.setattr(notifier, "_feishu_upload_image", lambda *a, **k: "")
    calls = []
    monkeypatch.setattr(notifier, "_feishu_api",
                        lambda url, payload, token="", timeout=5:
                        calls.append(payload) or {"code": 0})
    big = _big_test_image(tmp_path)
    assert notifier.send_feishu_with_image(
        title="灶灵 · 巡检告警", content="位置：厨房\n隐患：明火", image_path=str(big)) is True
    assert calls[-1]["msg_type"] == "text"
    assert "【灶灵 · 巡检告警】" in json.loads(calls[-1]["content"])["text"]

    # post 发送业务失败时也应退回 text
    calls.clear()
    monkeypatch.setattr(notifier, "_feishu_upload_image", lambda *a, **k: "img_key")
    seq = iter([{"code": 9999}, {"code": 0}])
    monkeypatch.setattr(notifier, "_feishu_api",
                        lambda url, payload, token="", timeout=5:
                        calls.append(payload) or next(seq))
    assert notifier.send_feishu_with_image(
        title="灶灵 · 做菜提醒", content="提醒到点", image_path=str(big)) is True
    assert [c["msg_type"] for c in calls] == ["post", "text"]


def test_board_push_sink_send_with_image_uses_feishu_rich_channel(monkeypatch):
    calls = []
    monkeypatch.setattr(notifier, "channel_ready", lambda *a, **k: True)
    monkeypatch.setattr(notifier, "send_wechat_with_image",
                        lambda channel=None, title="", content="", image_path=None:
                        calls.append((channel, title, content, image_path)) or True)
    sink = board.make_push_sink(kind="patrol")
    assert sink.send_with_image("位置：厨房\n隐患：明火", "/tmp/frame.jpg") is True
    assert calls == [(None, "灶灵 · 巡检告警", "位置：厨房\n隐患：明火", "/tmp/frame.jpg")]
    cook = board.make_push_sink(kind="cook")
    assert cook.send_with_image("菜品：冬瓜排骨汤", "/tmp/pan.jpg") is True
    assert calls[-1][1] == "灶灵 · 做菜提醒" and calls[-1][3] == "/tmp/pan.jpg"


def test_actions_run_passes_event_evidence_as_push_image(tmp_path):
    img = tmp_path / "patrol_frame.jpg"
    img.write_bytes(b"jpg")
    ev = Event(ts=1.0, source="patrol", position="kitchen", scene="灶台",
               hazard="灶台明火未关", confidence="高", score=0.95,
               evidence=str(img))
    got = []

    def push(msg):
        got.append(("text", msg))
        return True

    def push_img(msg, image_path=None):
        got.append(("image", msg, image_path))
        return True

    push.send_with_image = push_img
    done = actions.run(ev, {"push": push, "screen_alert": lambda m: True,
                            "voice_callout": lambda m: True})
    assert "push" in done
    assert got and got[0][0] == "image" and got[0][2] == str(img)


def test_notify_cook_reminders_passes_live_image_to_sink(tmp_path):
    log = tmp_path / "ui_events.jsonl"
    cook = CookSession({"name": "冬瓜排骨汤", "steps": ["焯水"]}, {})
    got = []

    def push(content):
        got.append(("text", content))
        return True

    def push_img(content, image_path=None):
        got.append(("image", content, image_path))
        return True

    push.send_with_image = push_img
    img = tmp_path / "live.jpg"
    img.write_bytes(b"jpg")
    due = [{"at": 1, "sec": 600,
            "voice": "「冬瓜排骨汤」第1步的计时到了（10分钟）——该进行下一步了。"}]
    assert board_ui.notify_cook_reminders(
        cook, due, push, ui_log=str(log), async_send=False,
        image_path=str(img)) is True
    assert got and got[0][0] == "image" and got[0][2] == str(img)
    assert "第1步的计时到了" in got[0][1]
