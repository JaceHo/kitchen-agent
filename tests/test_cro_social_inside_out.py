#!/usr/bin/env python3
"""CRO v9（inside-out）：从关系内核到外显触点的社交化交互回归。

覆盖：
1. 内核 `kitchen/social.py`：时段问候、纯感谢识别、状态感知修复、审计记忆回访、体面错误；
2. 对话层 `CookSession` / `VoiceFlow`：没听清时带当前进度与出口；「谢谢」不再被当食材/乱话；
3. 板端 UI：烹饪页入口（点击 / 语音）自然提起上次做的菜；感谢走 `voice_social` 事件；
   语音失败/补图失败不再把 Python 异常类名糊到用户脸上。
"""
from __future__ import annotations

import json
import queue
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, social  # noqa: E402
from kitchen.audit_log import AuditLog  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import VoiceFlow  # noqa: E402


class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts = []
        self.rects = []
        self.images = []

    def draw_rect(self, x, y, w, h, color, thickness=-1):
        if x == 0 and y == 0 and w == self.w and h == self.h:
            self.texts.clear()
            self.rects.clear()
            self.images.clear()
        self.rects.append((x, y, w, h, color))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, x, y, img):
        self.images.append((x, y, img))

    def save(self, path):
        Path(path).write_bytes(b"fake")


class _ImageMod:
    Color = _Color
    Image = _Canvas

    @staticmethod
    def load_font(name, path, size=22):
        return None

    @staticmethod
    def set_default_font(name):
        return None

    @staticmethod
    def load(path):
        return object() if Path(path).exists() else None


class _Disp:
    def __init__(self):
        self.last = None

    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        self.last = c


class _Touch:
    def __init__(self):
        self.events = []

    def read(self):
        return self.events.pop(0) if self.events else (0, 0, False)


def _make_ui(tmp_path):
    disp, touch = _Disp(), _Touch()

    class Display:
        @staticmethod
        def Display():
            return disp

    class Touchscreen:
        @staticmethod
        def TouchScreen():
            return touch

    ui = board_ui.KitchenUI(_maix=(Display, _ImageMod, Touchscreen, None))
    ui._ensure()
    ui._touch = touch
    return ui, touch


def _press(pt):
    return [(pt[0], pt[1], True), (pt[0], pt[1], False)]


def _events(tmp_path):
    p = Path(tmp_path) / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


# ---------- 1. 内核：时间感 / 社交识别 / 修复 / 记忆 / 体面失败 ----------

def test_ready_greeting_is_time_aware_and_keeps_two_entry_commands():
    cases = [
        (7, "早上好"), (14, "下午好"), (20, "晚上好"), (1, "夜深了"),
    ]
    for hour, lead in cases:
        ts = datetime(2026, 12, 22, hour, 0).timestamp()
        g = social.ready_greeting(ts)
        assert g.startswith(f"{lead}，"), g
        assert "我在呢" in g and "今天吃什么" in g and "开始巡检" in g
    # 脏时间值不能崩，退回当前时段问候
    assert "我在呢" in social.ready_greeting("not-a-timestamp")


def test_social_ack_detects_only_pure_thanks_or_praise():
    for t in ("谢谢", "谢谢你！", "辛苦啦", "谢谢，辛苦了", "太感谢了", "你真棒"):
        assert social.is_social_ack(t), t
    for t in ("谢谢你帮我看看还有西红柿", "谢谢观看", "今天天气不错", "嗯啊",
              "下一步谢谢", ""):
        assert not social.is_social_ack(t), t
    assert "不客气" in social.ack_reply("done") and "下一顿" in social.ack_reply("done")
    assert "下一步" in social.ack_reply("cooking")
    assert "第一个" in social.ack_reply("choosing")
    assert "想做饭" in social.ack_reply("idle")


