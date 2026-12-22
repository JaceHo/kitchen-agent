#!/usr/bin/env python3
"""当前用户使用场景 · 六角度全面回归（2026-12-21，dev mode / Mac mimic）。

不是再测孤立函数，而是按「用户真实怎么用、哪里会互相打架」拆六个角度：

  A 厨房时序      做菜计时承诺必须在 UI 主循环真的 tick：到点只响一次；换菜不响旧菜
  B 用户旅程      做菜中语音切去巡检再切回菜谱：步骤/计时不丢，巡检页上也照样到点
  C 用户×系统时序  「问AI」全屏问答期间本地语音/计时器全部让路，退出后恢复并补响
  D 系统时序      巡检慢任务在后台跑时：问AI被拦、语音切页仍生效、危险告警不丢
  E 系统收尾时序  退出时尚未开始的 TTS backlog 必须丢弃；在播一条不阻塞退出
  F 用户时序      口误/ASR 噪声/否定/重复指令不跳步、不误判完成、状态自洽

全部确定性、不连模型、不依赖真板；用 fake maix 驱动 KitchenUI。
"""
from __future__ import annotations

import json
import queue
import threading
import time
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


# ---------------------------------------------------------------- fake maix
class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts = []

    def draw_rect(self, *a, **k):
        pass

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, *a, **k):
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
        return None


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
        if self.events:
            return self.events.pop(0)
        return (0, 0, False)


def _make_ui():
    disp = _Disp()
    touch = _Touch()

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


def _press(rect):
    x, y = rect[0] + 2, rect[1] + 2
    return [(x, y, True), (x, y, False)]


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


def _events(tmp_path, name="ui_events.jsonl"):
    p = tmp_path / name
    if not p.exists():
        return []
    return [json.loads(x) for x in
            p.read_text(encoding="utf-8").splitlines() if x]


DISH_A = {"name": "计时菜A", "mins": 5, "needs": ["鸡蛋"], "missing": [],
          "steps": ["下锅", "炒匀", "装盘"],
          "timers": [{"at": 1, "sec": 5, "say": "该翻面了"}]}
DISH_B = {"name": "计时菜B", "mins": 8, "needs": ["鸡蛋"], "missing": [],
          "steps": ["切菜", "下锅", "出锅"],
          "timers": [{"at": 2, "sec": 8, "say": "该收汁了"}]}


def _recipe_ready(ui, dishes=None):
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(["鸡蛋"], "camera")
    ui.set_dishes(list(dishes or [DISH_A]), "")
    ui.recipe_confirmed = True


# ══════════════════════════════════════════════════════════════════════
# A · 厨房时序：UI 主循环真的兑现计时承诺
# ══════════════════════════════════════════════════════════════════════

