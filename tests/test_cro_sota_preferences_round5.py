#!/usr/bin/env python3
"""CRO v12：SOTA 交互第五轮（inside-out）——跨轮忌口/偏好记忆。

对齐 SOTA 语音 Agent 的长期约束记忆与透明控制：
1. 用户说「我不吃辣 / 别做辣的 / 对花生过敏 / 不要放香菜」时记入会话级忌口，
   后续推荐自动过滤（标签走 avoid_tags，食材走菜名/needs/步骤保守过滤）；
2. 支持合并/查询/单项清除/全部清除，并如实回答「没记下」与「菜谱库没标」；
3. 否定选项（不吃第一个/别做某道菜）与退出语不误吞，仍走原拒选/退出流程；
4. VoiceFlow 与板端 UI 共用同一内核：推荐态即时避开并提示，做菜中只记下并提醒
   当前菜是否含忌口（不静默中断会话），食材确认页的「不要X」仍交给旧移池流程。
"""
from __future__ import annotations

import json
import queue
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, cooking, interaction  # noqa: E402
from kitchen.cooking import (CookSession, known_ingredients,  # noqa: E402
                             normalize_ingredient, recommend,
                             recommend_or_tell)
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


SPICY = {"name": "辣子鸡", "used": ["鸡肉"], "missing": [],
         "mins": 10, "steps": ["辣椒爆炒"], "needs": ["鸡肉"],
         "tags": ["辣"], "timers": []}
TOMATO_EGG = {"name": "番茄炒蛋", "used": ["番茄", "鸡蛋"], "missing": [],
              "mins": 10, "steps": ["切番茄", "炒蛋"],
              "needs": ["番茄", "鸡蛋"], "tags": [], "timers": []}


def _recipe_ui(tmp_path, dishes=None, ingredients=None):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(ingredients or ["番茄", "鸡蛋"],
                  [dict(d) for d in (dishes or [SPICY, TOMATO_EGG])])
    assert ui.recipe_confirmed
    return ui


# ---------- 1. 内核：解析精度与不误吞 ----------

@pytest.mark.parametrize("text,expect", [
    ("我不吃辣", {"action": "set", "tags": ["辣"], "ingredients": []}),
    ("别做辣菜", {"action": "set", "tags": ["辣"], "ingredients": []}),
    ("我不吃辣的", {"action": "set", "tags": ["辣"], "ingredients": []}),
    ("不喝汤", {"action": "set", "tags": ["汤"], "ingredients": []}),
    ("我不吃凉菜", {"action": "set", "tags": ["凉菜"], "ingredients": []}),
    ("我对花生过敏", {"action": "set", "tags": [], "ingredients": ["花生"]}),
    ("不要放香菜", {"action": "set", "tags": [], "ingredients": ["香菜"]}),
    ("我不吃鸡蛋和虾", {"action": "set", "tags": [], "ingredients": ["鸡蛋", "虾"]}),
    ("我不吃辣和花生", {"action": "set", "tags": ["辣"], "ingredients": ["花生"]}),
    ("不要辣和花生", {"action": "set", "tags": ["辣"], "ingredients": ["花生"]}),
    ("我不吃辣，也不吃花生", {"action": "set", "tags": ["辣"], "ingredients": ["花生"]}),
    ("不吃番茄", {"action": "set", "tags": [], "ingredients": ["西红柿"]}),
    ("我忌口什么", {"action": "query"}),
    ("我有什么忌口", {"action": "query"}),
    ("我不吃什么来着", {"action": "query"}),
    ("我可以吃辣了", {"action": "clear", "all": False, "tags": ["辣"]}),
    ("不用避花生了", {"action": "clear", "all": False, "ingredients": ["花生"]}),
    ("取消忌口虾", {"action": "clear", "all": False, "ingredients": ["虾"]}),
    ("把忌口辣取消", {"action": "clear", "all": False, "tags": ["辣"]}),
    ("不忌口了", {"action": "clear", "all": True}),
    ("把忌口都取消", {"action": "clear", "all": True}),
])
def test_parse_preference_statements(text, expect):
    got = interaction.parse_preference_statement(
        text, normalizer=normalize_ingredient,
        known_ingredients=known_ingredients(),
        known_dishes=("西红柿炒鸡蛋",))
    assert got is not None, text
    for k, v in expect.items():
        assert got.get(k) == v, (text, got)