def test_cook_unknown_repair_is_state_aware_and_honest():
    s = CookSession({"name": "番茄炒蛋", "steps": ["切番茄", "炒蛋"]}, {})
    s.start(now=1000.0)
    r0 = s.handle("今天天气怎么样", now=1001.0)
    assert "没听懂" in r0["voice"] and "下一步" in r0["voice"]
    assert s.idx == 0
    s.handle("下一步", now=1003.0)
    r1 = s.handle("今天天气怎么样", now=1005.0)
    assert "没听懂" in r1["voice"] and "第1步" in r1["voice"] and "共2步" in r1["voice"]
    assert s.idx == 1
    s.handle("下一步", now=1008.0)    # 报第 2 步
    s.handle("下一步", now=1010.0)    # 收尾 → done
    assert s.done
    r2 = s.handle("今天天气怎么样", now=1012.0)
    assert "没听懂" in r2["voice"] and "已经做好" in r2["voice"]
    assert s.done


def test_cook_thanks_does_not_advance_or_poison_next():
    spoken = []
    sinks = {"voice": spoken.append, "screen": lambda m: None}
    s = CookSession({"name": "番茄炒蛋", "steps": ["切番茄", "炒蛋"]}, sinks)
    s.start(now=1000.0)
    s.next(now=1001.0)
    before = s.idx
    r = s.handle("谢谢", now=1002.0)
    assert r.get("social") is True and "不客气" in r["voice"]
    assert s.idx == before
    nxt = s.handle("下一步", now=1003.0)
    assert "第2步" in nxt["voice"] and not nxt.get("deduped")
    s.next(now=1005.0)
    s.next(now=1007.0)
    assert s.done
    rd = s.handle("辛苦了！", now=1009.0)
    assert rd.get("social") is True and "不客气" in rd["voice"]
    assert "下一顿" in rd["voice"] and s.done


def test_voiceflow_thanks_is_social_and_does_not_change_phase():
    out = []
    flow = VoiceFlow(sinks={"voice": out.append, "screen": lambda m: None},
                     available=["番茄"])
    r = flow.handle("谢谢")
    assert r["intent"] == "social" and r["handled"] is True
    assert "不客气" in r["voice"] and flow.phase == "idle"
    assert any("不客气" in x for x in out)


def test_audit_memory_feeds_continuity_line_and_landing_status(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("cook", "start", meta={"dish": "旧菜"}, ts=10)
    log.record("cook", "done", title="做好了 · 番茄炒蛋",
               meta={"dish": "番茄炒蛋"}, ts=20)
    log.record("cook", "done", title="做好了 · 清蒸鱼", meta={}, ts=30)
    log.record("patrol", "done", meta={"dish": "不算"}, ts=40)
    entries = log.entries(newest_first=True)
    assert social.last_cooked_dish(entries)["dish"] == "清蒸鱼"
    hint = social.continuity_line(entries)
    assert "上次做了「清蒸鱼」" in hint and "今天想换一道吗" in hint
    landing = social.recipe_landing_status(entries)
    assert "上次做了「清蒸鱼」" in landing and "放食材到镜头下" in landing
    assert social.last_cooked_dish([None, "bad", {"kind": "cook",
                                                  "action": "done",
                                                  "meta": {}}]) is None
    assert social.continuity_line([]) == ""
    assert social.recipe_landing_status([], default="默认") == "默认"


def test_hospitable_errors_hide_exception_names_and_offer_next_step():
    texts = [
        social.voice_error_message("recipe"),
        social.voice_error_message("patrol"),
        social.recommend_error_message(),
        social.upload_request_error_message(),
        social.upload_merge_error_message(),
    ]
    for t in texts:
        assert "Error" not in t and "Exception" not in t and "error" not in t
    assert "语音识别失败" in texts[0] and "再说一次" in texts[0]
    assert "别急" in texts[2] and "再点" in texts[2]
    assert "局域网" in texts[3] and "再点" in texts[3]
    assert "再点" in texts[4] or "再用" in texts[4]


# ---------- 2. 外显层：板端 UI 入口 / 感谢事件 / 错误状态 ----------

def test_recipe_tab_surfaces_last_cooked_dish_from_audit(tmp_path):
    log_path = tmp_path / "events.jsonl"
    AuditLog(tmp_path / "audit.jsonl").record(
        "cook", "done", title="做好了 · 番茄炒蛋",
        meta={"dish": "番茄炒蛋"}, ts=100.0)
    ui, touch = _make_ui(tmp_path)
    ui.page = "patrol"
    tab_pt = (ui.button_rects()["tab_recipe"][0] + 2,
              ui.button_rects()["tab_recipe"][1] + 2)
    touch.events = _press(tab_pt)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(log_path), state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0, sinks={"log_only": lambda m: None},
        need_exit=lambda: ui.page == "recipe",
    )
    assert ui.page == "recipe"
    assert "上次做了「番茄炒蛋」" in ui.recipe_status
    assert "放食材到镜头下" in ui.recipe_status