def test_angle_a_ui_loop_ticks_cook_timer_and_speaks_once(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken = []
    state = {"shifted": False, "fired_at": 0.0}

    def live():
        if ui.cook is not None and not state["shifted"]:
            # 模拟 10 秒已过（真实板子是墙钟自然流逝），让 5s 计时到点。
            ui.cook._t0 = time.time() - 10.0
            state["shifted"] = True
        if not state["fired_at"] and any("计时到了" in s for s in spoken):
            state["fired_at"] = time.time()
        return None

    def done():
        return bool(state["fired_at"]) and time.time() - state["fired_at"] > 0.15

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert ui.cook is not None and ui.cook._fired == {1}
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1, spoken
    assert "计时菜A" in timer_msgs[0] and "该翻面了" in timer_msgs[0]
    timer_events = [e for e in _events(tmp_path) if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1]


def test_angle_a_switching_dish_drops_old_cook_timer(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui, [DISH_A, DISH_B])
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken = []
    state = {"stage": 0, "t0": time.time(), "old_cook": None}

    def live():
        nonlocal state
        if ui.cook is not None and state["stage"] == 0:
            state["old_cook"] = ui.cook
            rect = ui.button_rects()["recipe_next_dish"]
            touch.events.extend(_press(rect))
            state["stage"] = 1
        elif state["stage"] == 1 and ui.dishes and ui.dish_idx == 1:
            # 换菜后把旧会话（已丢弃）的计时拨到过点：它绝不能再被 tick/播报
            state["old_cook"]._t0 = time.time() - 20.0
            state["stage"] = 2
        return None

    def done():
        return state["stage"] == 2 and time.time() - state["t0"] > 0.3

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert ui.dish_idx == 1 and ui.dishes[ui.dish_idx]["name"] == "计时菜B"
    assert ui.cook is None and ui.cook_step == ""
    assert state["old_cook"]._fired == set()
    assert not any("计时菜A" in s and "计时到了" in s for s in spoken), spoken
    assert not any(e["event"] == "cook_timer" for e in _events(tmp_path))


# ══════════════════════════════════════════════════════════════════════
# B · 用户旅程：做菜中语音切巡检/回菜谱，状态与计时不丢
# ══════════════════════════════════════════════════════════════════════

def test_angle_b_voice_switch_pages_mid_cook_keeps_step_and_timer(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    state = {"stage": 0, "t0": time.time(), "cook": None}

    def live():
        if state["stage"] == 0 and ui.cook is not None and ui.cook_step:
            state["cook"] = ui.cook
            q.put("开始巡检")
            state["stage"] = 1
        elif state["stage"] == 1 and ui.page == "patrol":
            # 人在巡检页时，厨房里的汤照样要计时到点
            ui.cook._t0 = time.time() - 10.0
            state["stage"] = 2
        elif (state["stage"] == 2 and ui.page == "patrol"
              and any("计时到了" in s for s in spoken)):
            q.put("菜谱模式")
            state["stage"] = 3
        elif state["stage"] == 3 and ui.page == "recipe":
            rect = ui.button_rects()["recipe_step"]
            touch.events.extend(_press(rect))
            state["stage"] = 4
        return None

    def done():
        return state["stage"] == 4 and ui.cook is not None and ui.cook_idx >= 2

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert ui.page == "recipe"
    assert ui.cook is state["cook"], "切页不能重建/丢掉做菜会话"
    assert ui.cook_idx == 2 and ui.cook_step == "炒匀"
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "计时菜A" in timer_msgs[0], spoken
    ev = _events(tmp_path)
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [m["target"] for m in modes] == ["patrol", "recipe"]
    assert any(e["event"] == "cook_timer" and e["fired"] == [1] for e in ev)


# ══════════════════════════════════════════════════════════════════════
# C · 用户×系统时序：「问AI」全屏期间让路，退出恢复并补响
# ══════════════════════════════════════════════════════════════════════

def test_angle_c_omni_pauses_voice_timer_and_restores_cooking(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken = []
    started = {}
    stopped = []
    state = {"stage": 0, "t0": time.time(), "omni_seen_at": 0.0}

    def callout(msg):
        spoken.append(msg)

    def live():
        if state["stage"] == 0 and ui.cook is not None and len(spoken) >= 2:
            # 开火口播已结束，点「问AI」
            touch.events.extend(_press(ui.button_rects()["omni_btn"]))
            state["stage"] = 1
        elif state["stage"] == 1 and ui.omni_state:
            # 全屏问答期间：推进墙钟让计时到点、并塞入本地旧语音
            if ui.cook is not None:
                ui.cook._t0 = time.time() - 20.0
            q.put("下一步")
            q.put("开始巡检")
            if not state["omni_seen_at"]:
                state["omni_seen_at"] = time.time()
            elif time.time() - state["omni_seen_at"] > 0.25:
                # 多点几次循环后结束问答
                touch.events.extend(_press(ui.button_rects()["omni_stop"]))
                state["stage"] = 2
        elif state["stage"] == 2 and not ui.omni_state:
            if any("计时到了" in s for s in spoken) and not state.get("next_sent"):
                # 退出后本地语音恢复：这句才应该被处理
                q.put("下一步")
                state["next_sent"] = True
        return None

    def start_fn(ctx):
        started.update(ctx)
        sid = 21
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "text", {"text": "先热锅再倒油。"})
        return {"ok": True, "mode": "inline", "session_id": sid}

    def stop_fn():
        stopped.append(ui.omni_state)

    def done():
        return (state.get("next_sent") and ui.cook is not None
                and ui.cook_idx >= 2 and not ui.omni_state)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=stop_fn,
        ),
    )
    assert started["page"] == "recipe" and started["dish"] == "计时菜A"
    assert started["step"] == "下锅" and started["ingredients"] == ["鸡蛋"]
    assert stopped == ["active"], stopped
    assert ui.page == "recipe", "问答中的巡检口令必须被丢弃"
    assert ui.cook is not None and ui.cook_idx == 2 and ui.cook_step == "炒匀"
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1, spoken
    ev = _events(tmp_path)
    names = [e["event"] for e in ev]
    assert "omni_start" in names and "omni_ready" in names and "omni_stop" in names
    assert not any(e["event"] == "voice_mode_switch" for e in ev), \
        "全屏问答期间不得被旧语音切页"
    cmds = [e["text"] for e in ev if e["event"] == "voice_cook_cmd"]
    assert cmds == ["下一步"], f"问答期间的「下一步」应丢弃，退出后的才生效：{cmds}"
    # 计时器在 omni 期间不能抢答；退出后补响
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1