@pytest.mark.parametrize("text", [
    "不吃第一个", "别做西红柿炒鸡蛋", "我不吃西红柿炒鸡蛋", "换一道",
    "今天吃什么", "今天不吃什么", "不做了", "不做饭", "不吃了", "算了",
    "随便", "我没听清", "第二个怎么样", "为什么推荐第一个",
    "先别继续", "别说了", "别动", "不要了",
])
def test_preference_parser_does_not_steal_other_intents(text):
    assert interaction.parse_preference_statement(
        text, normalizer=normalize_ingredient,
        known_ingredients=known_ingredients(),
        known_dishes=("西红柿炒鸡蛋",)) is None


def test_preference_memory_lifecycle_merge_query_clear():
    m = interaction.PreferenceMemory(normalizer=normalize_ingredient)
    r1 = m.apply("我不吃辣", known_ingredients=known_ingredients())
    assert r1["action"] == "set" and r1["changed"]
    assert "记下" in r1["message"] and "避开辣" in r1["message"]
    assert m.snapshot() == {"tags": ["辣"], "ingredients": []}

    # 重复同一句：不重复记账，如实说已经记着
    r2 = m.apply("我不吃辣", known_ingredients=known_ingredients())
    assert r2["action"] == "set" and not r2["changed"]
    assert "已经记着" in r2["message"]

    # 追加不同类忌口：合并保留旧项
    r3 = m.apply("我对花生过敏", known_ingredients=known_ingredients())
    assert r3["changed"] and r3["allergy"] is True
    assert m.snapshot() == {"tags": ["辣"], "ingredients": ["花生"]}
    assert "过敏请仍核对配料表" in r3["message"]
    assert m.note() == "辣、花生"

    q = m.apply("我忌口什么")
    assert q["action"] == "query" and "辣" in q["message"] and "花生" in q["message"]

    # 单项清除不影响另一项；清不存在项如实说明
    c1 = m.apply("我可以吃辣了")
    assert c1["action"] == "clear" and c1["changed"]
    assert m.snapshot() == {"tags": [], "ingredients": ["花生"]}
    assert "不再避开" in c1["message"]
    c2 = m.apply("我可以吃甜了")
    assert c2["action"] == "clear" and not c2["changed"]
    assert "之前没记下" in c2["message"]

    c3 = m.apply("不忌口了")
    assert c3["action"] == "clear" and c3["changed"]
    assert m.snapshot() == {"tags": [], "ingredients": []}
    q2 = m.apply("我忌口什么")
    assert "没有记下忌口" in q2["message"]
    c4 = m.apply("不忌口了")
    assert not c4["changed"] and "本来就没有" in c4["message"]


def test_preference_unsupported_is_honest_and_not_recorded():
    m = interaction.PreferenceMemory(normalizer=normalize_ingredient)
    r = m.apply("我不吃发物", known_ingredients=known_ingredients())
    assert r is not None and r["action"] == "unsupported"
    assert not r["changed"] and "没标" in r["message"]
    assert "发物" in r["message"]
    assert m.snapshot() == {"tags": [], "ingredients": []}
    # None 原样透传（不是偏好语句）
    assert m.apply("换一道") is None


# ---------- 2. 推荐过滤：标签 + 食材 + 兜底话术 ----------