def test_voice_switch_to_recipe_also_carries_continuity_hint(tmp_path):
    log_path = tmp_path / "events.jsonl"
    AuditLog(tmp_path / "audit.jsonl").record(
        "cook", "done", title="做好了 · 清蒸鱼",
        meta={"dish": "清蒸鱼"}, ts=100.0)
    ui, touch = _make_ui(tmp_path)
    ui.page = "patrol"
    q = queue.Queue()
    q.put("烹饪模式")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(log_path), state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0, sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.page == "recipe"
    assert "上次做了「清蒸鱼」" in ui.recipe_status
    assert "今天想换一道吗" in ui.recipe_status


def test_manual_thanks_gets_social_reply_not_food_error(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    r = ui.button_rects()
    vo_pt = (r["recipe_voice_btn"][0] + 2, r["recipe_voice_btn"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    touch.events = _press(vo_pt) + _press(ex_pt) + _press(ex_pt)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        listen_fn=lambda on_tick=None: "谢谢你",
    )
    assert ui.pool.all_names() == []
    assert "不客气" in ui.recipe_status
    assert "没听出食材" not in ui.recipe_status
    ev = _events(tmp_path)
    assert any(e["event"] == "voice_social" and e["context"] == "idle"
               and e["text"] == "谢谢你" for e in ev)
    assert not any(e["event"] == "voice_empty" for e in ev)


def test_cooking_thanks_records_voice_social_without_advancing(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["鸡蛋"], [{"name": "蛋汤", "mins": 5, "needs": ["鸡蛋"],
                             "steps": ["水烧开", "淋蛋液"], "missing": []}])
    ui.cook_next()                      # 第 1 步
    assert ui.cook is not None and not ui.cook.done and ui.cook.idx == 1
    q = queue.Queue()
    q.put("谢谢")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.cook.idx == 1 and not ui.cook.done
    ev = _events(tmp_path)
    assert any(e["event"] == "voice_social" and e["context"] == "cooking"
               and e["text"] == "谢谢" for e in ev)
    assert not any(e["event"] == "voice_cook_cmd" and e["text"] == "谢谢"
                   for e in ev)


def test_voice_failure_status_is_hospitable_and_event_keeps_diagnostic(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    r = ui.button_rects()
    vo_pt = (r["recipe_voice_btn"][0] + 2, r["recipe_voice_btn"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    touch.events = _press(vo_pt) + _press(ex_pt) + _press(ex_pt)

    def boom(on_tick=None):
        raise RuntimeError("asr down")

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, listen_fn=boom,
    )
    assert "语音识别失败" in ui.recipe_status
    assert "RuntimeError" not in ui.recipe_status
    assert "再说一次" in ui.recipe_status
    ev = _events(tmp_path)
    failed = [e for e in ev if e["event"] == "voice_failed"]
    assert failed and failed[0]["error"] == "RuntimeError"