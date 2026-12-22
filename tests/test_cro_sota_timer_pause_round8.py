#!/usr/bin/env python3
"""CRO v14：SOTA 交互第八轮（inside-out）——做菜中暂停 / 恢复本步计时。

前七轮补了社交温度、对话修复、偏好与时间感知续做；但厨房里一个最常见的
用户时序缺口仍在：接电话/去拿调料时，本步倒计时继续偷跑，回来已经过点，
tick 还会按旧时钟突然响。本轮从内核到 VoiceFlow / 板端 UI 补齐：

1. `CookSession.pause_timer()` 冻结当前步剩余秒数（`timer_view` -> paused），
   `tick` 跳过暂停中的计时，状态/进度/屏显都诚实显示「已暂停」；
2. `resume_timer()` 按冻结的剩余秒数接着走（不是重新计满），暂停超过
   `TIMER_PAUSE_STALE_SEC=10分钟` 追加「先确认食材和火候」提醒；时钟回拨
   不算 stale；暂停前已到点时恢复后立刻由 tick 补响；
3. 口令只收显式带「计时/倒计时/定时」的词：裸「暂停」仍是停播，裸「继续」
   仍是下一步/续做，「我回来了」仍是安全唤醒；离开暂停步（下一步/切步/
   撤销/重挂）清理暂停，切回/重做按此刻重新计满；
4. 暂停不写入快照，重启后仍由用户确认续做并重挂当前步计时；UI 事件
   `cook_timer_pause` / `cook_timer_resume`、审计 `cook/timer_*` 与
   `_timer_label`「已暂停 m:ss」让板端可见。
"""
from __future__ import annotations

import json
import math
import queue
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, cooking, interaction  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import VoiceFlow, classify_intent  # noqa: E402


PAUSE_DISH = {
    "name": "计时暂停菜", "used": ["猪肉"], "missing": [], "mins": 8,
    "steps": ["热锅倒油", "下肉翻炒", "装盘"],
    "needs": ["猪肉"], "tags": [],
    "timers": [{"at": 1, "sec": 300}, {"at": 2, "sec": 60}],
}
NO_TIMER_DISH = {
    "name": "无计时凉菜", "used": ["青菜"], "missing": [], "mins": 30,
    "steps": ["切片", "拌料"], "needs": ["青菜"], "tags": [], "timers": [],
}


def _sinks():
    voice, screen = [], []
    return {"voice": voice.append, "screen": screen.append}, voice, screen


def math_close(a, b, tol=1e-6):
    return math.isclose(float(a), float(b), abs_tol=tol)


def _started(dish=None, now=0.0):
    sinks, voice, screen = _sinks()
    cook = CookSession(dict(dish or PAUSE_DISH), sinks)
    cook.start(now=now)
    cook.next(now=now)
    return cook, voice, screen


# ---------- 1. 口令解析边界：只抢显式「计时」，不抢旧语义 ----------

@pytest.mark.parametrize("text,act", [
    ("暂停计时", "pause_timer"),
    ("暂停一下计时", "pause_timer"),
    ("先暂停计时", "pause_timer"),
    ("先别计时", "pause_timer"),
    ("不要计时", "pause_timer"),
    ("停止计时", "pause_timer"),
    ("把计时暂停", "pause_timer"),
    ("把本步计时先暂停", "pause_timer"),
    ("计时先暂停", "pause_timer"),
    ("暂停计时，我去接电话", "pause_timer"),
    ("继续计时", "resume_timer"),
    ("恢复计时", "resume_timer"),
    ("继续本步计时", "resume_timer"),
    ("恢复本步计时", "resume_timer"),
    ("接着计时", "resume_timer"),
])
def test_timer_commands_parse_to_explicit_actions(text, act):
    assert cooking.parse_command(text) == (act, None)
    assert classify_intent(text) == "cook_cmd"


