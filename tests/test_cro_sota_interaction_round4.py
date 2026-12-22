#!/usr/bin/env python3
"""CRO v11：SOTA 对话修复（inside-out，第四轮）。

在第三轮「复述 / 可解释推荐 / 停止播报」之上，补齐 SOTA 语音 Agent 的澄清与纠正能力：
1. 选项问答：「第二个怎么样 / 第二道要多久」只回答细节，绝不误开做；「为什么推荐第二个」
   解释指定选项而不是当前默认项；
2. 选项对比：「第一个和第二个哪个快 / 有什么区别」用确定性字段对比，不评价口味/健康；
3. 做菜纠正：「上一步 / 退回上一步 / 说错了」真正回退一步（带防抖，ASR 复读不会连退两步）；
   而「上一步是什么」是查询，不改 idx/done；
4. 语音回退：「改食材 / 返回上一步」从推荐态回到食材核对；做菜中不静默切走会话。
"""
from __future__ import annotations

import json
import queue
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, interaction  # noqa: E402
from kitchen.cooking import CookSession, parse_command  # noqa: E402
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
    return ui, touch


def _events(tmp_path):
    p = Path(tmp_path) / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _run_queue(ui, tmp_path, commands, *, sinks=None):
    q = queue.Queue()
    for cmd in commands:
        q.put(cmd)
    return board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks=sinks or {"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )


DISHES = [
    {"name": "番茄炒蛋", "used": ["番茄", "鸡蛋"], "missing": [],
     "mins": 10, "steps": ["切番茄", "炒蛋"], "needs": ["番茄", "鸡蛋"]},
    {"name": "番茄汤", "used": ["番茄", "鸡蛋"], "missing": ["葱"],
     "mins": 18, "steps": ["切番茄", "煮汤"], "needs": ["番茄", "鸡蛋", "葱"]},
]


def _recipe_ui(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["番茄", "鸡蛋"], [dict(d) for d in DISHES])
    assert ui.recipe_confirmed and len(ui.dishes) == 2
    return ui


def _cooking_ui(tmp_path, steps_done=2):
    ui = _recipe_ui(tmp_path)
    dish = dict(DISHES[0])
    ui.cook = CookSession(dish, {"voice": lambda m: None,
                                 "screen": lambda m: None})
    ui.cook.start(now=1000.0)
    for k in range(steps_done):
        ui.cook.next(now=1001.0 + k)
    ui.cook_step = ui.cook.steps[ui.cook.idx - 1]
    ui.cook_idx = ui.cook.idx
    ui.cook_total = len(ui.cook.steps)
    ui.recipe_status = f"{dish['name']} · 第{ui.cook_idx}/{ui.cook_total}步"
    return ui


# ---------- 1. 内核：识别精度与确定性回答 ----------

def test_option_and_compare_recognition_precision():
    for t in ("第二个怎么样", "第二道要多久", "第二个呢", "第二个是什么",
              "这个怎么样", "这道菜难吗", "第二个缺什么"):
        assert interaction.is_option_inquiry(t), t
    for t in ("第二个", "第二个吧", "就做第二个", "开始做第二个"):
        assert not interaction.is_option_inquiry(t), t
    for t in ("第一个和第二个哪个快", "有什么区别", "对比一下", "第二个和第一个哪个用时短"):
        assert interaction.is_compare_request(t), t
    assert not interaction.is_compare_request("第二个")
    assert interaction.option_indices("第二个和第一个哪个快") == [1, 0]
    assert interaction.option_indices("第二道") == [1]
    assert interaction.option_indices("两个有什么区别") == []  # “两个”是数量不是序号


def test_undo_vs_question_and_pool_edit_precision():
    for t in ("上一步", "回到上一步", "退回上一步吧", "撤销", "撤销上一步",
              "说错了", "我要退回上一步"):
        assert interaction.is_undo_request(t), t
    for t in ("上一步是什么", "上一步做了啥", "上一步是什么来着",
              "先别回到上一步", "停下", "换一道", "别说了"):
        assert not interaction.is_undo_request(t), t
    for t in ("上一步是什么", "上一步做了啥", "刚才那一步是什么",
              "前一步是什么来着"):
        assert interaction.is_prev_step_question(t), t
    assert not interaction.is_prev_step_question("上一步")
    for t in ("改食材", "重新选食材", "食材不对", "返回食材"):
        assert interaction.is_pool_edit_request(t), t
    for t in ("换一道", "换一个", "换菜", "别说了"):
        assert not interaction.is_pool_edit_request(t), t


def test_describe_option_and_compare_are_deterministic_and_honest():
    out = interaction.describe_option(1, DISHES[1], ["番茄", "鸡蛋"])
    assert out.startswith("第2个是「番茄汤」")
    assert "约18分钟" in out and "共2步" in out and "还差葱" in out
    out0 = interaction.describe_option(0, DISHES[0], ["番茄", "鸡蛋"])
    assert "第1个是「番茄炒蛋」" in out0 and "食材齐全" in out0
    assert "资料还不完整" in interaction.describe_option(0, {"name": ""})

    cmp_txt = interaction.compare_options(DISHES, [0, 1], ["番茄", "鸡蛋"])
    assert cmp_txt.startswith("对比一下：")
    assert "第1个「番茄炒蛋」" in cmp_txt and "约10分钟" in cmp_txt
    assert "第2个「番茄汤」" in cmp_txt and "还差葱" in cmp_txt
    assert "时间上第1个「番茄炒蛋」更快" in cmp_txt
    assert "食材上第1个「番茄炒蛋」更齐全" in cmp_txt
    one = interaction.compare_options(DISHES[:1], [0], ["番茄"])
    assert "1 道菜" in one
    # 缺字段不编造
    bare = interaction.compare_options([{"name": "A"}, {"name": "B"}], [0, 1])
    assert "更快" not in bare and "更齐全" not in bare and "对比一下" in bare


# ---------- 2. 状态机：CookSession / parse_command ----------

def test_parse_command_distinguishes_undo_and_prev_info():
    assert parse_command("上一步") == ("undo", None)
    assert parse_command("回到上一步吧") == ("undo", None)
    assert parse_command("上一步是什么") == ("prev_info", None)
    assert parse_command("上一步做了啥") == ("prev_info", None)
    assert parse_command("先别回到上一步") == ("negated", None)
    assert parse_command("换一道") == ("switch", 1)  # 既有换菜消歧由上层处理，不回归


def test_cook_query_does_not_move_and_undo_rolls_back_with_debounce():
    spoken = []
    dish = {"name": "番茄炒蛋", "steps": ["切番茄", "炒蛋", "装盘"],
            "mins": 8, "timers": [{"at": 2, "sec": 5, "say": "翻面"}]}
    s = CookSession(dish, {"voice": spoken.append, "screen": lambda m: None})
    s.start(now=1000.0)
    s.next(now=1001.0)             # 第1步
    s.next(now=1002.0)             # 第2步，idx=2，计时已挂锚
    assert s.idx == 2

    q = s.handle("上一步是什么？", now=1003.0)
    assert q.get("prev_info") and "上一步是第1步" in q["voice"] and "切番茄" in q["voice"]
    assert s.idx == 2 and not s.done

    u = s.handle("上一步", now=1004.0)
    assert u.get("undo") and s.idx == 1 and "第1步" in u["voice"]
    # ASR 复读“上一步”在防抖窗内只退一次
    d = s.handle("上一步", now=1004.3)
    assert d.get("deduped") and s.idx == 1
    # 已经在第1步：不倒退、不崩，给出路
    edge = s.handle("回到上一步", now=1006.0)
    assert edge.get("undo") and s.idx == 1 and "已经是第1步" in edge["voice"]

    # 再前进到完成，完成后回退=重做最后一步并复活会话
    s.next(now=1008.0)
    s.next(now=1009.0)
    s.next(now=1010.0)
    assert s.done
    back = s.handle("撤销上一步", now=1011.5)
    assert back.get("undo") and not s.done and s.idx == 3
    assert "第3步" in back["voice"]


def test_cook_undo_rearms_timer_from_now_and_prev_info_after_done():
    dish = {"name": "汤", "steps": ["烧水", "下料"], "mins": 5,
            "timers": [{"at": 2, "sec": 5, "say": "搅一下"}]}
    s = CookSession(dish, {"voice": lambda m: None, "screen": lambda m: None})
    s.start(now=1000.0)
    s.next(now=1001.0)
    s.next(now=1002.0)             # idx=2 timer armed at 2s -> due 1007
    assert s.tick(now=1007.0)      # 第一次响
    s.handle("上一步", now=1008.0)  # 回退到 step1，timer at 2 不适用
    assert s.idx == 1
    s.handle("下一步", now=1009.5)  # 重做第2步：重挂计时从 1009.5 起 5s -> 1014.5
    assert s.idx == 2
    assert s.tick(now=1010.0) == []  # 重新挂锚后未到点不提前响
    fired = s.tick(now=1015.0)
    assert fired and "计时到了" in fired[0]["voice"]
    # 完成态查询上一步
    s.next(now=1016.0)  # done
    assert s.done
    info = s.handle("上一步是什么", now=1018.0)
    assert info.get("prev_info") and "最后一步是第2步" in info["voice"]
    assert s.done and s.idx == 2


# ---------- 3. VoiceFlow：选项问句/对比/解释/回退全链路 ----------

def _flow():
    recipes = [
        {"name": "番茄炒蛋", "needs": ["番茄", "鸡蛋"],
         "steps": ["切番茄", "炒蛋"], "mins": 10, "tags": [], "timers": []},
        {"name": "番茄汤", "needs": ["番茄", "豆腐", "葱"],
         "steps": ["切番茄", "煮汤"], "mins": 18, "tags": [], "timers": []},
    ]
    spoken = []
    flow = VoiceFlow(sinks={"voice": spoken.append, "screen": lambda m: None},
                     recipes=recipes, available=["番茄", "鸡蛋", "豆腐"], top_k=2)
    return flow, spoken


def test_voiceflow_option_questions_do_not_start_cooking():
    flow, spoken = _flow()
    r0 = flow.handle("今天吃什么", now=900.0)
    assert r0["intent"] == "cook_start" and len(flow.dishes) == 2
    assert flow.phase == "choosing" and flow.cook is None
    offer_before = flow._offer_idx

    q = flow.handle("第二个怎么样", now=901.0)
    assert q["intent"] == "option_info" and "第2个是「番茄汤」" in q["voice"]
    assert "还差葱" in q["voice"] and flow.phase == "choosing" and flow.cook is None
    assert flow._offer_idx == offer_before

    q2 = flow.handle("第二道要多久", now=902.0)
    assert q2["intent"] == "option_info" and "约18分钟" in q2["voice"]
    assert flow.cook is None

    out = flow.handle("第三个怎么样", now=903.0)
    assert out["intent"] == "option_info" and "只有 2 道菜" in out["voice"]
    assert flow.cook is None

    cmp_r = flow.handle("第一个和第二个哪个快", now=904.0)
    assert cmp_r["intent"] == "compare" and "对比一下" in cmp_r["voice"]
    assert "时间上第1个「番茄炒蛋」更快" in cmp_r["voice"]
    assert flow.cook is None and flow.phase == "choosing"

    why2 = flow.handle("为什么推荐第二个", now=905.0)
    assert why2["intent"] == "explain" and "推荐「番茄汤」" in why2["voice"]
    assert "还差葱" in why2["voice"] and flow.cook is None

    # 裸“第二个”仍然明确下单
    pick = flow.handle("第二个", now=906.0)
    assert pick["intent"] == "choose" and pick.get("dish") == "番茄汤"
    assert flow.phase == "cooking" and flow.cook is not None


def test_voiceflow_undo_prev_info_and_pool_back():
    flow, spoken = _flow()
    flow.handle("今天吃什么", now=1000.0)
    flow.handle("第一个", now=1001.0)
    assert flow.phase == "cooking" and flow.cook.idx == 0
    flow.handle("下一步", now=1002.0)
    flow.handle("下一步", now=1004.0)
    assert flow.cook.idx == 2

    info = flow.handle("上一步是什么", now=1005.0)
    assert info["intent"] == "cook_cmd" and "上一步是第1步" in info["voice"]
    assert flow.cook.idx == 2

    undo_r = flow.handle("上一步", now=1006.0)
    assert undo_r["intent"] == "cook_cmd" and undo_r.get("undo")
    assert flow.cook.idx == 1
    dup = flow.handle("上一步", now=1006.2)
    assert dup.get("deduped") and flow.cook.idx == 1

    guard = flow.handle("改食材", now=1008.0)
    assert guard["intent"] == "edit_pool" and "正在做菜" in guard["voice"]
    assert flow.phase == "cooking" and flow.cook.idx == 1

    # 餐前推荐态：改食材/上一步 = 退回食材核对，不报未知也不开做
    flow2, _ = _flow()
    flow2.handle("今天吃什么", now=1100.0)
    back = flow2.handle("改食材", now=1101.0)
    assert back["intent"] == "edit_pool" and flow2.phase == "idle"
    assert flow2.dishes == [] and "改食材" in back["voice"]

    flow3, _ = _flow()
    flow3.handle("今天吃什么", now=1200.0)
    back2 = flow3.handle("返回上一步", now=1201.0)
    assert back2["intent"] == "edit_pool" and flow3.phase == "idle"
    assert "退回上一步" in back2["voice"]


# ---------- 4. 板端 UI：问句不上屏误下单 / 上一步 / 改食材 ----------

def test_ui_option_questions_and_compare_never_start_cooking(tmp_path):
    ui = _recipe_ui(tmp_path)
    _run_queue(ui, tmp_path, ["第二个怎么样", "第一个和第二个哪个快"])
    assert ui.recipe_confirmed and len(ui.dishes) == 2
    assert ui.cook is None and ui.dish_idx == 0
    assert ui.recipe_status.startswith("对比一下：")
    ev = _events(tmp_path)
    info = [e for e in ev if e["event"] == "recipe_option_info"]
    cmp_e = [e for e in ev if e["event"] == "recipe_compare"]
    assert info and info[0]["idx"] == 1 and info[0]["dish"] == "番茄汤"
    assert cmp_e and cmp_e[0]["indices"] == [1, 2]
    assert not any(e["event"] in ("voice_select", "recipe_start") for e in ev)


def test_ui_reason_about_specific_option(tmp_path):
    ui = _recipe_ui(tmp_path)
    _run_queue(ui, tmp_path, ["为什么推荐第二个"])
    assert ui.recipe_status.startswith("推荐「番茄汤」")
    assert "还差葱" in ui.recipe_status
    assert ui.dish_idx == 0 and ui.cook is None
    why = [e for e in _events(tmp_path) if e["event"] == "recipe_why"]
    assert why and why[0]["idx"] == 1 and why[0]["dish"] == "番茄汤"


def test_ui_pool_edit_and_undo_from_recommendation(tmp_path):
    ui = _recipe_ui(tmp_path)
    active_before = list(ui.pool.active_names())
    _run_queue(ui, tmp_path, ["改食材"])
    assert ui.pool_confirm is True and ui.recipe_confirmed is False
    assert ui.dishes == [] and ui.pool.active_names() == active_before
    assert "食材核对" in ui.recipe_status and ui.cook is None
    ev = _events(tmp_path)
    pe = [e for e in ev if e["event"] == "pool_edit"]
    assert pe and pe[0]["via"] == "voice" and pe[0]["undo"] is False
    assert not any(e["event"] in ("voice_empty", "voice_added") for e in ev)

    ui2 = _recipe_ui(tmp_path)
    _run_queue(ui2, tmp_path, ["上一步"])
    assert ui2.pool_confirm is True and ui2.dishes == []
    assert "退回上一步" in ui2.recipe_status
    pe2 = [e for e in _events(tmp_path) if e["event"] == "pool_edit"]
    assert pe2 and pe2[-1]["undo"] is True


def test_ui_prev_info_and_undo_while_cooking(tmp_path):
    ui = _cooking_ui(tmp_path, steps_done=2)   # idx=2
    _run_queue(ui, tmp_path, ["上一步是什么"])
    assert ui.cook.idx == 2 and ui.cook_step == "炒蛋"
    assert "上一步是第1步" in ui.recipe_status and "切番茄" in ui.recipe_status
    ev = [e for e in _events(tmp_path) if e["event"] == "voice_cook_cmd"]
    assert ev and ev[-1]["prev_info"] is True and ev[-1]["idx"] == 2

    ui2 = _cooking_ui(tmp_path, steps_done=2)
    _run_queue(ui2, tmp_path, ["上一步"])
    assert ui2.cook.idx == 1 and ui2.cook_step == "切番茄"
    assert ui2.cook_idx == 1
    ev2 = [e for e in _events(tmp_path) if e["event"] == "voice_cook_cmd"]
    assert ev2 and ev2[-1]["undo"] is True and ev2[-1]["idx"] == 1


def test_ui_pool_edit_during_cooking_does_not_drop_session(tmp_path):
    ui = _cooking_ui(tmp_path, steps_done=2)
    before_pool = list(ui.pool.active_names())
    _run_queue(ui, tmp_path, ["改食材"])
    assert ui.cook is not None and ui.cook.idx == 2 and ui.recipe_confirmed
    assert ui.pool.active_names() == before_pool
    assert "正在做菜" in ui.recipe_status
    ev = [e for e in _events(tmp_path) if e["event"] == "voice_edit_pool"]
    assert ev and ev[0]["reason"] == "cooking" and ev[0]["changed"] is False


def test_ui_prev_info_question_before_cooking_is_honest(tmp_path):
    ui = _recipe_ui(tmp_path)
    _run_queue(ui, tmp_path, ["上一步是什么"])
    assert ui.cook is None and "还没开始做菜" in ui.recipe_status
    ev = [e for e in _events(tmp_path) if e["event"] == "voice_cook_cmd"]
    assert ev and ev[0]["prev_info"] is True and ev[0]["empty"] is True