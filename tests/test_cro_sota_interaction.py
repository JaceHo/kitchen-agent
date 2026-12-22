#!/usr/bin/env python3
"""CRO v10：SOTA-aligned interaction（inside-out）。

对齐 2026 语音 Agent 基线交互能力：
1. 多轮记忆 / 复述（刚才说什么了）——统一 DialogueLedger，跨做菜/模式/计时/Omini/巡检；
2. 可解释推荐（为什么推荐这个）——deterministic used/missing/mins 说明；
3. 用户控制（别说了 / 停一下）——清空未播队列 + 屏上视觉反馈 + 可选 sink stop 钩子；
4. 统一输出记忆：复述不覆盖原话，CookSession / VoiceFlow / 板端共用同一内核。
"""
from __future__ import annotations

import json
import queue
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, interaction  # noqa: E402
from kitchen.cooking import CookSession, recommend  # noqa: E402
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


# ---------- 1. SOTA 交互内核 ----------

def test_dialogue_ledger_remembers_filters_and_caps():
    led = interaction.DialogueLedger(max_items=3)
    assert led.remember("   ") is None
    led.remember("第一句", source="tts", mode="patrol")
    led.remember("第二句", source="cooking", mode="recipe")
    led.remember("第三句", source="omni", mode="recipe")
    led.remember("第四句", source="tts", mode="recipe")
    assert led.last()["text"] == "第四句"
    assert led.last("omni")["text"] == "第三句"
    assert [x["text"] for x in led.recent(5)] == ["第二句", "第三句", "第四句"]
    assert [x["text"] for x in led.recent(2)] == ["第三句", "第四句"]
    assert led.recent(0) == []
    other = interaction.DialogueLedger()
    assert other.last() is None                      # 实例隔离
    led.clear()
    assert led.last() is None


def test_recap_request_and_reply_semantics():
    for t in ("刚才说什么", "你刚才说什么了？", "刚才说了什么", "刚才说啥来着",
              "刚才那句话是什么", "再说一遍刚才说的", "你刚刚讲了什么"):
        assert interaction.is_recap_request(t), t
    for t in ("再说一遍", "没听清", "刚才说到哪了", "为什么推荐这个",
              "别说了", "谢谢"):
        assert not interaction.is_recap_request(t), t
    assert interaction.recap_reply({"text": "第1步：切番茄"}) == \
        "刚才我说的是：「第1步：切番茄」"
    assert "还没说话" in interaction.recap_reply(None)
    long_text = "啊" * 200
    out = interaction.recap_reply(long_text)
    assert out.endswith("…」") and len(out) < 190


def test_stop_and_reason_request_precision():
    for t in ("别说了", "先别说了", "不要说了", "别播了", "停一下",
              "停止播报", "安静一下"):
        assert interaction.is_stop_request(t), t
    for t in ("先别继续", "停下", "不用了", "下一步", "为什么推荐这个"):
        assert not interaction.is_stop_request(t), t
    for t in ("为什么推荐这个", "为什么是这道", "为啥选它", "推荐理由是什么",
              "怎么选的", "为什么"):
        assert interaction.is_reason_request(t), t
    for t in ("为什么盐要后放", "下一步", "谢谢", "刚才说什么"):
        assert not interaction.is_reason_request(t), t


def test_explain_recommendation_is_deterministic_and_honest():
    dish = {"name": "番茄炒蛋", "used": ["番茄", "鸡蛋"], "missing": [],
            "mins": 10}
    out = interaction.explain_recommendation(dish, ["番茄", "鸡蛋"])
    assert out == "推荐「番茄炒蛋」，用上了番茄、鸡蛋，食材齐全，约10分钟。"
    partial = interaction.explain_recommendation(
        {"name": "葱爆蛋", "used": ["鸡蛋"], "missing": ["葱"], "mins": 8})
    assert "还差葱" in partial and "食材齐全" not in partial and "约8分钟" in partial
    fallback = interaction.explain_recommendation(
        {"name": "清炒时蔬"}, ["青菜"])
    assert "从你确认的食材里挑的" in fallback
    assert "按你确认的食材" in interaction.explain_recommendation("坏数据")
    assert "按你确认的食材" in interaction.explain_recommendation({})


