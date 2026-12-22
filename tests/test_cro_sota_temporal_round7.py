#!/usr/bin/env python3
"""CRO v14：SOTA 交互第七轮（inside-out）——时间感知续做与「先确认」安全提示。

第六轮让续做跨重启，但用户隔夜/隔天回来时，系统若只说「上次做到第2步」，
会暗示刚刚离开。本轮从内核到 UI/VoiceFlow 补时间感知：
1. 记录 `cook_saved_at`（进度实际保存时间），只改偏好/重复保存不刷新它；
2. `resume_age()` 输出「约X分钟/小时/天前」、年龄桶与 stale（>=24h）；缺失/
   时钟回拨标 unknown 并按保守提示处理，绝不输出负数年龄；
3. 新鲜/过期/未知三种话术与烹饪页状态栏；stale 只提示「先确认食材和火候」，
   不静默过期、不阻止「继续做」，计时仍按确认时刻重挂；
4. 事件 `resume_loaded` / `resume_offer_shown` / `resume_status_query` /
   `resume_continue` 与审计 `cook/resume` 带 `stale` / `age_bucket`。
"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, continuity, cooking  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.ingredient_pool import IngredientPool  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import VoiceFlow  # noqa: E402


# ---------- UI 夹具（fake maix，走真实 KitchenUI + run_ui_loop） ----------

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


def _recipe_ui(tmp_path, dishes=None, ingredients=None):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(ingredients or ["猪肉"],
                  [dict(d) for d in (dishes or [TIMED])])
    assert ui.recipe_confirmed
    return ui


def _events(tmp_path):
    p = Path(tmp_path) / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _run_queue(ui, tmp_path, commands):
    q = queue.Queue()
    for cmd in commands:
        q.put(cmd)
    return board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )


TIMED = {"name": "计时回锅肉", "used": ["猪肉"], "missing": [],
         "mins": 10, "steps": ["备料", "下锅", "翻炒", "装盘"],
         "needs": ["猪肉"], "tags": [],
         "timers": [{"at": 2, "sec": 300}]}
SHORT = {"name": "快炒青菜", "used": ["青菜"], "missing": [],
         "mins": 5, "steps": ["洗菜", "快炒"], "needs": ["青菜"],
         "tags": [], "timers": []}
SPICY = {"name": "辣子鸡", "used": ["鸡肉"], "missing": [],
         "mins": 10, "steps": ["辣椒爆炒"], "needs": ["鸡肉"],
         "tags": ["辣"], "timers": []}


def _pool_snapshot(names=("猪肉",)):
    pool = IngredientPool()
    pool.add(list(names), "camera")
    return pool.snapshot()


def _flow(recipes=None, available=None, top_k=3, resume=None, spoken=None):
    spoken = spoken if spoken is not None else []
    flow = VoiceFlow(sinks={"voice": spoken.append, "screen": lambda m: None},
                     recipes=recipes or [TIMED, SHORT, SPICY],
                     available=available or ["猪肉", "青菜", "鸡肉"],
                     top_k=top_k, resume=resume)
    return flow, spoken


def _offer_state(saved_at=1000.0, prefs=None, pool=None):
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=900.0)
    cook.next(now=901.0)
    cook.next(now=902.0)   # 第2步，计时 300s
    return continuity.build_state(
        preferences=prefs or {"tags": ["花生"], "ingredients": ["花生"]},
        cook=cook, dish=TIMED, dishes=[TIMED, SHORT], dish_idx=0,
        pool=pool or _pool_snapshot(), ingredients=["猪肉"],
        recipe_confirmed=True, now=saved_at)


# ---------- 1. 内核：年龄桶、stale 边界、cook_saved_at ----------

def test_resume_age_buckets_and_stale_boundaries():
    state = _offer_state(saved_at=1000.0)
    assert state["cook_saved_at"] == 1000.0
    cases = [
        (0, "不到1分钟前", "just_now", False),
        (59, "不到1分钟前", "just_now", False),
        (60, "约1分钟前", "minutes", False),
        (3599, "约59分钟前", "minutes", False),
        (3600, "约1小时前", "hours", False),
        (86399, "约23小时前", "hours", False),
        (86400, "约1天前", "days", True),
        (3 * 86400 + 120, "约3天前", "days", True),
    ]
    for age, text, bucket, stale in cases:
        got = continuity.resume_age(state, now=1000.0 + age)
        assert got["known"] is True
        assert got["age_sec"] == pytest.approx(age)
        assert got["age_text"] == text
        assert got["bucket"] == bucket
        assert got["stale"] is stale


def test_cook_saved_at_not_refreshed_by_preferences_or_repeated_save(tmp_path):
    state = _offer_state(saved_at=1000.0)
    updated = continuity.with_preferences(state, {"tags": ["辣"]}, now=1000.0 + 48 * 3600)
    # 只改偏好：saved_at 变为改偏好时刻，但上次做饭进度保存时间保持原值
    assert updated["saved_at"] == 1000.0 + 48 * 3600
    assert updated["cook_saved_at"] == 1000.0
    path = tmp_path / "resume.json"
    assert continuity.save_resume(path, updated)
    loaded = continuity.load_resume(path)
    assert loaded["cook_saved_at"] == 1000.0
    assert loaded["preferences"]["tags"] == ["辣"]
    age = continuity.resume_age(loaded, now=1000.0 + 48 * 3600 + 60)
    assert age["stale"] is True and age["bucket"] == "days"
    assert age["age_sec"] == pytest.approx(48 * 3600 + 60)
    # 重复保存（偏好再改/重启落盘）也不让旧进度变新鲜
    assert continuity.save_resume(path, loaded)
    again = continuity.load_resume(path)
    assert again["cook_saved_at"] == 1000.0


def test_legacy_state_without_cook_saved_at_falls_back_and_prefs_only_zero():
    raw = _offer_state(saved_at=1000.0)
    raw.pop("cook_saved_at")
    norm = continuity.normalize_state(raw)
    assert norm["cook_saved_at"] == 1000.0
    raw_no_saved = _offer_state(saved_at=1000.0)
    raw_no_saved.pop("cook_saved_at")
    raw_no_saved.pop("saved_at")
    norm2 = continuity.normalize_state(raw_no_saved)
    assert norm2["cook_saved_at"] == 0.0
    assert continuity.resume_age(norm2, now=2000.0)["known"] is False
    prefs_only = continuity.build_state(preferences={"tags": ["辣"]}, now=1000.0)
    assert prefs_only["cook"] is None and prefs_only["cook_saved_at"] == 0.0
    withp = continuity.with_preferences(prefs_only, {"tags": ["汤"]}, now=2000.0)
    assert withp["cook"] is None and withp["cook_saved_at"] == 0.0


def test_resume_age_unknown_clock_rollback_and_dirty_are_conservative():
    state = _offer_state(saved_at=1000.0)
    for bad_now in (999.0, -5.0, float("nan"), "坏时钟"):
        got = continuity.resume_age(state, now=bad_now)
        assert got["known"] is False
        assert got["age_sec"] is None
        assert got["stale"] is True
        assert got["bucket"] == "unknown"
    assert continuity.resume_age(state)["known"] is True  # now=None 才走墙钟
    # 保存时间本身缺失/脏/未来 → unknown + 保守提示，不出现负数年龄
    for bad_ts in (0, "坏", float("inf"), 9999.0):
        dirty = dict(state)
        dirty["cook_saved_at"] = bad_ts
        dirty["saved_at"] = 0.0
        got = continuity.resume_age(dirty, now=1000.0)
        assert got["known"] is False and got["stale"] is True
        assert got["age_sec"] is None and got["bucket"] == "unknown"
    dirty = dict(state)
    dirty["cook_saved_at"] = 5000.0  # 保存时间在未来（旧时钟）
    dirty["saved_at"] = 5000.0
    got = continuity.resume_age(dirty, now=1000.0)
    assert got["known"] is False and got["stale"] is True


def test_fresh_stale_unknown_copy_and_status_line():
    state = _offer_state(saved_at=1000.0)
    fresh = continuity.resume_offer_text(state, now=1000.0 + 2 * 3600)
    assert "约2小时前" in fresh and "先确认食材和火候" not in fresh
    assert "第2/4步" in fresh and "继续做" in fresh

    stale = continuity.resume_offer_text(state, now=1000.0 + 26 * 3600)
    assert "约1天前" in stale and "先确认食材和火候" in stale
    assert "第2/4步" in stale and "继续做" in stale  # 不硬过期，仍可明确恢复

    unknown_state = dict(state)
    unknown_state["cook_saved_at"] = 5000.0  # now 在保存之前（时钟回拨）
    unknown = continuity.resume_offer_text(unknown_state, now=1000.0)
    assert "保存时间对不上" in unknown and "先确认食材和火候" in unknown

    fresh_line = continuity.resume_status_line(state, now=1000.0 + 600)
    assert "上次未完" in fresh_line and "约10分钟前" in fresh_line
    assert "继续做" in fresh_line and len(fresh_line) <= 44
    stale_line = continuity.resume_status_line(state, now=1000.0 + 26 * 3600)
    assert "先确认" in stale_line and "约1天前" in stale_line
    assert len(stale_line) <= 44
    unknown_line = continuity.resume_status_line(unknown_state, now=1000.0)
    assert "时间未知" in unknown_line and "先确认" in unknown_line

    voice = continuity.resume_voice_text(
        state, timer_note="本步计时按现在重新计5分钟。", now=1000.0 + 26 * 3600)
    assert "先确认食材和火候" in voice and "约1天前" in voice
    assert "第2/4步" in voice and "计时按现在重新计5分钟" in voice
    voice_unknown = continuity.resume_voice_text(
        unknown_state, timer_note="", now=1000.0)
    assert "保存时间对不上" in voice_unknown and "先确认食材和火候" in voice_unknown


# ---------- 2. VoiceFlow：查询/恢复带年龄、stale 可继续、不误伤旧语义 ----------

def test_voiceflow_fresh_status_and_resume_time_aware():
    saved = 1000.0
    offer = _offer_state(saved_at=saved)
    flow, _ = _flow(resume=offer)
    q = flow.handle("上次做到哪", now=saved + 600)
    assert q["intent"] == "resume_status" and q["stale"] is False
    assert q["age_bucket"] == "minutes"
    assert "约10分钟前" in q["voice"] and "先确认食材和火候" not in q["voice"]

    res = flow.handle("继续做", now=saved + 600)
    assert res["intent"] == "resume" and res["stale"] is False
    assert res["age_bucket"] == "minutes"
    assert "约10分钟前" in res["voice"]
    assert "计时按现在重新计5分钟" in res["voice"]
    assert flow.phase == "cooking" and flow.cook.idx == 2
    assert flow.cook.tick(now=saved + 600 + 299.0) == []
    assert len(flow.cook.tick(now=saved + 600 + 300.0)) == 1


def test_voiceflow_stale_resume_warns_but_still_resumes_with_timer():
    saved = 1000.0
    offer = _offer_state(saved_at=saved)
    flow, _ = _flow(resume=offer)
    now = saved + 26 * 3600
    q = flow.handle("上次做到哪", now=now)
    assert q["intent"] == "resume_status" and q["stale"] is True
    assert q["age_bucket"] == "days"
    assert "约1天前" in q["voice"] and "先确认食材和火候" in q["voice"]
    assert flow.phase == "idle" and flow.resume_offer is not None  # 查询不恢复

    res = flow.handle("继续做", now=now)
    assert res["intent"] == "resume" and res["stale"] is True
    assert res["age_bucket"] == "days"
    assert "先确认食材和火候" in res["voice"]
    assert "约1天前" in res["voice"]
    assert "计时按现在重新计5分钟" in res["voice"]
    assert flow.phase == "cooking" and flow.cook.idx == 2
    # stale 不会把计时旧锚点算进来：仍从确认时刻重新计满
    assert flow.cook.timer_view(now=now + 299.0)["state"] == "running"
    assert len(flow.cook.tick(now=now + 300.0)) == 1


def test_voiceflow_unknown_saved_at_honest_and_resumable():
    offer = _offer_state(saved_at=1000.0)
    offer["cook_saved_at"] = 0.0
    offer["saved_at"] = 0.0
    flow, _ = _flow(resume=offer)
    q = flow.handle("上次做到哪", now=2000.0)
    assert q["intent"] == "resume_status" and q["stale"] is True
    assert q["age_bucket"] == "unknown"
    assert "保存时间对不上" in q["voice"] and "先确认食材和火候" in q["voice"]
    res = flow.handle("继续做", now=2000.0)
    assert res["intent"] == "resume" and res["stale"] is True
    assert res["age_bucket"] == "unknown"
    assert "保存时间对不上" in res["voice"]
    assert flow.phase == "cooking" and flow.cook.idx == 2


# ---------- 3. 板端 UI：跨重启的 stale 事件/审计、偏好变更不改年龄 ----------

def test_ui_cross_restart_stale_offer_events_audit_and_timer(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个", "下一步"])
    resume_path = tmp_path / "resume.json"
    saved = continuity.load_resume(resume_path)
    assert saved is not None and saved["cook"]["snapshot"]["idx"] == 2
    saved["cook_saved_at"] = time.time() - 26 * 3600
    assert continuity.save_resume(resume_path, saved)
    # save_resume 刷新整体 saved_at，但不能刷新 cook_saved_at
    reloaded = continuity.load_resume(resume_path)
    assert reloaded["cook_saved_at"] == saved["cook_saved_at"]

    # 第一次重启：只问「上次做到哪」，不恢复
    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "上次做到哪"])
    assert "约1天前" in ui2.recipe_status
    assert "先确认食材和火候" in ui2.recipe_status
    assert ui2.resume_offer is not None and ui2.cook is None
    ev = _events(tmp_path)
    loaded = [e for e in ev if e.get("event") == "resume_loaded"]
    assert loaded and loaded[-1]["stale"] is True
    assert loaded[-1]["age_bucket"] == "days"
    q = [e for e in ev if e.get("event") == "resume_status_query"]
    assert q and q[-1]["cooking"] is False and q[-1]["stale"] is True
    assert q[-1]["age_bucket"] == "days"

    # 第二次重启：真的说「继续做」，stale 只提醒不阻止，计时仍按现在重挂
    ui3 = _make_ui(tmp_path)
    _run_queue(ui3, tmp_path, ["菜谱", "继续做"])
    assert ui3.cook is not None and ui3.cook.idx == 2
    assert ui3.cook.timer_view()["state"] == "running"
    ev = _events(tmp_path)
    cont = [e for e in ev if e.get("event") == "resume_continue"]
    assert cont and cont[-1]["ok"] is True
    assert cont[-1]["stale"] is True and cont[-1]["age_bucket"] == "days"
    assert cont[-1]["timer_rearmed"] is True
    audits = [a for a in ui3.audit_entries
              if a.get("action") == "resume" and "续做" in a.get("title", "")]
    assert audits
    meta = audits[-1].get("meta") or {}
    assert meta.get("stale") is True and meta.get("age_bucket") == "days"
    assert meta.get("timer_rearmed") is True


def test_ui_preference_change_keeps_cook_age_and_no_repeated_saves(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个", "下一步"])
    resume_path = tmp_path / "resume.json"
    saved = continuity.load_resume(resume_path)
    old_ts = time.time() - 30 * 3600
    saved["cook_saved_at"] = old_ts
    assert continuity.save_resume(resume_path, saved)
    before_events = len(_events(tmp_path))

    # 重启后未消费提议时改偏好：偏好写入不能把旧进度洗成「刚刚保存」
    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "我不吃辣", "上次做到哪", "上次做到哪", "上次做到哪"])
    after = continuity.load_resume(resume_path)
    assert after["preferences"]["tags"] == ["辣"]
    assert after["cook_saved_at"] == pytest.approx(old_ts, abs=0.01)
    assert after["cook"]["snapshot"]["idx"] == 2
    # 落盘只在内容变化时写（启动校验 + 偏好变化各 1 次），重复查询不刷 resume_saved
    new_events = _events(tmp_path)[before_events:]
    saved_ev = [e for e in new_events if e.get("event") == "resume_saved"]
    assert len(saved_ev) == 2
    assert "约1天前" in ui2.recipe_status
    assert "先确认食材和火候" in ui2.recipe_status


def test_ui_fresh_restart_age_fields_and_no_false_stale(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个"])
    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "继续做"])
    assert ui2.cook is not None and ui2.cook.idx == 1
    ev = _events(tmp_path)
    loaded = [e for e in ev if e.get("event") == "resume_loaded"]
    assert loaded and loaded[-1]["stale"] is False
    assert loaded[-1]["age_bucket"] in ("just_now", "minutes")
    cont = [e for e in ev if e.get("event") == "resume_continue"]
    assert cont and cont[-1]["ok"] is True and cont[-1]["stale"] is False
    assert cont[-1]["age_bucket"] in ("just_now", "minutes")


def test_ui_tab_offer_shown_includes_stale_age_bucket(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个"])
    resume_path = tmp_path / "resume.json"
    saved = continuity.load_resume(resume_path)
    saved["cook_saved_at"] = time.time() - 27 * 3600
    assert continuity.save_resume(resume_path, saved)

    ui2 = _make_ui(tmp_path)
    ui2.page = "patrol"
    tab_pt = (ui2.button_rects()["tab_recipe"][0] + 2,
              ui2.button_rects()["tab_recipe"][1] + 2)
    ui2._touch.events = [(tab_pt[0], tab_pt[1], True),
                         (tab_pt[0], tab_pt[1], False)]
    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, live_interval=0,
        need_exit=lambda: ui2.page == "recipe",
    )
    assert ui2.page == "recipe"
    assert ui2.cook is None and ui2.resume_offer is not None  # 只提示不自动开做
    assert "约1天前" in ui2.recipe_status and "先确认" in ui2.recipe_status
    ev = _events(tmp_path)
    shown = [e for e in ev if e.get("event") == "resume_offer_shown"]
    assert shown and shown[-1]["stale"] is True
    assert shown[-1]["age_bucket"] == "days" and shown[-1]["source"] == "tab"