def test_bare_pause_continue_and_negation_keep_old_semantics():
    # 裸「暂停/暂停一下/暂停播报」仍是停播，不是暂停计时
    for text in ("暂停", "暂停一下", "暂停播报", "停一下"):
        assert interaction.is_stop_request(text)
        assert not interaction.is_timer_pause_request(text)
        assert cooking.parse_command(text) == ("unknown", None)
    # 裸「继续/继续做/继续下一步」仍是下一步/续做
    for text in ("继续", "继续做", "继续下一步"):
        assert not interaction.is_timer_resume_request(text)
        assert cooking.parse_command(text)[0] == "next"
    # 否定「不要暂停计时 / 别继续计时」不能被反着执行
    for text in ("不要暂停计时", "别暂停计时", "不用暂停计时",
                 "别继续计时", "不要恢复计时"):
        assert cooking.parse_command(text) == ("negated", None)
        assert not interaction.is_timer_pause_request(text)
        assert not interaction.is_timer_resume_request(text)
    # 名词误判边界：「计时暂停菜」不是口令
    assert not interaction.is_timer_pause_request("计时暂停菜")
    assert cooking.parse_command("计时暂停菜")[0] == "unknown"
    # 安全唤醒词不被劫持
    assert not interaction.is_timer_pause_request("我回来了")
    assert not interaction.is_timer_resume_request("我回来了")


# ---------- 2. 用户时序：暂停冻结剩余，tick 不偷跑 ----------

def test_pause_freezes_remaining_and_tick_stays_silent():
    cook, voice, screen = _started(now=0.0)
    assert cook.timer_view(now=50.0)["state"] == "running"
    res = cook.handle("暂停计时", now=50.0)
    assert res["timer_paused"] is True and res["ok"] is True
    assert math_close(res["remaining"], 250.0)
    assert "4分10秒" in res["voice"] and "继续计时" in res["voice"]
    assert "暂停" in screen[-1]

    view = cook.timer_view(now=50.0)
    assert view["state"] == "paused" and math_close(view["remaining"], 250.0)
    # 冻结：过很久查询仍是 250 秒，不随墙钟缩水
    later = cook.timer_view(now=9999.0)
    assert later["state"] == "paused" and math_close(later["remaining"], 250.0)
    assert later["paused_for"] == 9949.0
    # 暂停期间 tick 绝不响（即使远超原到点时间）
    assert cook.tick(now=10000.0) == []
    assert cook.tick(now=100000.0) == []
    # 状态播报诚实说明已暂停与剩余，且 stale 提示先确认食材和火候
    st = cook.status(now=10000.0)
    assert st["timer_paused"] is True
    assert "本步计时已暂停" in st["voice"]
    assert "4分10秒" in st["voice"] and "先确认食材和火候" in st["voice"]


def test_resume_continues_remaining_not_full_and_fires_once():
    cook, voice, _ = _started(now=0.0)
    cook.pause_timer(now=50.0)          # 剩 250s
    res = cook.handle("继续计时", now=1050.0)  # 暂停 1000s -> stale
    assert res["timer_resumed"] is True
    assert math_close(res["remaining"], 250.0)
    assert res["paused_for"] == 1000.0 and res["stale"] is True
    assert "4分10秒" in res["voice"] and "先确认食材和火候" in res["voice"]
    view = cook.timer_view(now=1050.0)
    assert view["state"] == "running" and math_close(view["remaining"], 250.0)
    # 不是重新计满 300s：1050+249 还没到，1050+250 才响
    assert cook.tick(now=1050.0 + 249.0) == []
    fired = cook.tick(now=1050.0 + 250.0)
    assert len(fired) == 1 and fired[0]["at"] == 1
    assert cook.tick(now=1400.0) == []
    assert cook.timer_view(now=1400.0)["state"] == "fired"


def test_stale_boundary_and_clock_rollback():
    # 599s：不提醒；600s：提醒
    cook, _, _ = _started(now=0.0)
    cook.pause_timer(now=10.0)           # 剩 290s
    r1 = cook.resume_timer(now=609.0)    # 暂停 599s
    assert r1["stale"] is False and "先确认食材和火候" not in r1["voice"]
    assert cook.tick(now=609.0 + 289.0) == []
    assert len(cook.tick(now=609.0 + 290.0)) == 1

    cook2, _, _ = _started(now=0.0)
    cook2.pause_timer(now=10.0)
    r2 = cook2.resume_timer(now=610.0)   # 暂停 600s
    assert r2["stale"] is True and "先确认食材和火候" in r2["voice"]
    # 时钟回拨（resume 时刻早于 pause 时刻）：不崩、不猜负数 stale
    cook3, _, _ = _started(now=0.0)
    cook3.pause_timer(now=100.0)
    r3 = cook3.resume_timer(now=50.0)
    assert r3["ok"] is True and r3["paused_for"] is None and r3["stale"] is False
    assert math_close(r3["remaining"], 200.0)
    assert cook3.tick(now=249.0) == []
    assert len(cook3.tick(now=250.0)) == 1