def test_recommend_exposes_used_for_explanation():
    hits = recommend(["西红柿", "鸡蛋"], top_k=1)
    assert hits and hits[0]["name"]
    assert "used" in hits[0] and hits[0]["used"]
    assert "西红柿" in hits[0]["used"] or "番茄" in hits[0]["used"]
    text = interaction.explain_recommendation(hits[0], ["西红柿", "鸡蛋"])
    assert "推荐「" in text and "用上了" in text


def test_wrap_spoken_sink_records_only_successful_alerts():
    led = interaction.DialogueLedger()
    calls = []

    def sink(msg, **kw):
        calls.append((msg, kw))
        return True

    wrapped = interaction.wrap_spoken_sink(sink, led, source="patrol_alert")
    wrapped("风险danger 灶台干烧", mode="patrol")
    assert calls == [("风险danger 灶台干烧", {"mode": "patrol"})]
    rec = led.last("patrol_alert")
    assert rec and rec["text"] == "风险danger 灶台干烧" and rec["mode"] == "patrol"

    def fail(msg, **kw):
        return False

    w2 = interaction.wrap_spoken_sink(fail, led, source="patrol_alert")
    w2("播报失败不该冒充已说")
    assert led.last("patrol_alert")["text"] == "风险danger 灶台干烧"


# ---------- 2. 对话状态机：CookSession / VoiceFlow ----------

def test_cook_recap_returns_last_utterance_including_timer_without_advancing():
    spoken = []
    dish = {"name": "番茄炒蛋", "steps": ["切番茄", "炒蛋"],
            "timers": [{"at": 1, "sec": 60, "say": "给番茄翻个面"}],
            "mins": 3, "tags": [], "needs": ["番茄", "鸡蛋"]}
    s = CookSession(dish, {"voice": spoken.append, "screen": lambda m: None})
    assert s.handle("刚才说什么", now=1000.0)["voice"].startswith("我刚才还没说话")
    s.start(now=1000.0)
    s.next(now=1001.0)                     # 第 1 步
    first_step = s.last_utterance
    assert "切番茄" in first_step
    r = s.handle("刚才说什么了？", now=1002.0)
    assert r["recap"] is True and "刚才我说的是" in r["voice"]
    assert first_step in r["voice"] and s.idx == 1
    assert s.last_utterance == first_step  # 复述不覆盖原话
    ticked = s.tick(now=1065.0)
    assert ticked and "计时到了" in ticked[0]["voice"]
    assert "计时到了" in s.last_utterance
    r2 = s.handle("你刚才说了什么", now=1066.0)
    assert "计时到了" in r2["voice"] and s.done is False and s.idx == 1


def test_voice_flow_recap_explain_stop_and_cook_memory():
    spoken, screens = [], []
    recipes = [{"name": "番茄炒蛋", "needs": ["番茄", "鸡蛋"],
                "steps": ["切番茄", "炒蛋"], "mins": 10,
                "tags": [], "timers": []}]
    flow = VoiceFlow(sinks={"voice": spoken.append, "screen": screens.append},
                     recipes=recipes, available=["番茄", "鸡蛋"])
    r0 = flow.handle("今天吃什么")
    assert r0["intent"] == "cook_start" and "番茄炒蛋" in r0["voice"]
    assert flow.ledger.last()["text"] == r0["voice"]

    r1 = flow.handle("刚才说什么了")
    assert r1["intent"] == "recap" and "刚才我说的是" in r1["voice"]
    assert r0["voice"] in r1["voice"]
    assert flow.ledger.last()["text"] == r0["voice"]   # 复述不覆盖

    r2 = flow.handle("为什么推荐第一个")
    assert r2["intent"] == "explain"
    assert "推荐「番茄炒蛋」" in r2["voice"] and "食材齐全" in r2["voice"]

    n_spoken = len(spoken)
    r3 = flow.handle("别说了")
    assert r3["intent"] == "stop" and r3["voice"] == ""
    assert screens[-1] == "好，后面的先不播了。"
    assert len(spoken) == n_spoken                   # 停止不再新增播报
    assert flow.phase == "choosing"

    assert flow.handle("第一个")["intent"] == "choose"
    flow.handle("下一步")
    last_cook = flow.ledger.last()["text"]
    r4 = flow.handle("刚才说什么")
    assert "刚才我说的是" in r4["voice"] and last_cook in r4["voice"]