def test_recommend_filters_by_avoid_tags_and_ingredients():
    recipes = [
        {"name": "辣子鸡", "needs": ["鸡肉"], "steps": ["辣椒爆炒"],
         "mins": 10, "tags": ["辣"], "timers": []},
        {"name": "花生拌黄瓜", "needs": ["黄瓜", "花生"], "steps": ["拌"],
         "mins": 8, "tags": ["凉菜"], "timers": []},
        {"name": "番茄炒鸡蛋", "needs": ["番茄", "鸡蛋"], "steps": ["炒"],
         "mins": 10, "tags": [], "timers": []},
        {"name": "清炒青菜", "needs": ["青菜"], "steps": ["清炒"],
         "mins": 6, "tags": ["素"], "timers": []},
    ]
    avail = ["鸡肉", "黄瓜", "花生", "番茄", "鸡蛋", "青菜"]
    assert {d["name"] for d in recommend(
        avail, top_k=10, recipes=recipes)} == {
        "辣子鸡", "花生拌黄瓜", "番茄炒鸡蛋", "清炒青菜"}

    no_spicy = recommend(avail, top_k=10, recipes=recipes, avoid_tags=("辣",))
    assert "辣子鸡" not in [d["name"] for d in no_spicy]

    no_peanut = recommend(avail, top_k=10, recipes=recipes,
                          avoid_ingredients=("花生",))
    assert "花生拌黄瓜" not in [d["name"] for d in no_peanut]

    # 别名归一：用户说番茄，过滤 needs=西红柿 的菜
    recipes2 = [{"name": "西红柿炒鸡蛋", "needs": ["西红柿", "鸡蛋"],
                 "steps": ["炒"], "mins": 10, "tags": [], "timers": []}]
    assert recommend(["西红柿", "鸡蛋"], top_k=4, recipes=recipes2,
                     avoid_ingredients=("番茄",)) == []

    # 脏容器不崩（沿用 avoid_tags 的脏输入口径）
    assert recommend(avail, top_k=4, recipes=recipes, avoid_ingredients=3)
    assert len(recommend(avail, top_k=4, recipes=recipes,
                         avoid_ingredients={"花生"})) >= 1


def test_recommend_or_tell_explains_when_all_blocked_by_preferences():
    recipes = [{"name": "辣子鸡", "needs": ["鸡肉"], "steps": ["辣椒爆炒"],
                "mins": 10, "tags": ["辣"], "timers": []}]
    r = recommend_or_tell(["鸡肉"], top_k=2, recipes=recipes,
                          avoid_tags=("辣",))
    assert r["dishes"] == []
    assert "凑不出一道菜" in r["message"] and "忌口" in r["message"]
    assert "辣" in r["message"]


# ---------- 3. VoiceFlow：推荐态/做菜态/清空重算 ----------

def _flow(recipes=None, available=None, top_k=4):
    recipes = recipes or [
        {"name": "辣子鸡", "needs": ["鸡肉"], "steps": ["辣椒爆炒"],
         "mins": 10, "tags": ["辣"], "timers": []},
        {"name": "西红柿炒鸡蛋", "needs": ["西红柿", "鸡蛋"], "steps": ["炒"],
         "mins": 10, "tags": [], "timers": []},
        {"name": "花生拌黄瓜", "needs": ["花生", "黄瓜"], "steps": ["拌"],
         "mins": 8, "tags": ["凉菜"], "timers": []},
    ]
    spoken = []
    flow = VoiceFlow(
        sinks={"voice": spoken.append, "screen": lambda m: None},
        recipes=recipes,
        available=available or ["鸡肉", "西红柿", "鸡蛋", "花生", "黄瓜"],
        top_k=top_k)
    return flow, spoken