def test_resume_after_pause_at_deadline_fires_immediately():
    # 到点但 tick 尚未跑（主循环被实时问答阻塞的场景）：在到点时刻暂停，
    # 剩余冻结为 0；恢复后 tick 必须立刻补响，而不是沉默或重新计满。
    cook, _, _ = _started(now=0.0)
    rp = cook.pause_timer(now=300.0)
    assert rp["ok"] is True and rp["remaining"] == 0.0
    assert "到点" in rp["voice"]
    assert cook.tick(now=999.0) == []
    rr = cook.resume_timer(now=1000.0)
    assert rr["ok"] is True and "到点" in rr["voice"]
    fired = cook.tick(now=1000.0)
    assert len(fired) == 1 and fired[0]["at"] == 1
    assert cook.tick(now=1001.0) == []


# ---------- 3. 诚实边界、幂等与防抖 ----------

def test_pause_idempotent_and_honest_guards():
    # 未开始
    sinks, voice, _ = _sinks()
    fresh = CookSession(dict(PAUSE_DISH), sinks)
    assert fresh.pause_timer(now=1.0)["reason"] == "not_started"
    assert fresh.resume_timer(now=1.0)["reason"] in ("not_paused", "running")
    fresh.start(now=0.0)
    assert fresh.pause_timer(now=1.0)["reason"] == "not_started"

    # 当前步没计时
    cook = CookSession(dict(NO_TIMER_DISH), sinks)
    cook.start(now=0.0)
    cook.next(now=0.0)
    r = cook.pause_timer(now=5.0)
    assert r["ok"] is False and r["reason"] == "no_timer"
    assert "没有计时" in r["voice"]

    # 暂停中重复暂停：幂等、不重置剩余
    timed, _, _ = _started(now=0.0)
    timed.pause_timer(now=50.0)
    again = timed.pause_timer(now=120.0)
    assert again["ok"] is True and again["already_paused"] is True
    assert math_close(again["remaining"], 250.0)
    assert "已经暂停着" in again["voice"]

    # 正在走时「继续计时」诚实说明没有暂停，不重置计时
    running, _, _ = _started(now=0.0)
    r = running.resume_timer(now=40.0)
    assert r["ok"] is False and r["reason"] == "running"
    assert "没有暂停" in r["voice"]
    assert math_close(running.timer_view(now=40.0)["remaining"], 260.0)

    # 已响过再暂停诚实拒绝
    fired, _, _ = _started(now=0.0)
    assert len(fired.tick(now=300.0)) == 1
    rf = fired.pause_timer(now=310.0)
    assert rf["ok"] is False and rf["reason"] == "already_fired"
    assert "已经响过" in rf["voice"]

    # 已完成
    done = CookSession(dict(PAUSE_DISH), sinks)
    done.start(now=0.0)
    done.next(now=0.0)
    done.next(now=1.0)
    done.next(now=2.0)
    done.next(now=3.0)
    assert done.done
    assert done.pause_timer(now=4.0)["reason"] == "done"
    assert done.resume_timer(now=4.0)["reason"] == "done"


def test_handle_debounce_and_negation_do_not_flip_timer():
    cook, voice, _ = _started(now=0.0)
    first = cook.handle("暂停计时", now=50.0)
    assert first["timer_paused"] is True
    before = len(voice)
    dup = cook.handle("暂停计时", now=50.5)     # ASR 复读：1.2s 内去重
    assert dup.get("deduped") is True and len(voice) == before
    # 否定句不能反着暂停/恢复
    n = cook.handle("不要暂停计时", now=51.0)
    assert not n.get("timer_paused")
    assert cook.timer_view(now=60.0)["state"] == "paused"
    # 超过防抖后再喊暂停：幂等提示，不改冻结秒数
    again = cook.handle("先别计时", now=60.0)
    assert again["already_paused"] is True
    assert math_close(again["remaining"], 250.0)


# ---------- 4. 厨房时序：离开暂停步清理，切回重做重新计满 ----------

def test_next_clears_pause_and_retires_old_step_timer():
    cook, _, _ = _started(now=0.0)
    cook.pause_timer(now=50.0)
    nxt = cook.next(now=1000.0)
    assert nxt["voice"].startswith("第2步")
    assert cook.timer_view(now=1000.0)["state"] == "running"
    assert math_close(cook.timer_view(now=1000.0)["remaining"], 60.0)
    # 旧步暂停计时作废，不会在很久以后补响；当前步 60s 正常响
    fire = cook.tick(now=1060.0)
    assert [x["at"] for x in fire] == [2]
    assert cook.tick(now=2000.0) == []


