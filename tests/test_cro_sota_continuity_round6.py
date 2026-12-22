#!/usr/bin/env python3
"""CRO v13：SOTA 交互第六轮（inside-out）——跨重启续做与偏好持久化。

SOTA 语音 Agent 的连续性不止活在单次进程里：断电/重启后，偏好与「上次做到第几步」
应被记住，但绝不自动开做、不猜断电期间计时走了多久：
1. 纯内核 `continuity`：原子写/校验/损坏拒读/偏好保留；口令区分「查询 / 继续 /
   从头开始 / 丢弃续做」，保留旧「继续=下一步」与核对页移池语义；
2. `PreferenceMemory.restore` 归一恢复持久化偏好，坏字段不污染记忆；
3. `CookSession.rearm_current` 在用户确认续做时把当前步未响计时从「现在」计满，
   已响过不重复响；
4. VoiceFlow 与板端 UI 共用同一内核：启动只形成续做提议并提示，用户说「继续做」
   才恢复；做菜中「继续做」仍前进一步；「不继续了」不静默中断做菜也不误删偏好。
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

from kitchen import board_ui, continuity, cooking, interaction  # noqa: E402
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


def _recipe_ui(tmp_path, dishes=None, ingredients=None):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(ingredients or ["猪肉"],
                  [dict(d) for d in (dishes or [TIMED])])
    assert ui.recipe_confirmed
    return ui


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


# ---------- 1. 内核：持久化、校验、偏好保留 ----------

def test_preference_memory_restore_normalizes_and_ignores_dirty():
    mem = interaction.PreferenceMemory()
    mem.restore({"tags": ["辣", "辣", None, 3, "汤"],
                 "ingredients": ["花生", "花生", "", 5, "虾"]})
    snap = mem.snapshot()
    assert snap["tags"] == ["汤", "辣"]
    assert snap["ingredients"] == ["花生", "虾"]
    mem.restore("坏快照")
    assert mem.snapshot() == {"tags": [], "ingredients": []}
    mem.restore({"tags": "辣", "ingredients": {"x": 1}})
    assert mem.snapshot() == {"tags": [], "ingredients": []}


def test_build_state_and_roundtrip_atomic(tmp_path):
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=100.0)
    cook.next(now=101.0)
    cook.next(now=102.0)
    state = continuity.build_state(
        preferences={"tags": ["辣"], "ingredients": ["花生"]},
        cook=cook, dish=TIMED, dishes=[TIMED, SHORT], dish_idx=0,
        pool=_pool_snapshot(), ingredients=["猪肉"], recipe_confirmed=True)
    path = tmp_path / "resume.json"
    assert continuity.save_resume(path, state) is True
    assert not list(tmp_path.glob("resume.json.tmp.*"))
    loaded = continuity.load_resume(path)
    assert loaded is not None
    assert loaded["preferences"] == {"tags": ["辣"], "ingredients": ["花生"]}
    assert loaded["cook"]["snapshot"]["name"] == "计时回锅肉"
    assert loaded["cook"]["snapshot"]["idx"] == 2
    assert loaded["cook"]["dishes"][0]["name"] == "计时回锅肉"
    assert loaded["cook"]["pool"]["active"] == ["猪肉"]


def test_load_resume_rejects_bad_version_json_missing_dish_and_oversize(tmp_path):
    assert continuity.load_resume(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{半写", encoding="utf-8")
    assert continuity.load_resume(bad) is None
    bad.write_text('{"version": 99, "preferences": {"tags": ["辣"]}}',
                   encoding="utf-8")
    assert continuity.load_resume(bad) is None
    # 菜谱名对不上 → cook 部分丢弃，但偏好仍保留
    half = tmp_path / "half.json"
    half.write_text(json.dumps({
        "version": 1, "preferences": {"tags": ["汤"], "ingredients": []},
        "cook": {"snapshot": {"name": "不存在的菜", "idx": 2, "done": False},
                 "dishes": [TIMED], "dish_idx": 0, "pool": {},
                 "ingredients": [], "recipe_confirmed": True}}),
        encoding="utf-8")
    got = continuity.load_resume(half)
    assert got["preferences"]["tags"] == ["汤"]
    assert got["cook"] is None
    big = tmp_path / "big.json"
    big.write_text(" " * (continuity.MAX_RESUME_BYTES + 10), encoding="utf-8")
    assert continuity.load_resume(big) is None


def test_build_state_drops_done_or_idx0_cook_but_keeps_preferences():
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=100.0)
    s0 = continuity.build_state(preferences={"tags": ["辣"]}, cook=cook,
                                dish=TIMED, dishes=[TIMED], dish_idx=0)
    assert s0["cook"] is None and s0["preferences"]["tags"] == ["辣"]
    cook2 = CookSession(dict(SHORT), {"voice": lambda m: None})
    cook2.start(now=100.0); cook2.next(now=101.0); cook2.next(now=102.0); cook2.next(now=103.0)
    assert cook2.done
    s1 = continuity.build_state(preferences={"tags": ["辣"]}, cook=cook2,
                                dish=SHORT, dishes=[SHORT], dish_idx=0)
    assert s1["cook"] is None and s1["preferences"]["tags"] == ["辣"]


def test_save_resume_never_raises_on_unwritable_path(tmp_path):
    state = continuity.build_state(preferences={"tags": ["辣"]})
    assert continuity.save_resume(tmp_path, state) is False  # 目录不可当文件替换
    assert continuity.save_resume("", state) is False


def test_with_preferences_keeps_unconsumed_offer(tmp_path):
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=100.0); cook.next(now=101.0)
    state = continuity.build_state(preferences={"tags": []}, cook=cook,
                                   dish=TIMED, dishes=[TIMED], dish_idx=0,
                                   pool=_pool_snapshot())
    updated = continuity.with_preferences(state, {"tags": ["辣"]})
    assert updated["cook"]["snapshot"]["idx"] == 1
    assert updated["preferences"]["tags"] == ["辣"]
    path = tmp_path / "resume.json"
    assert continuity.save_resume(path, updated)
    got = continuity.load_resume(path)
    assert got["cook"]["snapshot"]["idx"] == 1
    assert got["preferences"]["tags"] == ["辣"]


# ---------- 2. 口令识别：不抢旧语义、区分四种动作 ----------

@pytest.mark.parametrize("text", [
    "上次做到哪", "上次做到哪了", "上次做到哪一步", "上次做的什么菜",
    "刚才做到哪", "上次是哪道菜",
])
def test_resume_status_query_detection(text):
    assert continuity.is_resume_status_query(text)
    assert not continuity.is_resume_request(text)
    assert not continuity.is_restart_request(text)


@pytest.mark.parametrize("text", [
    "继续做", "继续刚才的", "接着做", "接着刚才", "继续上次", "继续上次的",
    "接着来", "继续做吧",
])
def test_resume_request_detection(text):
    assert continuity.is_resume_request(text)


@pytest.mark.parametrize("text", [
    "继续", "继续吧", "接着", "继续下一步",
])
def test_bare_continue_keeps_old_next_semantics(text):
    assert not continuity.is_resume_request(text)


@pytest.mark.parametrize("text", [
    "从头开始", "重新开始", "重新做", "重来", "从第一步开始",
    "重新做一遍", "再做一遍", "重做这道",
])
def test_restart_request_detection(text):
    assert continuity.is_restart_request(text)


@pytest.mark.parametrize("text", [
    "不继续了", "不用继续了", "别继续了", "不接着做了", "别续做了", "不要继续做",
    "清掉上次的", "不要上次的", "上次那道不要了", "上次先不做了",
])
def test_dismiss_request_detection(text):
    assert continuity.is_resume_dismiss_request(text)


@pytest.mark.parametrize("text", [
    "先别继续", "结束菜谱模式", "换一道",
    "不做上次的菜", "重新选",
])
def test_other_intents_not_stolen_by_continuity(text):
    assert not continuity.is_resume_request(text)
    assert not continuity.is_restart_request(text)
    assert not continuity.is_resume_dismiss_request(text)


# ---------- 3. 系统时序：恢复后计时按「现在」重挂 ----------

def test_restore_and_rearm_current_timer_starts_from_resume_moment():
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=100.0)
    cook.next(now=101.0)   # 第1步
    cook.next(now=102.0)   # 第2步：计时 300s 从 102 起
    snap = cook.to_dict()
    restored = CookSession.restore(snap, [TIMED], {"voice": lambda m: None})
    # 未重新确认前，计时是 idle（不猜断电期间流逝）
    assert restored.timer_view(now=5000.0)["state"] == "idle"
    assert restored.tick(now=5000.0) == []

    timer = restored.rearm_current(now=5000.0)
    assert timer and timer["sec"] == 300 and timer["rearmed"] is True
    view = restored.timer_view(now=5299.0)
    assert view["state"] == "running"
    assert restored.tick(now=5299.0) == []
    fired = restored.tick(now=5300.0)
    assert len(fired) == 1 and "计时" in fired[0]["voice"]
    # 幂等：不会重复响
    assert restored.tick(now=5400.0) == []
    # 已响过再 rearm 不重新挂
    assert restored.rearm_current(now=6000.0) is None
    assert restored.timer_view(now=6000.0)["state"] == "fired"


def test_rearm_preserves_fired_and_no_timer_is_noop():
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=100.0); cook.next(now=101.0); cook.next(now=102.0)
    cook.tick(now=402.0)
    snap = cook.to_dict()
    restored = CookSession.restore(snap, [TIMED], {"voice": lambda m: None})
    assert restored.rearm_current(now=900.0) is None
    assert restored.tick(now=1300.0) == []
    plain = CookSession(dict(SHORT), {"voice": lambda m: None})
    plain.start(now=100.0); plain.next(now=101.0)
    assert plain.rearm_current(now=200.0) is None


# ---------- 4. VoiceFlow：恢复、偏好、计时、重来/丢弃、旧语义 ----------

def _offer_for_timed():
    cook = CookSession(dict(TIMED), {"voice": lambda m: None})
    cook.start(now=100.0); cook.next(now=101.0); cook.next(now=102.0)
    return continuity.build_state(
        preferences={"tags": ["花生"], "ingredients": ["花生"]},
        cook=cook, dish=TIMED, dishes=[TIMED, SHORT], dish_idx=0,
        pool=_pool_snapshot(), ingredients=["猪肉"], recipe_confirmed=True)


def test_voiceflow_loads_offer_prefs_and_restores_with_fresh_timer():
    offer = _offer_for_timed()
    flow, spoken = _flow(resume=offer)
    assert flow.preferences.snapshot()["ingredients"] == ["花生"]
    assert flow.resume_offer is not None
    assert flow.phase == "idle"

    q = flow.handle("上次做到哪", now=200.0)
    assert q["intent"] == "resume_status"
    assert "第2/4步" in q["voice"] and "下锅" in q["voice"]
    assert flow.phase == "idle" and flow.resume_offer is not None  # 查询不恢复

    res = flow.handle("继续做", now=200.0)
    assert res["intent"] == "resume"
    assert res["idx"] == 2 and res["total"] == 4
    assert res["timer_rearmed"] is True
    assert "计时按现在重新计5分钟" in res["voice"]
    assert flow.phase == "cooking" and flow.cook.idx == 2
    assert [d["name"] for d in flow.dishes] == ["计时回锅肉", "快炒青菜"]
    assert flow.available == ["猪肉"]

    assert flow.cook.tick(now=499.0) == []
    fired = flow.cook.tick(now=500.0)
    assert len(fired) == 1

    nxt = flow.handle("下一步", now=501.0)
    assert nxt["intent"] == "cook_cmd" and flow.cook.idx == 3


def test_voiceflow_restart_from_offer_resets_to_step1_and_fresh_timer():
    flow, _ = _flow(resume=_offer_for_timed())
    res = flow.handle("从头开始", now=300.0)
    assert res["intent"] == "resume_restart"
    assert flow.phase == "cooking" and flow.cook is not None
    assert flow.cook.idx == 1
    assert flow.cook.timer_view(now=300.0) is None
    nxt = flow.handle("下一步", now=310.0)
    assert nxt["intent"] == "cook_cmd" and flow.cook.idx == 2
    assert flow.cook.timer_view(now=310.0)["state"] == "running"
    assert flow.cook.tick(now=310.0 + 300.0)
    assert flow.cook.tick(now=310.0 + 301.0) == []


def test_voiceflow_dismiss_keeps_preferences_and_honest_when_no_offer():
    flow, _ = _flow(resume=_offer_for_timed())
    res = flow.handle("不继续了", now=400.0)
    assert res["intent"] == "resume_dismiss"
    assert flow.resume_offer is None and flow.phase == "idle"
    assert flow.preferences.snapshot()["ingredients"] == ["花生"]
    again = flow.handle("继续做", now=401.0)
    assert again["intent"] == "resume" and "没有上次" in again["voice"]
    rst = flow.handle("从头开始", now=402.0)
    assert rst["intent"] == "resume_restart" and "没有可重来" in rst["voice"]


def test_voiceflow_resume_offer_conflict_with_preference_warns():
    cook = CookSession(dict(SPICY), {"voice": lambda m: None})
    cook.start(now=100.0); cook.next(now=101.0)
    offer = continuity.build_state(
        preferences={"tags": [], "ingredients": []}, cook=cook,
        dish=SPICY, dishes=[SPICY], dish_idx=0, pool=_pool_snapshot(("鸡肉",)))
    flow, _ = _flow(resume=offer, recipes=[SPICY], available=["鸡肉"])
    flow.handle("我不吃辣", now=110.0)
    res = flow.handle("继续做", now=120.0)
    assert res["intent"] == "resume" and res["conflict"] == ["辣"]
    assert "正在做的这道含辣" in res["voice"]
    assert flow.phase == "cooking" and flow.cook.dish["name"] == "辣子鸡"


def test_voiceflow_active_continue_keeps_old_next_and_other_resume_does_not_jump():
    flow, _ = _flow()
    flow.handle("今天吃什么", now=100.0)
    ch = flow.handle("计时回锅肉", now=101.0)
    assert ch["intent"] == "choose" and flow.phase == "cooking"
    flow.handle("下一步", now=102.0)
    assert flow.cook.idx == 1

    # 活跃做菜时「继续做」保留旧语义 = 下一步（不跳回旧快照、不报错）
    nxt = flow.handle("继续做", now=110.0)
    assert nxt["intent"] == "cook_cmd" and flow.cook.idx == 2
    # 「继续刚才的」是恢复请求：活跃做菜只报当前步，不前进也不重置
    info = flow.handle("继续刚才的", now=111.0)
    assert info["intent"] == "resume" and flow.cook.idx == 2
    assert "正在做「计时回锅肉」第2/4步" in info["voice"]
    # 活跃做菜时「不继续了」不静默退出/丢进度
    dis = flow.handle("不继续了", now=112.0)
    assert dis["intent"] == "resume" and flow.phase == "cooking"
    assert flow.cook is not None and flow.cook.idx == 2
    # 活跃做菜时「从头开始」显式重来
    rst = flow.handle("从头开始", now=113.0)
    assert rst["intent"] == "resume_restart" and flow.cook.idx == 1


# ---------- 5. 板端 UI：跨进程模拟重启 ----------

def test_ui_persists_preferences_without_cook_across_restart(tmp_path):
    ui1 = _recipe_ui(tmp_path, dishes=[SHORT], ingredients=["青菜"])
    _run_queue(ui1, tmp_path, ["我不吃辣"])
    resume_path = tmp_path / "resume.json"
    saved = continuity.load_resume(resume_path)
    assert saved is not None and saved["cook"] is None
    assert saved["preferences"]["tags"] == ["辣"]

    # 模拟重启：全新 UI 实例，同一 log 目录即默认 resume.json
    ui2 = _recipe_ui(tmp_path, dishes=[SHORT], ingredients=["青菜"])
    _run_queue(ui2, tmp_path, ["我忌口什么"])
    assert ui2.preferences.snapshot()["tags"] == ["辣"]
    ev = _events(tmp_path)
    assert any(e.get("event") == "resume_loaded"
               and e.get("has_cook") is False
               and e.get("preferences") == 1 for e in ev)
    pref = [e for e in ev if e.get("event") == "voice_preference"]
    assert pref and pref[-1]["action"] == "query"
    assert "辣" in pref[-1].get("avoid_tags", ["辣"]) or ui2.preferences.snapshot()["tags"] == ["辣"]


def test_ui_cross_restart_continue_restores_step_rearms_timer(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个", "下一步"])
    assert ui1.cook is not None and ui1.cook.idx == 2
    saved = continuity.load_resume(tmp_path / "resume.json")
    assert saved["cook"]["snapshot"]["idx"] == 2
    assert saved["cook"]["dishes"][0]["name"] == "计时回锅肉"

    # 重启：新 UI 默认 page=patrol（未设 recipe），先通过语音「菜谱」进入
    ui2 = _make_ui(tmp_path)
    assert ui2.page == "patrol"
    _run_queue(ui2, tmp_path, ["菜谱", "继续做", "下一步"])
    assert ui2.page == "recipe"
    assert ui2.resume_offer is None
    assert ui2.cook is not None and ui2.cook.idx == 3
    assert ui2.cook_total == 4
    assert ui2.recipe_status == "计时回锅肉 · 第3/4步"
    ev = _events(tmp_path)
    cont = [e for e in ev if e.get("event") == "resume_continue" and e.get("ok")]
    assert cont and cont[0]["idx"] == 2 and cont[0]["total"] == 4
    assert cont[0]["timer_rearmed"] is True and cont[0]["conflict"] == []
    assert any(e.get("event") == "resume_loaded"
               and e.get("has_cook") is True and e.get("idx") == 2
               and e.get("total") == 4 for e in ev)
    assert any(a.get("action") == "resume" and "续做" in a.get("title", "")
               for a in ui2.audit_entries)
    # 重启后的新状态已落盘（下一步推进到 3）
    again = continuity.load_resume(tmp_path / "resume.json")
    assert again["cook"]["snapshot"]["idx"] == 3


def test_ui_restart_offer_survives_preference_change_while_offer_pending(tmp_path):
    ui1 = _recipe_ui(tmp_path, dishes=[SPICY, SHORT], ingredients=["鸡肉", "青菜"])
    _run_queue(ui1, tmp_path, ["辣子鸡"])
    assert ui1.cook is not None and ui1.cook.dish["name"] == "辣子鸡"
    assert continuity.load_resume(tmp_path / "resume.json")["cook"] is not None

    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "我不吃辣", "继续做"])
    assert ui2.preferences.snapshot()["tags"] == ["辣"]
    assert ui2.cook is not None and ui2.cook.dish["name"] == "辣子鸡"
    ev = _events(tmp_path)
    cont = [e for e in ev if e.get("event") == "resume_continue"]
    assert cont and cont[-1]["ok"] is True and cont[-1]["conflict"] == ["辣"]
    # 续做后落盘仍保留新偏好 + 做菜快照
    saved = continuity.load_resume(tmp_path / "resume.json")
    assert saved["preferences"]["tags"] == ["辣"]
    assert saved["cook"]["snapshot"]["name"] == "辣子鸡"


def test_ui_dismiss_offer_clears_cook_but_keeps_preferences(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个", "我不吃辣"])
    assert continuity.load_resume(tmp_path / "resume.json")["preferences"]["tags"] == ["辣"]
    assert continuity.load_resume(tmp_path / "resume.json")["cook"] is not None

    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "不继续了"])
    assert ui2.resume_offer is None and ui2.cook is None
    saved = continuity.load_resume(tmp_path / "resume.json")
    assert saved is not None
    assert saved["cook"] is None
    assert saved["preferences"]["tags"] == ["辣"]
    ev = _events(tmp_path)
    assert any(e.get("event") == "resume_dismissed" and e.get("ok") is True
               for e in ev)


def test_ui_restart_from_offer_starts_step1_not_resume(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个", "下一步"])
    assert ui1.cook.idx == 2

    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "从头开始"])
    assert ui2.resume_offer is None
    assert ui2.cook is not None and ui2.cook.idx == 1
    assert ui2.cook_total == 4
    assert ui2.cook_step == "备料"
    ev = _events(tmp_path)
    rst = [e for e in ev if e.get("event") == "resume_restart"]
    assert rst and rst[-1]["from_idx"] == 2 and rst[-1]["from_offer"] is True
    assert rst[-1]["idx"] == 1
    saved = continuity.load_resume(tmp_path / "resume.json")
    assert saved["cook"]["snapshot"]["idx"] == 1


def test_ui_status_query_does_not_consume_offer(tmp_path):
    ui1 = _recipe_ui(tmp_path)
    _run_queue(ui1, tmp_path, ["第一个", "下一步"])
    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "上次做到哪"])
    assert ui2.cook is None
    assert ui2.resume_offer is not None
    assert "第2/4步" in ui2.recipe_status and "下锅" in ui2.recipe_status
    ev = _events(tmp_path)
    assert any(e.get("event") == "resume_status_query"
               and e.get("has_offer") is True and e.get("cooking") is False
               for e in ev)
    assert not any(e.get("event") == "resume_continue" for e in ev)


def test_ui_active_next_semantics_and_guards(tmp_path):
    ui = _recipe_ui(tmp_path)
    _run_queue(ui, tmp_path, ["第一个", "继续做"])
    assert ui.cook is not None and ui.cook.idx == 2  # 活跃时「继续做」= 下一步
    ev = _events(tmp_path)
    assert not any(e.get("event") == "resume_active_info" for e in ev)

    # 活跃时「不继续了」不静默停菜；「继续刚才的」不前进
    ui2 = _recipe_ui(tmp_path / "b")
    _run_queue(ui2, tmp_path / "b", ["第一个", "不继续了", "继续刚才的"])
    assert ui2.cook is not None and ui2.cook.idx == 1
    ev2 = _events(tmp_path / "b")
    assert any(e.get("event") == "resume_dismissed" and e.get("ok") is False
               and e.get("reason") == "cooking" for e in ev2)
    assert any(e.get("event") == "resume_active_info" for e in ev2)


def test_ui_corrupt_resume_file_is_honest_and_does_not_crash(tmp_path):
    (tmp_path / "resume.json").write_text("{truncated", encoding="utf-8")
    ui = _make_ui(tmp_path)
    _run_queue(ui, tmp_path, ["菜谱", "继续做", "上次做到哪"])
    assert ui.resume_offer is None and ui.cook is None
    assert "没有上次" in ui.recipe_status
    ev = _events(tmp_path)
    assert any(e.get("event") == "resume_load_failed" for e in ev)
    cont = [e for e in ev if e.get("event") == "resume_continue"]
    assert cont and cont[-1]["ok"] is False and cont[-1]["reason"] == "no_offer"
    # 损坏文件不自动恢复假进度；退出时重写为空/合法状态也不崩
    got = continuity.load_resume(tmp_path / "resume.json")
    assert got is None or (got["cook"] is None
                           and got["preferences"] == {"tags": [], "ingredients": []})


def test_ui_done_cook_not_offered_after_restart(tmp_path):
    ui1 = _recipe_ui(tmp_path, dishes=[SHORT], ingredients=["青菜"])
    cook = CookSession(dict(SHORT), {"voice": lambda m: None})
    cook.start(now=10.0); cook.next(now=11.0); cook.next(now=12.0); cook.next(now=13.0)
    assert cook.done
    ui1.cook = cook
    ui1.cook_step = "快炒青菜 做好了，趁热吃。"
    ui1.cook_idx = ui1.cook_total = 2
    _run_queue(ui1, tmp_path, [])
    saved = continuity.load_resume(tmp_path / "resume.json")
    assert saved is None or saved.get("cook") is None
    ui2 = _make_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["菜谱", "继续做"])
    assert ui2.cook is None
    assert "没有上次" in ui2.recipe_status
