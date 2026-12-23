#!/usr/bin/env python3
"""第十轮：烹饪模式自然语音闭环（免点按）回归。

覆盖用户场景：
- 烹饪中直接说「现在炒的咋样了」→ 本地确定性报进度/剩余时间，不误推进步骤；
- 直接说「2分钟后叫我」→ 独立提醒 + 计时 chip 指示；到点只响一次；
- 直接说「取消」→ 先取消提醒（不误删菜谱步骤计时），再取消才轮到步骤计时；
- 一次有效口语/唤醒后 30s 对话接力窗内，后续开放追问自动升级 Omni；
  窗口外纯环境声的开放问题仍严格沉默（不破坏噪声护栏）。
"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui, cooking, interaction, voice_flow  # noqa: E402
from kitchen.cooking import CookSession, parse_command  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    DISH, _base_kwargs, _events, _make_ui, _press, _recipe_ready)


def _sinks(log=None):
    log = log if log is not None else []
    return {"voice": log.append, "screen": log.append}, log


def test_natural_progress_timer_cancel_parsing_and_negation_guard():
    for q in ("现在炒的咋样了", "现在炒得怎么样了", "炒得怎么样了", "做到哪了"):
        assert parse_command(q, strict=True) == ("status", None), q
        assert interaction.is_cooking_progress_query(q)
    # 火候怎么问是菜谱问答，不抢成进度查询
    assert not interaction.is_cooking_progress_query("火候怎么样")
    assert parse_command("火候怎么样", strict=True) != ("status", None)

    for q in ("2分钟后叫我", "两分钟之后提醒我", "提醒我两分钟后",
              "2分钟后提醒我一下", "帮我定个2分钟的计时", "倒计时2分钟",
              "定时2分钟", "定个2分钟提醒"):
        assert parse_command(q, strict=True) == ("set_timer", 120), q
    assert parse_command("等会儿叫我", strict=True) == ("set_timer", None)
    req = interaction.parse_timer_set_request("40分钟后叫我")
    assert req and req["kind"] == "set" and req["too_long"] is True

    for q in ("取消计时", "取消定时", "取消提醒", "取消闹钟", "取消倒计时",
              "不用叫我", "不用提醒了", "别提醒了"):
        assert parse_command(q, strict=True) == ("cancel_timer", None), q
    # 旧契约不动：停止计时=暂停；否定加时/改口仍是否定
    assert parse_command("停止计时", strict=True) == ("pause_timer", None)
    assert parse_command("不要再等2分钟", strict=True) == ("negated", None)
    assert parse_command("取消换第三步", strict=True) == ("negated", None)
    assert parse_command("取消", strict=True) == ("negated", None)


def test_progress_query_ambient_answers_without_step_advance():
    spoken = []
    sinks, log = _sinks(spoken)
    s = CookSession(DISH, sinks)
    s.start(now=1000.0)
    s.next(now=1001.0)
    before_idx = s.idx
    out = s.handle("现在炒的咋样了", now=1002.0, strict=True,
                   allow_unknown_repair=False)
    assert not out.get("ignored")
    assert s.idx == before_idx
    assert "第1步" in out["voice"] and "下锅" in out["voice"]
    assert any("第1步" in x for x in spoken)


def test_ad_hoc_alarm_indicator_fires_once_and_cancel_is_minimal():
    spoken = []
    sinks, log = _sinks(spoken)
    s = CookSession(dict(DISH, timers=[{"at": 1, "sec": 600, "say": "该翻面了"}]),
                    sinks)  # step 1 has a 10min recipe timer
    s.start(now=1000.0)
    s.next(now=1001.0)

    # 设独立提醒：不修改菜谱步骤计时；chip 取最近一条 → 提醒
    out = s.handle("2分钟后叫我", now=1004.0, strict=True,
                   allow_unknown_repair=False)
    assert out.get("ok") is True and out.get("alarm_sec") == 120
    view = s.alarm_view(now=1004.0)
    assert view and view["state"] == "running" and view["remaining"] == 120.0
    # 无步骤计时的会话：chip 直接展示独立提醒倒计时
    s_alarm_only = CookSession(dict(DISH, timers=[]), sinks)
    s_alarm_only.start(now=1000.0)
    s_alarm_only.next(now=1001.0)
    s_alarm_only.handle("2分钟后叫我", now=1004.0, strict=True,
                        allow_unknown_repair=False)
    chip = board_ui.KitchenUI._cook_chip_view(s_alarm_only, now=1004.0)
    assert board_ui.KitchenUI._timer_label(chip) == "提醒 2:00"
    assert s.timer_view(now=1004.0) is not None  # 菜谱 5s 计时仍在

    # 进度回答同时覆盖步骤计时与独立提醒
    st = s.handle("现在炒的咋样了", now=1005.0, strict=True,
                  allow_unknown_repair=False)
    assert "本步计时" in st["voice"] and "提醒" in st["voice"]

    # 到点只响一次
    assert s.tick(now=1123.0) == []
    due = s.tick(now=1124.0)
    assert len(due) == 1 and due[0].get("kind") == "alarm"
    assert "2分钟到了" in due[0]["voice"]
    assert s.tick(now=1125.0) == []
    assert s.alarm_view(now=1125.0)["state"] == "fired"

    # 裸「取消」只取消提醒，不误删本步 5s 计时
    out = s.handle("取消", now=1200.0, strict=True,
                   allow_unknown_repair=False)
    assert out.get("ok") is True and out.get("alarm_cancelled") is True
    assert out.get("timer_cancelled") is False
    assert s.alarm_view(now=1200.0) is None
    assert s.timer_view(now=1200.0) is not None

    # 再取消才取消本步计时；第三次诚实说没有
    out = s.handle("取消计时", now=1203.0, strict=True,
                   allow_unknown_repair=False)
    assert out.get("ok") is True and out.get("timer_cancelled") is True
    assert s.timer_view(now=1203.0) is None
    out = s.handle("取消计时", now=1206.0, strict=True,
                   allow_unknown_repair=False)
    assert out.get("ok") is False and out.get("reason") == "none"


def test_vague_or_too_long_alarm_is_honestly_rejected():
    spoken = []
    sinks, log = _sinks(spoken)
    s = CookSession(DISH, sinks)
    s.start(now=1000.0)
    s.next(now=1001.0)
    out = s.handle("等会儿叫我", now=1002.0, strict=True,
                   allow_unknown_repair=False)
    assert out.get("ok") is False and out.get("reason") == "need_duration"
    assert s.alarm_view(now=1002.0) is None
    out = s.handle("40分钟后叫我", now=1003.0, strict=True,
                   allow_unknown_repair=False)
    assert out.get("ok") is False and out.get("reason") == "too_long"
    assert s.alarm_view(now=1003.0) is None


def test_voice_flow_bare_cancel_cancels_timer_instead_of_exiting_cooking():
    spoken = []
    flow = voice_flow.VoiceFlow(
        sinks={"voice": spoken.append, "screen": lambda m: None},
        available=["鸡蛋"], recipes=cooking.load_recipes())
    s = CookSession(DISH, {"voice": spoken.append, "screen": lambda m: None})
    s.start(now=1000.0)
    s.next(now=1001.0)
    s.add_alarm(120, now=1002.0)
    flow.phase = "cooking"
    flow.cook = s
    out = flow.handle("取消")
    assert out.get("timer_cmd") == "cancel" and out.get("alarm_cancelled") is True
    assert flow.cook is s, "取消提醒不应退出烹饪/丢掉当前菜"
    assert s.alarm_view() is None
    assert s.timer_view() is not None


def test_ui_ambient_progress_without_button_then_followup_auto_ai(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    started = []
    state = {"sent": False, "follow": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 31, "mode": "inline"}

    def live():
        if ui.cook is not None and ui.cook_step:
            if not state["sent"]:
                # 第一句不点语音/问AI：直接说进度查询
                q.put("现在炒的咋样了")
                state["sent"] = True
            elif (not state["follow"] and ui.cook_voice_until > 0
                  and any("第1步" in s or "下锅" in s for s in spoken)):
                # 第一句已答完且接力窗打开 → 后续开放追问自然直达
                q.put("为什么先炒鸡蛋")
                state["follow"] = True
        return None

    def done():
        if time.time() - state["t0"] > 6.0:
            return True
        return any(e["event"] == "omni_start" for e in _events(tmp_path))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, "接力窗内追问应自动升级 Omni，无需点问AI/语音"
    assert started[0].get("initial_question") == "为什么先炒鸡蛋"
    evs = _events(tmp_path)
    omni = [e for e in evs if e["event"] == "omni_start"]
    assert omni and omni[0].get("trigger") == "voice_auto"
    assert any("第1步" in s or "下锅" in s for s in spoken), spoken
    assert not any(e.get("event") == "voice_ignored_noise"
                   and e.get("text") == "现在炒的咋样了" for e in evs)
    assert ui.cook_idx == 1 and ui.cook_step == "下锅", "进度问答不得推进步骤"


def test_ui_ambient_ad_hoc_timer_set_and_cancel_no_buttons(tmp_path):
    ui, touch = _make_ui()
    dish = dict(DISH, timers=[])
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(["鸡蛋"], "camera")
    ui.set_dishes([dish], "")
    ui.recipe_confirmed = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    state = {"sent": False, "t0": time.time()}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            q.put("2分钟后叫我")
            q.put("取消")
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        evs = _events(tmp_path)
        return (any(e["event"] == "cook_timer_set" for e in evs)
                and any(e["event"] == "cook_timer_cancel" for e in evs)
                and any("2分钟" in s and ("叫你" in s or "提醒" in s)
                        for s in spoken)
                and any("提醒已取消" in s for s in spoken))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    evs = _events(tmp_path)
    sets = [e for e in evs if e["event"] == "cook_timer_set"]
    cancels = [e for e in evs if e["event"] == "cook_timer_cancel"]
    assert sets and sets[0].get("ok") is True and sets[0].get("alarm_sec") == 120
    assert cancels and cancels[0].get("ok") is True
    assert cancels[0].get("alarm_cancelled") is True
    assert cancels[0].get("timer_cancelled") is False
    assert any("2分钟" in s and ("叫你" in s or "提醒" in s) for s in spoken)
    assert any("提醒已取消" in s for s in spoken)
    assert ui.cook is not None and ui.cook.alarm_view() is None
    assert ui.cook_idx == 1