def test_voiceflow_preference_filters_dishes_and_does_not_swallow_option_reject():
    flow, spoken = _flow()
    start = flow.handle("今天吃什么", now=1000.0)
    assert start["intent"] == "cook_start" and len(flow.dishes) == 3

    p = flow.handle("我不吃辣", now=1001.0)
    assert p["intent"] == "preference" and p["action"] == "set" and p["changed"]
    assert p.get("filtered") == 1 and p.get("remaining") == 2
    assert all("辣" not in d.get("tags", []) for d in flow.dishes)
    assert "记下" in p["voice"] and "避开1道" in p["voice"]
    assert flow.phase == "choosing" and flow.cook is None

    # 「不吃第一个」仍是拒选，不是忌口
    rej = flow.handle("不吃第一个", now=1002.0)
    assert flow.preferences.snapshot() == {"tags": ["辣"], "ingredients": []}
    assert rej["intent"] == "choose" and flow.phase == "choosing"
    assert flow.cook is None

    # 选项解释附上已应用的忌口约束，且不编造
    why = flow.handle("为什么推荐第一个", now=1003.0)
    assert why["intent"] == "explain"
    assert "已按你的忌口避开辣" in why["voice"]

    # 查询/清空单项/重新推荐
    q = flow.handle("我忌口什么", now=1004.0)
    assert q["intent"] == "preference" and q["action"] == "query"
    assert "辣" in q["voice"]
    clr = flow.handle("我可以吃辣了", now=1005.0)
    assert clr["action"] == "clear" and clr["changed"]
    assert "以后推荐会正常带上" in clr["voice"]
    redo = flow.handle("今天吃什么", now=1006.0)
    assert any("辣" in d.get("tags", []) for d in redo["dishes"])


def test_voiceflow_all_filtered_recomputes_then_recovers_after_clear():
    spicy_only = [
        {"name": "辣子鸡", "needs": ["鸡肉"], "steps": ["辣椒爆炒"],
         "mins": 10, "tags": ["辣"], "timers": []},
    ]
    flow, _ = _flow(recipes=spicy_only, available=["鸡肉"], top_k=2)
    flow.handle("今天吃什么", now=1100.0)
    assert len(flow.dishes) == 1

    p = flow.handle("我不吃辣", now=1101.0)
    assert p["action"] == "set" and p.get("filtered") == 1
    assert p.get("remaining") == 0
    assert flow.dishes == [] and flow.phase == "idle"
    assert "凑不出一道菜" in p["voice"] and "忌口" in p["voice"]
    assert flow.preferences.snapshot() == {"tags": ["辣"], "ingredients": []}

    # 清掉后可重新推荐回原菜
    clr = flow.handle("不忌口了", now=1102.0)
    assert clr["action"] == "clear" and clr["changed"]
    back = flow.handle("今天吃什么", now=1103.0)
    assert [d["name"] for d in back["dishes"]] == ["辣子鸡"]


def test_voiceflow_preference_during_cooking_warns_but_keeps_session():
    flow, _ = _flow()
    flow.handle("今天吃什么", now=1200.0)
    # 先选辣子鸡（用菜名指定，避免依赖排序）
    pick = flow.handle("辣子鸡", now=1201.0)
    assert pick["intent"] == "choose" and flow.phase == "cooking"
    assert flow.cook is not None and flow.cook.dish["name"] == "辣子鸡"

    p = flow.handle("我不吃辣", now=1202.0)
    assert p["intent"] == "preference" and p["action"] == "set"
    assert p.get("conflict") == ["辣"]
    assert "正在做的这道含辣" in p["voice"]
    # 不静默中断做菜会话
    assert flow.phase == "cooking" and flow.cook is not None
    assert flow.cook.dish["name"] == "辣子鸡"
    nxt = flow.handle("下一步", now=1203.0)
    assert nxt["intent"] == "cook_cmd" and flow.cook.idx >= 1


# ---------- 4. 板端 UI：语音记忌口、过滤推荐、事件/审计、做菜态保护 ----------

def test_ui_voice_preference_filters_recommendation_and_logs(tmp_path):
    ui = _recipe_ui(tmp_path)
    _run_queue(ui, tmp_path, ["我不吃辣", "我忌口什么", "我可以吃辣了"])
    assert ui.preferences.snapshot() == {"tags": [], "ingredients": []}
    assert ui.cook is None
    ev = _events(tmp_path)
    pref_ev = [e for e in ev if e.get("event") == "voice_preference"]
    assert [e["action"] for e in pref_ev] == ["set", "query", "clear"]
    assert pref_ev[0]["changed"] is True
    assert pref_ev[0]["avoid_tags"] == ["辣"]
    assert pref_ev[0]["removed_dishes"] == 1
    assert pref_ev[0]["remaining"] == 1
    assert pref_ev[2]["changed"] is True
    assert pref_ev[2]["avoid_tags"] == []
    assert any("忌口更新" in a.get("title", "") for a in ui.audit_entries)