def test_switch_undo_clear_pause_and_rearm_fresh():
    cook, _, _ = _started(now=0.0)
    cook.pause_timer(now=50.0)                 # 第1步暂停，剩 250s
    # 切回当前步：显式重做，重新计满 300s
    s = cook.switch(1, now=100.0)
    assert s["voice"].startswith("第1步")
    view = cook.timer_view(now=100.0)
    assert view["state"] == "running" and math_close(view["remaining"], 300.0)
    assert cook.tick(now=399.0) == []
    assert len(cook.tick(now=400.0)) == 1

    # paused -> 下一步 -> 撤销回第1步：重做第1步重新计满，旧暂停不残留
    cook2, _, _ = _started(now=0.0)
    cook2.pause_timer(now=50.0)
    cook2.next(now=100.0)
    u = cook2.undo(now=200.0)
    assert u.get("undo") is True and cook2.idx == 1
    v2 = cook2.timer_view(now=200.0)
    assert v2["state"] == "running" and math_close(v2["remaining"], 300.0)
    assert cook2.tick(now=499.0) == []
    assert len(cook2.tick(now=500.0)) == 1


def test_pause_not_persisted_restore_idle_and_rearm_clears():
    cook, _, _ = _started(now=0.0)
    cook.pause_timer(now=50.0)
    snap = cook.to_dict()
    assert "paused" not in snap and "paused_at" not in snap
    assert snap["idx"] == 1
    restored = CookSession.restore(snap, [PAUSE_DISH],
                                   {"voice": lambda m: None})
    # 重启后不猜暂停态：timer_view 为 idle，暂停口令诚实拒绝
    assert restored.timer_view(now=500.0)["state"] == "idle"
    r = restored.pause_timer(now=500.0)
    assert r["ok"] is False and r["reason"] == "idle"
    # 用户确认续做后 rearm 按此刻重新计满
    timer = restored.rearm_current(now=500.0)
    assert timer and timer["at"] == 1
    assert restored.timer_view(now=500.0)["state"] == "running"
    assert math_close(restored.timer_view(now=500.0)["remaining"], 300.0)
    assert restored.tick(now=799.0) == []
    assert len(restored.tick(now=800.0)) == 1


# ---------- 5. VoiceFlow：状态/继续/安全词/未开做 ----------

def _flow():
    spoken = []
    flow = VoiceFlow(
        sinks={"voice": spoken.append, "screen": lambda m: None},
        recipes=[PAUSE_DISH, NO_TIMER_DISH],
        available=["猪肉", "青菜"], top_k=3)
    return flow, spoken


def test_voiceflow_timer_pause_resume_status_and_safety_boundary():
    flow, spoken = _flow()
    # 未开做：诚实说明没有可暂停的计时
    idle = flow.handle("暂停计时", now=10.0)
    assert idle["intent"] == "cook_cmd" and idle.get("reason") == "not_cooking"
    assert "没有正在做的菜" in idle["voice"]

    flow.handle("今天吃什么", now=100.0)
    ch = flow.handle("计时暂停菜", now=101.0)
    assert ch["intent"] == "choose" and flow.phase == "cooking"
    # 用可注入时钟重置会话，确保时序断言确定
    flow.cook.start(now=100.0)
    flow.cook.next(now=100.0)
    r = flow.handle("暂停计时", now=150.0)
    assert r["intent"] == "cook_cmd" and r["timer_paused"] is True
    assert math_close(r["remaining"], 250.0)
    q = flow.handle("还要多久", now=210.0)
    assert q["intent"] == "cook_cmd" and q["timer_paused"] is True
    assert "本步计时已暂停" in q["voice"] and "4分10秒" in q["voice"]
    # 裸「暂停」仍是停播，不改暂停计时；「我回来了」仍是安全唤醒，不恢复计时
    stop = flow.handle("暂停", now=211.0)
    assert stop["intent"] == "stop"
    assert flow.cook.timer_view(now=212.0)["state"] == "paused"
    safe = flow.handle("我回来了", now=213.0)
    assert safe["intent"] == "safety" and safe.get("handled") is False
    assert flow.cook.timer_view(now=214.0)["state"] == "paused"
    # 说「继续计时」才恢复，且按剩余 250s 接着走；暂停超过10分钟提醒火候
    res = flow.handle("继续计时", now=1000.0)
    assert res["intent"] == "cook_cmd" and res["timer_resumed"] is True
    assert res["stale"] is True and "先确认食材和火候" in res["voice"]
    assert flow.cook.tick(now=1249.0) == []
    assert len(flow.cook.tick(now=1250.0)) == 1
    assert any("继续计时" in x for x in spoken)