# ══════════════════════════════════════════════════════════════════════
# D · 系统时序：巡检慢任务与用户并发操作
# ══════════════════════════════════════════════════════════════════════

def test_angle_d_slow_patrol_blocks_omni_but_voice_switch_and_alert_survive(tmp_path):
    ui, touch = _make_ui()
    ui.page = "patrol"
    ui.omni_available = True
    started = threading.Event()
    release = threading.Event()
    omni_calls = []
    voice_calls = []
    push_calls = []
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    now = time.time()
    state0 = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                          away_since=now - 120, updated_ts=now, last_risk="safe")
    q = queue.Queue()
    track = {"stage": 0, "t0": time.time(), "blocked_seen": False,
             "switch_sent": False}

    def analyze(path):
        started.set()
        release.wait(2.0)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "画面正常", "confidence": "高", "person_present": False}

    def live():
        if track["stage"] == 0 and started.is_set():
            # 巡检线程还在跑：点问AI 必须被拦
            touch.events.extend(_press(ui.button_rects()["omni_btn"]))
            track["stage"] = 1
        elif (track["stage"] == 1 and not track["blocked_seen"]
              and any(e["event"] == "omni_blocked" for e in _events(tmp_path))):
            track["blocked_seen"] = True
            # 但语音口令切菜谱仍应生效
            q.put("菜谱模式")
            track["stage"] = 2
        elif track["stage"] == 2 and ui.page == "recipe":
            # 切走后，让后台慢巡检收尾（危险仍要告警）
            release.set()
            track["stage"] = 3
        return None

    def done():
        return (time.time() - track["t0"] > 4.0 or
                (track["stage"] == 3 and ui.risk == "danger"
                 and bool(voice_calls) and time.time() - track["t0"] > 0.4))

    def omni_start(ctx):
        omni_calls.append(dict(ctx))
        return {"ok": False, "error": "不应被调用"}

    rep = board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            state=state0, mode="away",
            targets=[{"id": "stove", "label": "灶台"},
                     {"id": "person", "label": "人在场"}],
            sinks={"screen_alert": ui.alert_sink,
                   "voice_callout": voice_calls.append,
                   "push": push_calls.append,
                   "manual_confirm": ui.alert_sink,
                   "log_only": lambda m: None},
            omni_start_fn=omni_start,
        ),
    )
    assert omni_calls == [], "巡检进行中不能启动实时问答"
    assert ui.page == "recipe", "后台巡检收尾不能把用户页面抢回巡检"
    assert ui.risk == "danger" and ui.alert, (ui.risk, ui.alert)
    assert voice_calls and push_calls, "危险告警的语音/推送不能因并发操作丢失"
    assert rep.get("risk") == "danger"
    ev = _events(tmp_path)
    blocked = [e for e in ev if e["event"] == "omni_blocked"]
    assert blocked and blocked[0]["reason"] == "patrol_running"
    assert any(e["event"] == "voice_mode_switch" and e["target"] == "recipe" for e in ev)
    assert any(e["event"] == "page_view" and e["page"] == "recipe"
               and e.get("source") == "voice" for e in ev)