def test_ui_voice_preference_filters_current_dishes_immediately(tmp_path):
    ui = _recipe_ui(tmp_path)
    _run_queue(ui, tmp_path, ["我不吃辣"])
    assert ui.preferences.snapshot() == {"tags": ["辣"], "ingredients": []}
    assert [d["name"] for d in ui.dishes] == ["番茄炒蛋"]
    assert ui.dish_idx == 0 and ui.cook is None and ui.recipe_confirmed
    assert "记下" in ui.recipe_status and "避开1道" in ui.recipe_status
    ev = _events(tmp_path)
    edge = [e for e in ev if e.get("event") == "voice_preference"]
    assert edge and edge[0]["removed_dishes"] == 1 and edge[0]["remaining"] == 1
    assert not any(e.get("event") in ("voice_select", "recipe_start") for e in ev)


def test_ui_all_current_dishes_filtered_recomputes_from_pool(tmp_path):
    ui = _recipe_ui(tmp_path, dishes=[
        {"name": "辣子鸡", "used": ["鸡肉"], "missing": [],
         "mins": 10, "steps": ["辣椒爆炒"], "needs": ["鸡肉"],
         "tags": ["辣"], "timers": []},
        {"name": "香辣土豆丝", "used": ["土豆"], "missing": [],
         "mins": 8, "steps": ["辣椒炒"], "needs": ["土豆"],
         "tags": ["辣"], "timers": []},
    ])
    _run_queue(ui, tmp_path, ["我不吃辣"])
    assert ui.preferences.snapshot() == {"tags": ["辣"], "ingredients": []}
    assert ui.dishes and all(
        "辣" not in d.get("tags", []) for d in ui.dishes)
    assert ui.recipe_confirmed and ui.cook is None
    ev = _events(tmp_path)
    pe = [e for e in ev if e.get("event") == "voice_preference"]
    assert pe and pe[0]["removed_dishes"] == 2 and pe[0]["remaining"] == 0


def test_ui_preference_while_cooking_keeps_cook_session(tmp_path):
    ui = _recipe_ui(tmp_path, dishes=[SPICY, TOMATO_EGG])
    ui.cook = CookSession(dict(SPICY), {"voice": lambda m: None,
                                        "screen": lambda m: None})
    ui.cook.start(now=1000.0)
    ui.cook.next(now=1001.0)
    ui.cook_step = ui.cook.steps[ui.cook.idx - 1]
    ui.cook_idx = ui.cook.idx
    ui.cook_total = len(ui.cook.steps)
    _run_queue(ui, tmp_path, ["我不吃辣"])
    assert ui.cook is not None and ui.cook.dish["name"] == "辣子鸡"
    assert ui.cook.idx == 1
    assert ui.preferences.snapshot() == {"tags": ["辣"], "ingredients": []}
    assert "正在做的这道含辣" in ui.recipe_status
    ev = _events(tmp_path)
    pe = [e for e in ev if e.get("event") == "voice_preference"]
    assert pe and pe[0]["cooking"] is True and pe[0]["conflict"] == ["辣"]


def test_ui_pool_removal_not_hijacked_by_preference(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.pool = IngredientPool()
    ui.pool.add(["西红柿", "鸡蛋"], "camera")
    ui.ingredients = ui.pool.active_names()
    ui.pool_confirm = True
    ui.recipe_confirmed = False
    ui.dishes = []
    _run_queue(ui, tmp_path, ["不要西红柿", "我不吃辣"])
    assert ui.pool.is_excluded("西红柿")
    assert ui.preferences.snapshot() == {"tags": ["辣"], "ingredients": []}
    ev = _events(tmp_path)
    assert any(e.get("event") == "voice_removed" for e in ev)
    assert any(e.get("event") == "voice_preference" for e in ev)