# ---------- 6. 板端 UI：paused 标签、事件、审计与状态查询 ----------

class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts, self.rects, self.images = [], [], []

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
    return ui


def _recipe_ui(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["猪肉", "青菜"], [dict(PAUSE_DISH), dict(NO_TIMER_DISH)])
    assert ui.recipe_confirmed
    return ui


def _events(tmp_path):
    p = Path(tmp_path) / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()
            if x]


def _run_queue(ui, tmp_path, commands):
    q = queue.Queue()
    for cmd in commands:
        q.put(cmd)
    return board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )


def test_ui_timer_label_paused_running_and_fallbacks():
    label = board_ui.KitchenUI._timer_label
    assert label({"state": "paused", "remaining": 200.0}) == "已暂停 3:20"
    assert label({"state": "paused", "remaining": None}) == "已暂停"
    assert label({"state": "running", "remaining": 200.0}) == "计时 3:20"
    assert label({"state": "fired", "remaining": 0.0}) == "计时到点"
    assert label({"state": "idle", "remaining": None}) == "未计时"


def test_ui_timer_pause_resume_events_audit_and_status(tmp_path):
    d1 = tmp_path / "paused"
    d1.mkdir()
    ui = _recipe_ui(d1)
    _run_queue(ui, d1, ["第一个", "暂停计时", "上次做到哪"])
    assert ui.cook is not None and ui.cook.idx == 1
    view = ui.cook.timer_view()
    assert view["state"] == "paused" and view["remaining"] is not None
    assert "本步计时已暂停" in ui.recipe_status
    assert "继续计时" in ui.recipe_status
    ev = _events(d1)
    pause_ev = [e for e in ev if e.get("event") == "cook_timer_pause"]
    assert pause_ev and pause_ev[-1]["ok"] is True
    assert pause_ev[-1]["reason"] == "paused"
    assert pause_ev[-1]["remaining"] > 0
    cmd_ev = [e for e in ev if e.get("event") == "voice_cook_cmd"
              and e.get("timer_paused")]
    assert cmd_ev
    st_ev = [e for e in ev if e.get("event") == "resume_status_query"
             and e.get("cooking")]
    assert st_ev
    audits = [a for a in ui.audit_entries
              if a.get("action") == "timer_pause"]
    assert audits and audits[-1]["meta"].get("remaining", 0) > 0
    # 屏上 paused 标签（真实 KitchenUI 静态方法）
    assert board_ui.KitchenUI._timer_label(view).startswith("已暂停 ")

    # 同一会话继续：恢复计时按剩余秒数走，产生 resume 事件与审计
    _run_queue(ui, d1, ["继续计时"])
    assert ui.cook.timer_view()["state"] == "running"
    ev = _events(d1)
    resume_ev = [e for e in ev if e.get("event") == "cook_timer_resume"]
    assert resume_ev and resume_ev[-1]["ok"] is True
    assert resume_ev[-1]["reason"] == "resumed"
    assert resume_ev[-1]["remaining"] > 0
    audits = [a for a in ui.audit_entries
              if a.get("action") == "timer_resume"]
    assert audits and audits[-1]["meta"].get("remaining", 0) > 0
    # 幂等再次继续（已 running）不崩、诚实记录 ok=False
    _run_queue(ui, d1, ["继续计时"])
    ev = _events(d1)
    resume_ev = [e for e in ev if e.get("event") == "cook_timer_resume"]
    assert resume_ev[-1]["ok"] is False and resume_ev[-1]["reason"] == "running"


def test_ui_timer_command_not_cooking_is_honest(tmp_path):
    d = tmp_path / "idle"
    d.mkdir()
    ui = _recipe_ui(d)
    assert ui.cook is None
    _run_queue(ui, d, ["暂停计时"])
    assert ui.cook is None
    assert "没有正在做的菜" in ui.recipe_status
    ev = _events(d)
    p = [e for e in ev if e.get("event") == "cook_timer_pause"]
    assert p and p[-1]["ok"] is False and p[-1]["reason"] == "not_cooking"