# ══════════════════════════════════════════════════════════════════════
# E · 系统收尾时序：退出丢弃未播 backlog，在播一条不阻塞退出
# ══════════════════════════════════════════════════════════════════════

def test_angle_e_exit_drops_pending_tts_backlog_without_blocking(tmp_path):
    ui, touch = _make_ui()
    ui.page = "recipe"
    q = queue.Queue()
    q.put("还有西红柿")
    q.put("还有鸡蛋")
    q.put("还有土豆")
    started = threading.Event()
    gate = threading.Event()
    spoken = []
    calls = []

    def callout(msg):
        calls.append("speak_start")
        spoken.append(msg)
        started.set()
        gate.wait(2.0)
        calls.append("speak_end")

    def watch_pause():
        calls.append("pause")

    def watch_resume():
        calls.append("resume")

    # 先让队列灌入（此时还没有触摸）：等第一条开始播后，退出按钮按两次
    xr = ui.button_rects()["exit"]
    ex = _press(xr)
    t0 = time.time()

    def live():
        if started.is_set() and not touch.events and len(calls) < 10:
            touch.events.extend(ex)
        return None

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: time.time() - t0 > 3.0,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            watch_pause_fn=watch_pause, watch_resume_fn=watch_resume,
        ),
    )
    returned_at = time.time()
    assert returned_at - t0 < 1.8, "在播 TTS 不能阻塞退出"
    gate.set()
    end = time.time() + 1.5
    while time.time() < end and "resume" not in calls:
        time.sleep(0.01)
    assert spoken == [spoken[0]] and len(spoken) == 1, \
        f"退出后不得继续播 backlog：{spoken}"
    assert calls[0] == "pause" and "speak_start" in calls
    assert "speak_end" in calls and calls[-1] == "resume", calls
    ev = _events(tmp_path)
    dropped = [e for e in ev if e["event"] == "voice_out_dropped"]
    assert dropped and dropped[0]["count"] >= 1, ev
    assert any(e["event"] == "exit" for e in ev)


# ══════════════════════════════════════════════════════════════════════
# F · 用户时序：口误 / ASR 噪声 / 否定 / 重复不跳步
# ══════════════════════════════════════════════════════════════════════

def test_angle_f_noise_negation_and_duplicate_do_not_skip_steps(tmp_path):
    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken = []
    q = queue.Queue()
    sent = {"done": False, "t0": time.time()}

    def live():
        if ui.cook is not None and ui.cook_step and not sent["done"]:
            for text in ("嗯啊", "先别继续", "还要多久", "重复",
                         "下一步", "下一步"):
                q.put(text)
            sent["done"] = True
        return None

    def done():
        # 等语音 worker 把关键回复播完（异步队列每条有 0.35s 尾音间隔），4s 兜底
        return (time.time() - sent["t0"] > 4.0 or
                (sent["done"] and q.empty()
                 and any("第2步" in s for s in spoken)
                 and any("重复一遍" in s for s in spoken)))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert ui.cook is not None
    assert ui.cook_idx == 2 and ui.cook_step == "炒匀", (ui.cook_idx, ui.cook_step)
    assert not ui.cook.done
    assert sum(1 for s in spoken if "第2步" in s) == 1, spoken
    assert not any("第3步" in s for s in spoken), spoken
    # P0：ambient「嗯啊」属环境噪声 → 不播报，只留 voice_ignored_noise 日志
    assert not any("没听懂" in s for s in spoken), spoken
    assert any("先不往下走" in s for s in spoken)
    assert any("重复一遍" in s for s in spoken)
    ev = _events(tmp_path)
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [c["text"] for c in cmds] == [
        "嗯啊", "先别继续", "还要多久", "重复", "下一步", "下一步"]
    dup = [c for c in cmds if c["text"] == "下一步"]
    assert dup[0]["deduped"] is False and dup[1]["deduped"] is True
    ignored = [e for e in ev if e["event"] == "voice_ignored_noise"]
    assert any(e.get("text") == "嗯啊" and e.get("source") == "ambient"
               for e in ignored), ignored