# ---------- 3. 板端 UI：跨模式复述 / 解释推荐 / 停止播报 ----------

def test_ui_recap_crosses_mode_and_keeps_original_memory(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"
    q = queue.Queue()
    q.put("菜谱模式")
    q.put("刚才说什么了")
    spoken = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.page == "recipe"
    assert ui.recipe_status.startswith("刚才我说的是") or "刚才我说的是" in ui.recipe_status
    assert "进入菜谱模式" in ui.recipe_status
    ev = _events(tmp_path)
    rec = [e for e in ev if e["event"] == "voice_recap"]
    assert rec and rec[0]["found"] is True and rec[0]["from_source"] == "tts"
    assert ui.dialogue_ledger.last()["text"].find("进入菜谱模式") >= 0
    assert "刚才我说的是" not in ui.dialogue_ledger.last()["text"]


def test_ui_reason_request_explains_without_changing_pool_or_dish(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    dish = {"name": "番茄炒蛋", "used": ["番茄", "鸡蛋"], "missing": [],
            "mins": 10, "steps": ["切", "炒"], "needs": ["番茄", "鸡蛋"]}
    ui.add_ingredients(["番茄", "鸡蛋"], "voice")
    ui.set_dishes([dish])
    before = (list(ui.pool.all_names()), ui.dish_idx, len(ui.dishes))
    q = queue.Queue()
    q.put("为什么推荐这个")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    after = (list(ui.pool.all_names()), ui.dish_idx, len(ui.dishes))
    assert after == before
    assert ui.recipe_status == \
        "推荐「番茄炒蛋」，用上了番茄、鸡蛋，食材齐全，约10分钟。"
    why = [e for e in _events(tmp_path) if e["event"] == "recipe_why"]
    assert why and why[0]["dish"] == "番茄炒蛋" and why[0]["idx"] == 0


def test_ui_stop_request_clears_pending_tts_and_calls_sink_stop(tmp_path):
    class StoppableSink:
        def __init__(self):
            self.spoken = []
            self.stopped = 0

        def __call__(self, msg, **kw):
            self.spoken.append(str(msg))
            return True

        def stop(self):
            self.stopped += 1

    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["鸡蛋"], [{"name": "蛋汤", "mins": 5, "needs": ["鸡蛋"],
                             "steps": ["水烧开", "淋蛋液"], "missing": []}])
    ui.cook_next()
    before_idx = ui.cook.idx
    sink = StoppableSink()
    q = queue.Queue()
    q.put("别说了")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": sink, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.recipe_status == "好，后面的先不播了。"
    assert ui.cook.idx == before_idx and not ui.cook.done
    assert sink.stopped == 1
    assert "后面的先不播了" not in "".join(sink.spoken)
    ev = [e for e in _events(tmp_path) if e["event"] == "voice_stop"]
    assert ev and ev[0]["sink_stopped"] is True


# 手势/UI 最小回归：确保新增方法没破坏正常按钮流程的入口签名
def test_ui_normal_recipe_button_still_works(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    r = ui.button_rects()
    up_pt = (r["recipe_upload_btn"][0] + 2, r["recipe_upload_btn"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    touch.events = _press(up_pt) + _press(ex_pt) + _press(ex_pt)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
    )
    assert ui.page == "recipe"