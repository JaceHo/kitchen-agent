#!/usr/bin/env python3
"""CRO v14：SOTA 交互第九轮（inside-out）——计时加时 / 闹钟响后「再等一会儿」。

第八轮让用户能暂停/恢复本步计时；但真实厨房时序里另一个高频缺口是
「到点了但还不能出锅」「这会儿还硬，再炖两分钟」：旧实现只能干等或重来。
本轮从口令解析、CookSession 内核到 VoiceFlow / 板端 UI 补齐：

1. `interaction.parse_timer_extend_request()` 识别「再等2分钟 / 再加1分钟 /
   再煮一会儿 / 两分半 / 1分30秒 / 带自然从句」；模糊时长返回 vague 交内核
   澄清，不猜默认值；一次最多 30 分钟，超长诚实拒绝；
2. `CookSession.extend_timer()` 覆盖五种时序：运行中顺延截止时刻、暂停中把
   剩余加长且保持暂停（长暂停仍提醒火候）、已响/已过点从此刻 snooze、
   未挂锚按加时秒数启动、本步无计时步骤临时创建计时（不改菜谱）；
3. 加时/ snooze 只在会话内有效：不写入快照，重新进入/切回/撤销/重挂/续做
   都按原始时长计满；多次加时累加；tick 与口播使用有效秒数；
4. 否定「不要再等2分钟 / 不要加时」= negated 且回复「计时先不动」；裸
   「暂停/继续/我回来了」保持旧语义；未开做/做好了/未/模糊/超长都诚实回应；
5. VoiceFlow / 板端 UI 输出 `timer_cmd=extend`、事件 `cook_timer_extend`、
   审计 `cook/timer_extend`，屏显与进度用加时后的剩余秒数。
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


EXTEND_DISH = {
    "name": "计时加时菜", "used": ["猪肉"], "missing": [], "mins": 8,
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
    cook = CookSession(dict(dish or EXTEND_DISH), sinks)
    cook.start(now=now)
    cook.next(now=now)
    return cook, voice, screen


def _no_timer_started(now=0.0):
    sinks, voice, screen = _sinks()
    cook = CookSession(dict(NO_TIMER_DISH), sinks)
    cook.start(now=now)
    cook.next(now=now)
    return cook, voice, screen


# ---------- 1. 口令解析：明确时长 / 中文数字 / 模糊澄清 ----------

@pytest.mark.parametrize("text,sec", [
    ("再等2分钟", 120),
    ("等2分钟", 120),
    ("再加1分钟", 60),
    ("加2分钟", 120),
    ("延长2分钟", 120),
    ("多2分钟", 120),
    ("多等2分钟", 120),
    ("再煮2分钟", 120),
    ("把计时加2分钟", 120),
    ("加时2分钟", 120),
    ("再等两分钟", 120),
    ("再等两分半", 150),
    ("再等一分半钟", 90),
    ("再等2分半", 150),
    ("再等1分30秒", 90),
    ("再等两分钟二十秒", 140),
    ("再等30秒", 30),
    ("再等半分钟", 30),
    ("再等2分钟我去接个电话", 120),
])
def test_extend_duration_phrases_parse_exact_seconds(text, sec):
    parsed = interaction.parse_timer_extend_request(text)
    assert parsed is not None
    assert parsed["kind"] == "extend" and parsed["sec"] == sec
    assert parsed["too_long"] is False
    assert interaction.is_timer_extend_request(text)
    assert cooking.parse_command(text) == ("extend_timer", sec)
    assert classify_intent(text) == "cook_cmd"


@pytest.mark.parametrize("text", [
    "再等一会儿", "等一下", "再煮一会", "加时", "延时", "延长一点",
    "再延长一点", "再加点时间", "延长点", "再多一点",
])
def test_vague_extend_duration_asks_instead_of_guessing(text):
    parsed = interaction.parse_timer_extend_request(text)
    assert parsed == {"kind": "vague"}
    assert cooking.parse_command(text) == ("extend_timer", None)
    assert classify_intent(text) == "cook_cmd"


def test_extend_too_long_is_flagged_not_clamped():
    parsed = interaction.parse_timer_extend_request("再等31分钟")
    assert parsed["kind"] == "extend" and parsed["sec"] == 1860
    assert parsed["too_long"] is True
    assert interaction.parse_timer_extend_request("再等30分钟")["too_long"] is False
    assert cooking.parse_command("再等31分钟") == ("extend_timer", 1860)


def test_extend_negation_and_old_semantics_untouched():
    for text in ("不要加时", "不要加时了", "不要再等2分钟", "不用再煮2分钟",
                 "别加时", "别延长计时"):
        assert interaction.parse_timer_extend_request(text) is None
        assert cooking.parse_command(text) == ("negated", None)
    # 裸「暂停/继续/我回来了」不被加时解析劫持
    for text in ("暂停", "继续", "我回来了", "下一步", "暂停计时", "继续计时"):
        assert not interaction.is_timer_extend_request(text)
    assert interaction.is_stop_request("暂停")
    assert interaction.is_timer_pause_request("暂停计时")
    assert interaction.is_timer_resume_request("继续计时")
    assert cooking.parse_command("继续")[0] == "next"
    # 否定回复专门说「计时先不动」
    cook, _, _ = _started(now=0.0)
    res = cook.handle("不要再等2分钟", now=10.0)
    assert "计时先不动" in res["voice"]
    assert math_close(cook.timer_view(now=10.0)["remaining"], 290.0)


# ---------- 2. 运行中加时：顺延截止时刻，不重计满 ----------

def test_running_extend_extends_deadline_and_fires_once():
    cook, voice, _ = _started(now=0.0)
    res = cook.handle("再加1分钟", now=100.0)
    assert res["timer_cmd"] == "extend" and res["ok"] is True
    assert res["timer_extended"] is True and res["timer_paused"] is False
    assert res["reason"] == "extended_running"
    assert math_close(res["remaining"], 260.0) and res["added_sec"] == 60
    assert "再加1分钟" in res["voice"] and "4分20秒" in res["voice"]
    view = cook.timer_view(now=100.0)
    assert view["state"] == "running" and math_close(view["remaining"], 260.0)
    assert cook.tick(now=359.9) == []
    fire = cook.tick(now=360.0)
    assert [x["at"] for x in fire] == [1]
    assert math_close(fire[0]["sec"], 360.0)
    assert "6分钟" in fire[0]["voice"]
    assert cook.tick(now=1000.0) == []


def test_multiple_running_extends_accumulate():
    cook, _, _ = _started(now=0.0)
    r1 = cook.handle("再等1分钟", now=50.0)
    assert math_close(r1["remaining"], 310.0)
    r2 = cook.handle("再多30秒", now=60.0)
    assert r2["reason"] == "extended_running"
    assert math_close(r2["remaining"], 330.0)  # 300 + 60 + 30 - 60
    assert cook.tick(now=389.9) == []
    assert [x["at"] for x in cook.tick(now=390.0)] == [1]
    # 状态与进度也读到加时后的有效秒数（到点前已响，可查询历史保持诚实）
    assert math_close(cook._timer_sec(cook.timers[0]), 390.0)


def test_extend_handle_debounces_same_phrase_like_asr_repeat():
    cook, _, _ = _started(now=0.0)
    r1 = cook.handle("再加1分钟", now=100.0)
    assert r1["ok"] is True
    dup = cook.handle("再加1分钟", now=100.5)
    assert dup.get("deduped") is True
    assert math_close(cook.timer_view(now=100.5)["remaining"], 259.5)
    later = cook.handle("再加1分钟", now=102.0)
    assert later["ok"] is True
    assert math_close(later["remaining"], 318.0)


# ---------- 3. 暂停中加时：冻结剩余 +N，保持暂停 ----------

def test_paused_extend_keeps_paused_and_resume_uses_extended_remaining():
    cook, _, _ = _started(now=0.0)
    cook.pause_timer(now=50.0)                  # 剩 250s
    res = cook.handle("再等30秒", now=100.0)
    assert res["reason"] == "extended_paused"
    assert res["timer_paused"] is True and res["ok"] is True
    assert math_close(res["remaining"], 280.0) and res["added_sec"] == 30
    assert "暂停中" in res["voice"] and "继续计时" in res["voice"]
    view = cook.timer_view(now=5000.0)
    assert view["state"] == "paused" and math_close(view["remaining"], 280.0)
    assert cook.tick(now=5000.0) == [] and cook.tick(now=9999.0) == []
    # 恢复时按 280s 接着走，而有效总时长 300+30=330 → 到点 = 700+280=980
    rr = cook.resume_timer(now=700.0)
    assert rr["timer_resumed"] is True
    assert math_close(rr["remaining"], 280.0)
    assert cook.tick(now=979.9) == []
    assert [x["at"] for x in cook.tick(now=980.0)] == [1]


def test_paused_extend_with_long_pause_adds_stale_reminder():
    cook, _, _ = _started(now=0.0)
    cook.pause_timer(now=50.0)
    res = cook.handle("再加1分钟", now=1000.0)   # 已暂停 950s >= 600s
    assert res["reason"] == "extended_paused"
    assert res["stale_pause"] is True
    assert "先确认食材和火候" in res["voice"]
    assert math_close(res["remaining"], 310.0)
    assert cook.timer_view(now=9999.0)["state"] == "paused"


# ---------- 4. 已响 / 已过点 / 未挂锚：snooze 从现在重新计 N 秒 ----------

def test_fired_timer_snooze_waits_again_and_voice_uses_extended_duration():
    cook, _, _ = _started(now=0.0)
    fire1 = cook.tick(now=300.0)
    assert [x["at"] for x in fire1] == [1]
    assert cook.timer_view(now=310.0)["state"] == "fired"
    res = cook.handle("再等2分钟", now=310.0)
    assert res["reason"] == "snoozed_fired" and res["ok"] is True
    assert math_close(res["remaining"], 120.0)
    assert res["voice"] == "好，再等2分钟，到点我再叫你。"
    view = cook.timer_view(now=310.0)
    assert view["state"] == "running" and math_close(view["remaining"], 120.0)
    assert cook.tick(now=429.9) == []
    fire2 = cook.tick(now=430.0)
    assert [x["at"] for x in fire2] == [1]
    assert math_close(fire2[0]["sec"], 120.0)
    assert "2分钟" in fire2[0]["voice"]
    assert cook.tick(now=1000.0) == []


def test_due_timer_not_yet_ticked_snooze_restarts_from_now():
    cook, _, _ = _started(now=0.0)
    assert cook.timer_view(now=350.0)["state"] == "due"
    res = cook.handle("再等30秒", now=350.0)
    assert res["reason"] == "snoozed_due" and res["ok"] is True
    assert "重新计时" in res["voice"]
    assert math_close(res["remaining"], 30.0)
    assert cook.tick(now=379.9) == []
    assert [x["at"] for x in cook.tick(380.0)] == [1]


def test_idle_timer_after_restore_arms_with_extend_duration():
    cook, _, _ = _started(now=0.0)
    snap = cook.to_dict()
    restored = CookSession.restore(snap, [EXTEND_DISH],
                                   {"voice": lambda m: None})
    assert restored.timer_view(now=500.0)["state"] == "idle"
    res = restored.handle("再加1分钟", now=500.0)
    assert res["reason"] == "armed_idle" and res["ok"] is True
    assert "还没开始" in res["voice"]
    view = restored.timer_view(now=500.0)
    assert view["state"] == "running" and math_close(view["remaining"], 60.0)
    assert restored.tick(now=559.9) == []
    assert [x["at"] for x in restored.tick(560.0)] == [1]


# ---------- 5. 本步没有计时：临时计时，不改菜谱、不持久化 ----------

def test_ad_hoc_timer_on_step_without_timer():
    cook, _, _ = _no_timer_started(now=0.0)
    assert cook.timer_view(now=10.0) is None
    res = cook.handle("再等2分钟", now=10.0)
    assert res["reason"] == "ad_hoc" and res["ok"] is True
    assert res["ad_hoc"] is True and res["timer_extended"] is True
    assert math_close(res["remaining"], 120.0) and res["added_sec"] == 120
    assert "临时计" in res["voice"] and "到点叫你" in res["voice"]
    view = cook.timer_view(now=10.0)
    assert view["state"] == "running" and math_close(view["remaining"], 120.0)
    assert cook.tick(now=129.9) == []
    fire = cook.tick(now=130.0)
    assert [x["at"] for x in fire] == [1]
    assert "临时加时" in fire[0]["voice"] and "2分钟" in fire[0]["voice"]
    # 不改原始菜谱/共享模板，临时计时不写进菜谱 timers
    assert NO_TIMER_DISH["timers"] == []
    assert cook.dish.get("timers", []) == []
    # 本步无计时步骤可继续加时，仍是运行中顺延
    r2 = cook.handle("再加1分钟", now=130.0)
    assert r2["ok"] is True and r2["reason"] in (
        "extended_running", "snoozed_fired")
    # 临时计时不持久化：快照恢复后当前步没有计时
    snap = cook.to_dict()
    restored = CookSession.restore(snap, [NO_TIMER_DISH],
                                   {"voice": lambda m: None})
    assert restored.timer_view(now=200.0) is None


# ---------- 6. 诚实边界：模糊 / 超长 / 未开始 / 做好了 ----------

def test_vague_extend_only_clarifies_without_touching_timer():
    cook, _, _ = _started(now=0.0)
    for i, text in enumerate(("再等一会儿", "加时")):
        res = cook.handle(text, now=50.0 + i * 5.0)
        assert res["ok"] is False and res["reason"] == "need_duration"
        assert res["timer_cmd"] == "extend"
        assert "要再等多久" in res["voice"] and "30分钟" in res["voice"]
    view = cook.timer_view(now=50.0)
    assert view["state"] == "running" and math_close(view["remaining"], 250.0)


def test_too_long_and_invalid_extend_are_rejected_honestly():
    cook, _, _ = _started(now=0.0)
    res = cook.handle("再等31分钟", now=50.0)
    assert res["ok"] is False and res["reason"] == "too_long"
    assert res["timer_extended"] is False
    assert "最多加30分钟" in res["voice"] and "分两次" in res["voice"]
    assert math_close(cook.timer_view(now=50.0)["remaining"], 250.0)
    for bad in (0, -5, "abc"):
        r = cook.extend_timer(bad, now=50.0)
        assert r["ok"] is False and r["reason"] == "invalid"


def test_not_started_and_done_extend_are_rejected():
    sinks, _, _ = _sinks()
    fresh = CookSession(dict(EXTEND_DISH), sinks)
    r0 = fresh.extend_timer(60, now=10.0)
    assert r0["ok"] is False and r0["reason"] == "not_started"
    assert "还没开始" in r0["voice"]

    cook, _, _ = _started(now=0.0)
    cook.next(now=0.0)
    cook.next(now=0.0)
    cook.next(now=0.0)          # 三步做完
    assert cook.done is True
    r1 = cook.extend_timer(60, now=50.0)
    assert r1["ok"] is False and r1["reason"] == "done"
    assert "已经做好了" in r1["voice"]
    assert "菜已经做好了" in cook.handle("再等2分钟", now=50.0)["voice"]


# ---------- 7. 系统时序清理：下一步/切步/撤销/重挂/重启不继承加时 ----------

def test_next_does_not_carry_extend_to_following_step():
    cook, _, _ = _started(now=0.0)
    cook.handle("再加1分钟", now=50.0)
    nxt = cook.next(now=100.0)
    assert nxt["voice"].startswith("第2步")
    assert "1分钟" in nxt["voice"]
    view = cook.timer_view(now=100.0)
    assert math_close(view["remaining"], 60.0)
    assert cook.tick(now=159.9) == []
    fire = cook.tick(now=160.0)
    assert [x["at"] for x in fire] == [2]
    assert math_close(fire[0]["sec"], 60.0)


def test_switch_and_undo_reenter_with_original_duration():
    cook, _, _ = _started(now=0.0)
    cook.handle("再加1分钟", now=50.0)
    cook.next(now=100.0)
    # 切回第1步重做：原始 300s，不继承上次加时
    s = cook.switch(1, now=200.0)
    assert s["voice"].startswith("第1步")
    view = cook.timer_view(now=200.0)
    assert view["state"] == "running" and math_close(view["remaining"], 300.0)
    # 撤销回第1步同样原始 300s
    cook2, _, _ = _started(now=0.0)
    cook2.handle("再加1分钟", now=50.0)
    cook2.next(now=100.0)
    u = cook2.undo(now=200.0)
    assert u.get("undo") is True and cook2.idx == 1
    v2 = cook2.timer_view(now=200.0)
    assert v2["state"] == "running" and math_close(v2["remaining"], 300.0)


def test_rearm_clears_snooze_override_and_extra():
    cook, _, _ = _started(now=0.0)
    cook.handle("再等1分钟", now=50.0)   # 有效 360s
    assert cook.tick(now=300.0) == []    # 加时后 300s 不应再响
    assert [x["at"] for x in cook.tick(now=360.0)] == [1]
    cook.handle("再等2分钟", now=400.0)  # snooze 覆盖 120s
    assert cook.timer_view(now=400.0)["state"] == "running"
    re = cook.rearm_current(now=500.0)
    assert re is not None and math_close(re["sec"], 300.0)
    view = cook.timer_view(500.0)
    assert math_close(view["remaining"], 300.0)
    assert cook.tick(now=799.9) == []
    assert [x["at"] for x in cook.tick(now=800.0)] == [1]


def test_extend_state_not_persisted_in_snapshot():
    cook, _, _ = _started(now=0.0)
    cook.handle("再加1分钟", now=50.0)
    snap = cook.to_dict()
    assert "extra_sec" not in snap and "timer_override" not in snap
    restored = CookSession.restore(snap, [EXTEND_DISH],
                                   {"voice": lambda m: None})
    assert restored.timer_view(now=500.0)["state"] == "idle"
    re = restored.rearm_current(now=500.0)
    assert re is not None and math_close(re["sec"], 300.0)
    assert math_close(restored.timer_view(now=500.0)["remaining"], 300.0)


def test_status_reports_extended_remaining():
    cook, _, _ = _started(now=0.0)
    cook.handle("再加1分钟", now=50.0)   # 有效 360，t=100 时剩 260
    st = cook.status(now=100.0)
    assert "4分20秒" in st["voice"]


# ---------- 8. VoiceFlow 编排 ----------

def _flow():
    spoken = []
    flow = VoiceFlow(
        sinks={"voice": spoken.append, "screen": lambda m: None},
        recipes=[EXTEND_DISH, NO_TIMER_DISH],
        available=["猪肉", "青菜"], top_k=3)
    return flow, spoken


def test_voiceflow_extend_idle_honest_and_cooking_running_paused_fired():
    flow, spoken = _flow()
    idle = flow.handle("再等2分钟", now=10.0)
    assert idle["intent"] == "cook_cmd" and idle.get("reason") == "not_cooking"
    assert idle.get("timer_cmd") == "extend"
    assert "没有可加时的计时" in idle["voice"]

    flow.handle("今天吃什么", now=100.0)
    ch = flow.handle("计时加时菜", now=101.0)
    assert ch["intent"] == "choose" and flow.phase == "cooking"
    flow.cook.start(now=100.0)
    flow.cook.next(now=100.0)
    r = flow.handle("再加1分钟", now=150.0)
    assert r["intent"] == "cook_cmd" and r["timer_extended"] is True
    assert r["reason"] == "extended_running"
    assert math_close(r["remaining"], 310.0)
    # 暂停中加时保持暂停
    p = flow.handle("暂停计时", now=160.0)
    assert p["timer_paused"] is True
    e = flow.handle("再等30秒", now=180.0)
    assert e["reason"] == "extended_paused" and e["timer_paused"] is True
    assert math_close(e["remaining"], 330.0)
    # 继续后到点 snooze
    r2 = flow.handle("继续计时", now=400.0)
    assert r2["timer_resumed"] is True
    # 到点
    fire_at = 400.0 + e["remaining"]
    assert flow.cook.tick(now=fire_at - 0.1) == []
    assert flow.cook.tick(now=fire_at)[0]["at"] == 1
    s = flow.handle("再等2分钟", now=fire_at + 5.0)
    assert s["intent"] == "cook_cmd" and s["timer_extended"] is True
    assert s["reason"] == "snoozed_fired"
    assert math_close(s["remaining"], 120.0)
    assert any("再等2分钟" in x for x in spoken)


def test_voiceflow_vague_negated_and_no_timer_ad_hoc():
    flow, _ = _flow()
    flow.handle("今天吃什么", now=100.0)
    flow.handle("无计时凉菜", now=101.0)
    flow.cook.start(now=100.0)
    flow.cook.next(now=100.0)
    vague = flow.handle("再等一会儿", now=110.0)
    assert vague["intent"] == "cook_cmd" and vague["reason"] == "need_duration"
    assert vague["ok"] is False and flow.cook.timer_view(now=110.0) is None
    neg = flow.handle("不要加时", now=111.0)
    assert neg["intent"] == "cook_cmd"
    assert "计时先不动" in neg["voice"]
    assert flow.cook.timer_view(now=112.0) is None
    ad = flow.handle("再等2分钟", now=120.0)
    assert ad["intent"] == "cook_cmd" and ad["reason"] == "ad_hoc"
    assert ad["ad_hoc"] is True and ad["ok"] is True
    assert flow.cook.timer_view(now=120.0)["state"] == "running"


# ---------- 9. 板端 UI：事件 / 审计 / 未开做诚实 ----------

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
    ui.set_recipe(["猪肉", "青菜"], [dict(EXTEND_DISH), dict(NO_TIMER_DISH)])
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


def test_ui_extend_not_cooking_is_honest(tmp_path):
    d = tmp_path / "idle"
    d.mkdir()
    ui = _recipe_ui(d)
    assert ui.cook is None
    _run_queue(ui, d, ["再等2分钟"])
    assert ui.cook is None
    assert "没有可加时的计时" in ui.recipe_status
    ev = _events(d)
    p = [e for e in ev if e.get("event") == "cook_timer_extend"]
    assert p and p[-1]["ok"] is False and p[-1]["reason"] == "not_cooking"


def test_ui_extend_running_paused_events_and_audit(tmp_path):
    d = tmp_path / "cook"
    d.mkdir()
    ui = _recipe_ui(d)
    _run_queue(ui, d, ["第一个", "再加1分钟", "暂停计时", "再等30秒",
                       "上次做到哪"])
    assert ui.cook is not None and ui.cook.idx == 1
    ev = _events(d)
    ext = [e for e in ev if e.get("event") == "cook_timer_extend"]
    assert len(ext) >= 2
    assert ext[0]["ok"] is True and ext[0]["reason"] == "extended_running"
    assert ext[0]["added_sec"] == 60 and ext[0]["remaining"] > 300
    assert ext[1]["ok"] is True and ext[1]["reason"] == "extended_paused"
    assert ext[1]["added_sec"] == 30
    cmd_ev = [e for e in ev if e.get("event") == "voice_cook_cmd"
              and e.get("timer_extended")]
    assert len(cmd_ev) >= 2
    audits = [a for a in ui.audit_entries
              if a.get("action") == "timer_extend"]
    assert audits
    assert any(a["meta"].get("added_sec") == 60.0
               and a["meta"].get("reason") == "extended_running"
               for a in audits)
    assert any(a["meta"].get("added_sec") == 30.0
               and a["meta"].get("reason") == "extended_paused"
               and a.get("title") == "计时加时"
               for a in audits)
    # 状态查询反映暂停中的加时剩余
    assert "本步计时已暂停" in ui.recipe_status
    assert board_ui.KitchenUI._timer_label(
        ui.cook.timer_view()).startswith("已暂停 ")


def test_ui_extend_ad_hoc_no_timer_step_event_and_audit(tmp_path):
    d = tmp_path / "adhoc"
    d.mkdir()
    ui = _recipe_ui(d)
    _run_queue(ui, d, ["无计时凉菜", "再等2分钟"])
    assert ui.cook is not None and ui.cook.idx == 1
    view = ui.cook.timer_view()
    assert view is not None and view["state"] == "running"
    ev = _events(d)
    ext = [e for e in ev if e.get("event") == "cook_timer_extend"]
    assert ext and ext[-1]["ok"] is True and ext[-1]["reason"] == "ad_hoc"
    assert ext[-1]["added_sec"] == 120
    assert board_ui.KitchenUI._timer_label(view).startswith("计时 ")
    audits = [a for a in ui.audit_entries
              if a.get("action") == "timer_extend"]
    assert audits and any(a["meta"].get("ad_hoc") is True
                          and a["meta"].get("added_sec") == 120.0
                          for a in audits)