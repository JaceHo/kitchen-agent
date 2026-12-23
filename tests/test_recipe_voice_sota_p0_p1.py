#!/usr/bin/env python3
"""P0/P1 菜谱语音 SOTA 升级回归。

P0：环境噪声不播报（ambient 未知静默 + 日志）、步骤/菜谱时长直接回答、没听懂分级修复；
P1：当前菜谱上下文确定性问答、显式「问AI/教学模式」带菜谱上下文接入现有 Omni。
"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, cooking, omni_realtime, recipe_qa  # noqa: E402
from kitchen.cooking import CookSession, parse_command  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


# ---------------------------------------------------------------- UI 夹具
class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts = []
        self.rects = []

    def draw_rect(self, x, y, w, h, color, thickness=-1):
        if x == 0 and y == 0 and w == self.w and h == self.h:
            self.texts.clear()
            self.rects.clear()
        self.rects.append((x, y, w, h, color))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, x, y, img):
        pass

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


def _make_ui():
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


def _events(tmp_path, name="ui_events.jsonl"):
    p = tmp_path / name
    if not p.exists():
        return []
    return [json.loads(x) for x in
            p.read_text(encoding="utf-8").splitlines() if x]


DISH = {"name": "计时菜A", "mins": 5, "needs": ["鸡蛋", "番茄"],
        "missing": [], "steps": ["下锅", "炒匀", "装盘"],
        "timers": [{"at": 1, "sec": 5, "say": "该翻面了"}]}


def _recipe_ready(ui):
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(["鸡蛋"], "camera")
    ui.set_dishes([DISH], "")
    ui.recipe_confirmed = True


def _base_kwargs(tmp_path, **extra):
    kw = dict(
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        targets=[{"id": "stove", "label": "灶台"}],
        sinks={"log_only": lambda m: None},
        live_interval=0.01, live_frame_fn=lambda: None,
    )
    kw.update(extra)
    return kw


# ---------------------------------------------------------------- P0 解析/状态机

def test_parse_duration_intents_preserve_legacy_status_mapping():
    for q in ("这一步需要做多久", "这一步需要多久", "这一步还要多久",
              "这一步多久", "这步要煮几分钟", "需要做多久", "要多久",
              "煮多久", "几分钟", "还需要多久", "还要煮多久"):
        assert parse_command(q) == ("step_time", None), q
    for q in ("这道菜要做多久", "这道菜需要多长时间", "整道菜要多久",
              "总共要多久", "一共需要几分钟", "做这道菜要多久",
              "这道菜要多久才能做好"):
        assert parse_command(q) == ("recipe_time", None), q
    # 旧口径保持兼容：裸「还要多久/需要多久」仍是 status（status 内含本步计时剩余）
    assert parse_command("还要多久") == ("status", None)
    assert parse_command("需要多久") == ("status", None)
    assert parse_command("开始教学") == ("next", None)


def test_step_time_uses_timer_step_text_or_recipe_mins():
    s = CookSession({
        "name": "番茄炒蛋", "mins": 10,
        "steps": ["切番茄", "小火煮3分钟", "装盘"],
        "timers": [{"at": 1, "sec": 120, "say": "好了"}],
    }, {})
    s.start(now=1000.0)
    s.next(now=1000.0)
    out = s.handle("这一步需要做多久", now=1030.0)
    assert out.get("qa") is True and out.get("intent") == "step_time"
    assert "第1步" in out["voice"] and "2分钟" in out["voice"]
    assert "还剩约1分30秒" in out["voice"]
    # 第2步没有 timer，但步骤文本自带「3分钟」→ 直接报步骤里的时长
    s.handle("下一步", now=1040.0)
    out2 = s.handle("这一步需要多久", now=1043.0)
    assert "第2步" in out2["voice"] and "3分钟" in out2["voice"]
    # 整道菜时长直接答 mins
    out3 = s.handle("这道菜要做多久", now=1047.0)
    assert out3.get("intent") == "recipe_time"
    assert "10分钟" in out3["voice"]
    # 没开做也能答总时长并引导下一步
    s2 = CookSession({"name": "番茄炒蛋", "mins": 10,
                      "steps": ["切番茄", "炒蛋"]}, {})
    idle = s2.handle("这一步需要做多久", now=1000.0)
    assert "还没开始" in idle["voice"] and "10分钟" in idle["voice"]


def test_step_time_without_timer_or_step_text_is_honest():
    s = CookSession({"name": "清炒时蔬", "mins": 8,
                     "steps": ["洗菜", "下锅翻炒"]}, {})
    s.start(now=1000.0)
    s.next(now=1000.0)
    out = s.handle("这步要几分钟", now=1002.0)
    assert "没写单独时长" in out["voice"]
    assert "8分钟" in out["voice"]


def test_unknown_repair_is_tiered_and_resets_on_valid_command():
    spoken = []
    s = CookSession({"name": "番茄炒蛋", "mins": 10,
                     "steps": ["切番茄", "炒蛋", "装盘"]},
                    {"voice": spoken.append})
    s.start(now=1000.0)
    s.next(now=1000.0)
    r1 = s.handle("今天天气怎么样", now=1002.0)
    r2 = s.handle("今天天气怎么样", now=1005.0)
    r3 = s.handle("今天天气怎么样", now=1008.0)
    assert [r1["attempt"], r2["attempt"], r3["attempt"]] == [1, 2, 3]
    assert "没听懂" in r1["voice"] and "第1步" in r1["voice"] and "共3步" in r1["voice"]
    assert "这一步多久" in r1["voice"] and "下一步" in r1["voice"]
    assert "没听懂" in r2["voice"] and "下一步" in r2["voice"]
    assert "先不猜了" in r3["voice"]
    assert len({r1["voice"], r2["voice"], r3["voice"]}) == 3
    # 有效命令重置连续没听懂档位
    s.handle("下一步", now=1012.0)
    r4 = s.handle("今天天气怎么样", now=1015.0)
    assert r4["attempt"] == 1 and "第2步" in r4["voice"]


def test_ambient_unknown_is_silent_but_valid_commands_still_work():
    spoken = []
    s = CookSession({"name": "番茄炒蛋", "mins": 10,
                     "steps": ["切番茄", "炒蛋", "装盘"]},
                    {"voice": spoken.append})
    s.start(now=1000.0)
    s.next(now=1000.0)
    spoken.clear()
    idx_before = s.idx
    for noise in ("嗯啊", "那个", "   "):
        out = s.handle(noise, now=1002.0, allow_unknown_repair=False)
        assert out.get("ignored") is True, noise
        assert out.get("voice") == "" and out.get("screen") == ""
    assert spoken == [], f"ambient 噪声不得播报：{spoken}"
    assert s.idx == idx_before, "ambient 噪声不得推进步骤"
    # ambient 的高置信指令仍然执行并播报
    nxt = s.handle("下一步", now=1005.0, allow_unknown_repair=False)
    assert s.idx == 2 and "第2步" in nxt["voice"]
    assert spoken, "有效指令应正常播报"
    # 手动模式仍走分级修复
    manual = s.handle("今天天气怎么样", now=1008.0)
    assert manual.get("attempt") == 1 and "没听懂" in manual["voice"]


# ---------------------------------------------------------------- P1 上下文问答/显式问AI

def test_context_qa_is_grounded_and_does_not_invent_quantities():
    s = CookSession({
        "name": "番茄炒蛋", "mins": 12, "needs": ["番茄", "鸡蛋"],
        "steps": ["切番茄，加2勺生抽", "小火慢炒3分钟"],
    }, {})
    s.start(now=1000.0)
    s.next(now=1000.0)
    how = s.handle("这一步怎么做", now=1002.0)
    assert how.get("qa") is True and "切番茄" in how["voice"]
    amount = s.handle("放多少生抽", now=1005.0)
    assert amount.get("intent") == "amount" and "2勺生抽" in amount["voice"]
    heat = s.handle("火候怎么判断", now=1008.0)
    assert heat.get("intent") == "heat" and "小火慢炒3分钟" in heat["voice"]
    ing = s.handle("这道菜要什么食材", now=1011.0)
    assert ing.get("intent") == "ingredients"
    assert "番茄" in ing["voice"] and "鸡蛋" in ing["voice"]
    why = s.handle("为什么先炒蛋", now=1014.0)
    assert why.get("intent") == "why" and "菜谱只写了做法" in why["voice"]
    assert "问AI" in why["voice"]
    # 无关闲聊不冒充问答，仍走未知修复
    other = s.handle("今天天气怎么样", now=1017.0)
    assert not other.get("qa") and "没听懂" in other["voice"]
    # 菜谱没写克数时诚实说没写
    s2 = CookSession({"name": "清炒时蔬", "mins": 8, "needs": ["青菜"],
                      "steps": ["下锅翻炒"]}, {})
    s2.start(now=1000.0)
    s2.next(now=1000.0)
    lack = s2.handle("放多少盐", now=1002.0)
    assert "没写具体克数" in lack["voice"] and "青菜" in lack["voice"]


def test_explicit_ai_request_detection_does_not_hijack_start_cooking():
    for t in ("问AI", "问 AI", "问一下AI", "打开问AI", "AI问答", "教学模式",
              "进入教学模式", "实时对话", "打开实时对话", "进入实时对话",
              "实时问答", "切换到实时对话", "切换到问AI", "教我一下", "我有个问题"):
        assert recipe_qa.is_explicit_ai_request(t), t
    for t in ("开始教学", "下一步", "今天天气怎么样", "嗯啊", "换一道",
              "还要多久", "", "无问AI。", "请问AI是什么", "有用也。", "我."):
        assert not recipe_qa.is_explicit_ai_request(t), t


def test_omni_prompt_includes_full_recipe_context():
    prompt = omni_realtime.build_system_prompt({
        "page": "recipe", "dish": "番茄炒蛋", "step": "切番茄",
        "ingredients": ["番茄", "鸡蛋"],
        "steps": ["切番茄", "小火慢炒3分钟", "装盘"],
        "mins": 10, "timer": "本步计时进行中，还剩约1分30秒",
    })
    assert "整道菜约10分钟" in prompt
    assert "菜谱步骤：1.切番茄；2.小火慢炒3分钟；3.装盘" in prompt
    assert "计时状态：本步计时进行中" in prompt
    # 脏字段不炸
    dirty = omni_realtime.build_system_prompt({
        "steps": "oops", "mins": "oops", "timer": {"bad": 1}})
    assert "你是灶灵的实时语音伙伴" in dirty


# ---------------------------------------------------------------- UI 集成：噪声/手动/问答/问AI

def test_ui_ambient_noise_silent_then_manual_noise_gets_repair(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    state = {"stage": 0, "t0": time.time(), "noise_at": 0.0}
    listen_calls = []

    def listen(on_tick=None):
        listen_calls.append(1)
        if on_tick:
            on_tick("正在听…")
        return "嗯啊"

    def live():
        if state["stage"] == 0 and ui.cook is not None and ui.cook_step:
            q.put("嗯啊")
            state["stage"] = 1
            state["noise_at"] = time.time()
        elif state["stage"] == 1 and time.time() - state["noise_at"] > 0.25:
            evs = _events(tmp_path)
            if any(e["event"] == "voice_ignored_noise" and e.get("text") == "嗯啊"
                   for e in evs):
                touch.events.extend(_press(ui.button_rects()["voice_btn"]))
                state["stage"] = 2
        return None

    def done():
        evs = _events(tmp_path)
        manual_seen = any(
            e["event"] == "voice_cook_cmd" and e.get("text") == "嗯啊"
            and e.get("source") in ("voice", "voice_btn", "recipe_voice_btn")
            and not e.get("ignored")
            for e in evs)
        return (time.time() - state["t0"] > 8.0 or
                (state["stage"] == 2 and manual_seen
                 and any("没听懂" in s for s in spoken)))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q, listen_fn=listen,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    evs = _events(tmp_path)
    ambient = [e for e in evs if e["event"] == "voice_cook_cmd"
               and e.get("text") == "嗯啊" and e.get("source") == "ambient"]
    assert ambient and ambient[0].get("ignored") is True
    assert any(e["event"] == "voice_ignored_noise"
               and e.get("text") == "嗯啊" for e in evs)
    manual = [e for e in evs if e["event"] == "voice_cook_cmd"
              and e.get("text") == "嗯啊"
              and e.get("source") in ("voice", "voice_btn", "recipe_voice_btn")]
    assert manual and manual[0].get("ignored") is False
    assert listen_calls, "手动「随口说」应调用 listen_fn"
    assert any("没听懂" in s for s in spoken), spoken
    # 当前步骤未被噪声推进
    assert ui.cook_idx == 1 and ui.cook_step == "下锅"


def test_ui_ambient_noise_inside_dialog_window_is_silent_and_never_renews_window(tmp_path):
    """接力窗内环境噪声不得触发「没听懂」修复播报，也不得续开窗口（防复读/自回声循环）。"""
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    state = {"stage": 0, "t0": time.time(), "window_until": 0.0}

    def live():
        if ui.cook is None or not ui.cook_step:
            return None
        if state["stage"] == 0:
            # 先来一句有效进度查询：正常回答并打开 30s 接力窗
            q.put("现在炒的咋样了")
            state["stage"] = 1
        elif state["stage"] == 1 and float(getattr(ui, "cook_voice_until", 0.0) or 0.0) > time.time():
            state["window_until"] = float(ui.cook_voice_until)
            # 接力窗内连续三句环境闲聊/噪声：都应静默忽略
            q.put("今天天气怎么样")
            q.put("那个谁把盐递一下")
            q.put("嗯啊")
            state["stage"] = 2
        return None

    def done():
        evs = _events(tmp_path)
        ignored = [e for e in evs if e["event"] == "voice_ignored_noise"
                   and e.get("source") == "ambient"]
        return len(ignored) >= 3 or (time.time() - state["t0"] > 10.0)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    evs = _events(tmp_path)
    ignored = [e for e in evs if e["event"] == "voice_ignored_noise"
               and e.get("source") == "ambient"]
    assert len(ignored) == 3, ignored
    noise = [e for e in evs if e["event"] == "voice_cook_cmd"
             and e.get("source") == "ambient" and e.get("ignored") is True]
    assert len(noise) == 3 and all(e.get("unknown") is not True for e in noise)
    assert not any("没听懂" in s or "先不猜" in s for s in spoken), spoken
    assert ui.cook_idx == 1 and ui.cook_step == "下锅"
    # 噪声不续开窗口：截止时间仍是有效进度查询打开的那一次
    assert abs(float(ui.cook_voice_until) - state["window_until"]) < 1e-6


def test_ui_manual_unknown_repair_does_not_open_dialog_window(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken = []
    state = {"pressed": False, "t0": time.time()}

    def listen(on_tick=None):
        if on_tick:
            on_tick("正在听…")
        return "今天天气怎么样"

    def live():
        if ui.cook is not None and ui.cook_step and not state["pressed"]:
            state["pressed"] = True
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
        return None

    def done():
        return any("没听懂" in s for s in spoken) or (time.time() - state["t0"] > 8.0)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, listen_fn=listen,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert any("没听懂" in s for s in spoken), spoken
    assert float(getattr(ui, "cook_voice_until", 0.0) or 0.0) == 0.0
    evs = _events(tmp_path)
    cmd = [e for e in evs if e["event"] == "voice_cook_cmd"
           and e.get("text") == "今天天气怎么样"]
    assert cmd and cmd[0].get("unknown") is True and cmd[0].get("ignored") is False
    assert ui.cook_idx == 1 and ui.cook_step == "下锅"


def test_ui_context_qa_answers_duration_and_step_howto(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    state = {"sent": False, "t0": time.time()}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            q.put("这一步需要做多久")
            q.put("这一步怎么做")
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        evs = _events(tmp_path)
        qa = [e for e in evs if e["event"] == "voice_cook_cmd"
              and e.get("qa") is True]
        return (len(qa) >= 2
                and any("计划用时" in s for s in spoken)
                and any("现在第1步" in s for s in spoken))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    evs = _events(tmp_path)
    qa = [e for e in evs if e["event"] == "voice_cook_cmd"
          and e.get("qa") is True]
    assert [e.get("intent") for e in qa] == ["step_time", "step_howto"]
    assert any("第1步" in s and "5秒" in s for s in spoken), spoken
    assert any("现在第1步：下锅" in s for s in spoken), spoken
    assert not any("没听懂" in s for s in spoken), spoken


def test_ui_voice_ask_ai_starts_omni_with_recipe_context(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    started = []
    stopped = []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 7, "mode": "inline"}

    def stop_fn():
        stopped.append(1)

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            q.put("问AI")
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        evs = _events(tmp_path)
        return (bool(started)
                and any(e["event"] == "omni_start"
                        and e.get("trigger") == "voice" for e in evs))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=stop_fn,
        ),
    )
    assert started, "显式「问AI」必须启动 Omni"
    ctx = started[0]
    assert ctx["page"] == "recipe"
    assert ctx["dish"] == "计时菜A"
    assert ctx["step"] == "下锅"
    assert ctx["ingredients"] == ["鸡蛋"]
    assert ctx["steps"] == ["下锅", "炒匀", "装盘"]
    assert ctx["mins"] == 5
    assert "计时" in str(ctx.get("timer", ""))
    evs = _events(tmp_path)
    ai_req = [e for e in evs if e["event"] == "voice_ai_request"]
    assert ai_req and ai_req[0].get("ok") is True
    omni = [e for e in evs if e["event"] == "omni_start"]
    assert omni and omni[0].get("trigger") == "voice"
    assert not any("没听懂" in s for s in spoken), spoken

# ---------------------------------------------------------------- 板上真实噪声回归（2026-12-22）
BOARD_NOISE_CORPUS = (
    "我.", "I.", "The.", "그.", "아.", "有用也。", "无问AI。", "嗯啊",
    "我们继续吃饭吧", "顺手把下一步也做了吧",
)


def test_ambient_noise_corpus_is_silent_and_strict_commands_still_work():
    s = CookSession(DISH, {})
    s.start(now=1000.0)
    s.next(now=1001.0)
    s.next(now=1002.0)
    before = s.idx
    for i, noise in enumerate(BOARD_NOISE_CORPUS):
        out = s.handle(noise, now=1003.0 + i * 0.01,
                       allow_unknown_repair=False, strict=True)
        assert out.get("ignored") is True, (noise, out)
        assert out.get("voice") == "", (noise, out)
        assert s.idx == before, (noise, s.idx)
    out = s.handle("那就下一步吧", now=1006.0,
                   allow_unknown_repair=False, strict=True)
    assert out.get("ignored") is not True and s.idx == before + 1
    out = s.handle("灶灵，下一步", now=1009.0,
                   allow_unknown_repair=False, strict=True)
    assert out.get("ignored") is not True and s.idx == before + 1
    assert out.get("done") is True and "做好了" in out["voice"]


def test_ui_board_noise_corpus_silent_and_no_false_ai_trigger(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    started = []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 9, "mode": "inline"}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            for noise in BOARD_NOISE_CORPUS:
                q.put(noise)
            q.put("问AI")
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        evs = _events(tmp_path)
        return bool(started) and any(e["event"] == "omni_start" for e in evs)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, "最后一个显式「问AI」应启动 Omni"
    evs = _events(tmp_path)
    ignored = [e.get("text") for e in evs if e["event"] == "voice_ignored_noise"]
    for noise in BOARD_NOISE_CORPUS:
        assert noise in ignored, (noise, ignored)
    assert ui.cook_idx == 1 and ui.cook_step == "下锅", "噪声不得推进步骤"
    assert not any("没听懂" in x or "在呢" in x for x in spoken), spoken
    ai_reqs = [e for e in evs if e["event"] == "voice_ai_request"]
    assert ai_reqs and ai_reqs[0].get("text") == "问AI"
    assert not any("无问AI" in str(e.get("text", "")) for e in ai_reqs)


def test_voice_flow_ambient_unknown_is_silent():
    from kitchen import voice_flow
    spoken = []
    flow = voice_flow.VoiceFlow(
        sinks={"voice": spoken.append, "screen": lambda m: None},
        available=["鸡蛋"], recipes=cooking.load_recipes())
    out = flow.handle("嗯啊", ambient=True)
    assert out.get("ignored") is True
    assert out.get("voice") == "" and spoken == []


# ---------------------------------------------------------------- 语音/问AI IA 整合：单入口自动分流

def test_open_question_router_is_narrow_and_prompt_carries_initial_question():
    for q in ("这道菜为什么先炒鸡蛋", "放多少盐", "西红柿怎么选", "今天天气怎么样"):
        assert recipe_qa.is_open_question(q), q
    for q in ("还有西红柿吗", "无问AI。", "我.", "今天吃什么", "开始教学",
              "问AI", "下一步", "", "嗯啊"):
        assert not recipe_qa.is_open_question(q), q
    prompt = omni_realtime.build_system_prompt({
        "page": "recipe", "dish": "番茄炒蛋", "step": "下锅",
        "initial_question": "为什么先炒鸡蛋",
    })
    assert "用户刚通过语音问了：为什么先炒鸡蛋" in prompt
    assert "结合上述上下文直接回答" in prompt


def test_ui_manual_open_question_in_cooking_auto_routes_to_omni_without_repair(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken = []
    started = []
    state = {"sent": False, "t0": time.time()}

    def listen(on_tick=None):
        if on_tick:
            on_tick("正在听…")
        return "这道菜为什么先炒鸡蛋"

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 11, "mode": "inline"}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        return (bool(started)
                and any(e["event"] == "omni_start"
                        and e.get("trigger") == "voice_auto"
                        for e in _events(tmp_path)))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, listen_fn=listen,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, "手动开放式问题应自动启动 Omni"
    ctx = started[0]
    assert ctx["initial_question"] == "这道菜为什么先炒鸡蛋"
    assert ctx["dish"] == "计时菜A" and ctx["step"] == "下锅"
    assert ui.cook_idx == 1 and ui.cook_step == "下锅"
    evs = _events(tmp_path)
    ai_req = [e for e in evs if e["event"] == "voice_ai_request"]
    assert ai_req and ai_req[0].get("trigger") == "auto"
    assert ai_req[0].get("ok") is True
    assert ai_req[0].get("source") in ("voice", "voice_btn", "recipe_voice_btn")
    assert not any(e["event"] == "voice_ignored_noise" and
                   e.get("text") == "这道菜为什么先炒鸡蛋" for e in evs)
    assert not any("没听懂" in s for s in spoken), spoken


def test_ui_ambient_open_question_without_wake_never_auto_starts_omni(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    started = []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 12, "mode": "inline"}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            q.put("为什么先炒鸡蛋")
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        return any(e["event"] == "voice_ignored_noise"
                   and e.get("text") == "为什么先炒鸡蛋"
                   for e in _events(tmp_path))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert not started, "无唤醒的环境声绝不能自动拉起 Omni"
    assert ui.cook_idx == 1 and ui.cook_step == "下锅"
    assert not any("没听懂" in s for s in spoken), spoken


def test_recipe_voice_is_primary_entry_and_no_topbar_ai_button(tmp_path):
    ui, _ = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    ui.render()
    rects = ui.button_rects()
    # 顶栏单入口：只保留「语音」，「问AI」仅作为语音口令/开放问题自动升级
    assert "voice_btn" in rects and "omni_btn" not in rects
    voice = rects["voice_btn"]
    assert [color for (x, y, w, h, color) in ui._canvas.rects
            if (x, y, w, h) == voice][-1] == board_ui.CARD_LIGHT
    topbar_y = voice[1]
    assert any(t[2] == "语音" and t[1] >= topbar_y for t in ui._canvas.texts)
    assert not any(t[2] == "问AI" for t in ui._canvas.texts)


def test_ui_manual_voice_ai_aliases_start_omni_without_voice_busy(tmp_path):
    for idx, phrase in enumerate(("问AI", "实时对话", "教学模式")):
        ui, touch = _make_ui()
        _recipe_ready(ui)
        ui.omni_available = True
        touch.events = _press(ui.button_rects()["voice_btn"])
        started = []
        state = {"t0": time.time()}
        sub = tmp_path / f"alias_{idx}"
        sub.mkdir()

        def listen(on_tick=None, phrase=phrase):
            return phrase

        def start_fn(ctx, started=started):
            started.append(dict(ctx))
            return {"ok": True, "session_id": 13, "mode": "inline"}

        def done(started=started, state=state):
            return bool(started) or time.time() - state["t0"] > 8.0

        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            need_exit=done,
            **_base_kwargs(
                sub, listen_fn=listen,
                sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
                omni_start_fn=start_fn, omni_stop_fn=lambda: None,
            ),
        )
        assert started, f"手动点「语音」说「{phrase}」应启动 Omni，不得被 voice_busy 拦下"
        evs = _events(sub)
        assert not any(e["event"] == "omni_blocked" and
                       e.get("reason") == "voice_busy" for e in evs), phrase
        assert any(e["event"] == "omni_start" and e.get("trigger") == "voice"
                   for e in evs), phrase


def test_ui_ambient_ai_aliases_beat_mode_word_classification(tmp_path):
    """「教学模式」带「模式」后缀，必须优先走显式问AI口令，而不是被误判切菜谱页。"""
    for idx, phrase in enumerate(("问AI", "实时对话", "教学模式")):
        ui, _ = _make_ui()
        ui.page = "recipe"
        ui.omni_available = True
        ui.render()
        q = queue.Queue()
        q.put(phrase)
        started = []
        state = {"t0": time.time()}
        sub = tmp_path / f"ambient_alias_{idx}"
        sub.mkdir()

        def start_fn(ctx, started=started):
            started.append(dict(ctx))
            return {"ok": True, "session_id": 14, "mode": "inline"}

        def done(started=started, state=state):
            return bool(started) or time.time() - state["t0"] > 8.0

        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            need_exit=done,
            **_base_kwargs(
                sub, voice_queue=q,
                sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
                omni_start_fn=start_fn, omni_stop_fn=lambda: None,
            ),
        )
        assert started, f"语音队列「{phrase}」应直接进入 Omni"
        evs = _events(sub)
        assert not any(e["event"] == "voice_mode_switch" for e in evs), phrase
        assert any(e["event"] == "omni_start" and e.get("trigger") == "voice"
                   for e in evs), phrase
