#!/usr/bin/env python3
"""UI/主循环 × 家庭饮食记忆集成测试（dev mode，确定性 fake maix）。

覆盖：
- 菜谱页语音：「记一下这顿」→「今天营养怎么样」→「还能吃什么」→「改份数」→
  「今天吃了什么」→「清空饮食记录」全链路；
- 做菜完成前的「吃完了」不抢原语义；完成后「开饭」用当前菜记账；
- 巡检页也能回答窄饮食口令，但闲聊仍 only-output 不执行；
- 「今日粗估」条：仅在有记录时显示在菜谱页实时台面底部上一行，不挤主 CTA；
- 审计：diet 事件无照片、可筛选、哈希链复核通过；
- 启动加载已有记录 / 坏文件拒绝加载不崩；家庭档案跨重启持久化；
- 缺口推荐使用 UI 现有食材池与忌口偏好；清空后不再用旧历史。
"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, cooking, diet_memory, nutrition  # noqa: E402
from kitchen.audit_log import AuditLog, verify_audit_chain  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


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
    return ui


def _kwargs(tmp_path, **extra):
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
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _recipe(name="西红柿炒鸡蛋"):
    for r in cooking.load_recipes():
        if r.get("name") == name:
            return dict(r)
    raise AssertionError(f"菜谱库里没有 {name}")


def _run_with_turns(tmp_path, ui, turns, *, expect_end, extra=None,
                    timeout=12.0):
    """按顺序把 turns 投进 voice_queue；每一轮等上一条反馈后再投下一条。"""
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    state = {"i": 0, "t0": time.time(), "seen": 0}

    def live():
        if state["i"] >= len(turns):
            return None
        # 上一条已经产生播报（或超时兜底）才投下一条，模拟真实逐句对话
        if len(spoken) >= state["seen"] + 1 or time.time() - state["t0"] > 2.5:
            q.put(turns[state["i"]])
            state["i"] += 1
            state["seen"] = len(spoken)
            state["t0"] = time.time()
        return None

    def done():
        if state["i"] < len(turns):
            return False
        if time.time() - state["t0"] > 4.0:
            return True
        return expect_end(spoken, ui)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_kwargs(tmp_path, live_frame_fn=live, voice_queue=q,
                  sinks={"voice_callout": spoken.append,
                         "log_only": lambda m: None},
                  **(extra or {})),
    )
    return spoken


def _recipe_ui():
    ui = _make_ui()
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(["西红柿", "鸡蛋", "青菜", "豆腐"], "camera")
    ui.set_dishes([_recipe()], "")
    ui.recipe_confirmed = True
    return ui


# ---------------------------------------------------------------- 主链路

def test_recipe_voice_diet_flow_log_query_gap_correct_clear(tmp_path):
    ui = _recipe_ui()
    turns = [
        "记一下这顿 西红柿炒鸡蛋",
        "今天营养怎么样",
        "还能吃什么",
        "改成1人份",
        "今天吃了什么",
        "清空饮食记录",
    ]
    spoken = _run_with_turns(
        tmp_path, ui, turns,
        expect_end=lambda spoken, ui: any("已清空饮食记录" in s for s in spoken))

    assert any("记下了：西红柿炒鸡蛋" in s and "粗估" in s for s in spoken), spoken
    assert any("今天已记1顿" in s and "蛋白质" in s for s in spoken), spoken
    assert any("按今天的缺口" in s and "食材齐" in s for s in spoken), spoken
    assert any("已改成1人份" in s for s in spoken), spoken
    assert any("今天" in s and "西红柿炒鸡蛋" in s for s in spoken), spoken
    assert any("已清空饮食记录" in s for s in spoken), spoken
    # 每条回复都守住非医疗/粗估边界
    assert all(("粗估" in s or "参考" in s or "人份" in s or "清空" in s
                or "今天" in s or "已改成" in s) for s in spoken)
    assert ui.diet_summary is not None and ui.diet_summary["meals"] == 0
    assert "已清空" in ui.recipe_status

    events = _events(tmp_path)
    kinds = [e.get("event") for e in events]
    for name in ("diet_logged", "diet_query", "diet_gap_recommend",
                 "diet_corrected", "diet_cleared"):
        assert name in kinds, kinds
    # 只有记忆变更进审计哈希链，且不附照片
    audit_path = tmp_path / "audit.jsonl"
    assert verify_audit_chain(audit_path)["ok"] is True
    entries = AuditLog(audit_path).entries()
    diet_entries = [e for e in entries if e["kind"] == "diet"]
    assert [e["action"] for e in diet_entries] == ["log", "correct", "clear"]
    assert all(not e.get("photo") for e in diet_entries)
    assert "清空" in diet_entries[-1]["title"]
    # 清空后还能重新记账，不复用旧历史
    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    assert store.entries() == []
    assert store.members() == ["adult_general"]


def test_recipe_voice_multi_turn_dish_clarification(tmp_path):
    ui = _recipe_ui()  # 无做菜会话，所以「开饭」需要追问菜名
    spoken = _run_with_turns(
        tmp_path, ui, ["开饭", "西红柿炒鸡蛋"],
        expect_end=lambda spoken, ui: any("记下了：西红柿炒鸡蛋" in s for s in spoken))
    assert any("要记哪一道" in s for s in spoken), spoken
    assert any("记下了：西红柿炒鸡蛋" in s and "粗估" in s for s in spoken), spoken
    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    rows = store.entries()
    assert len(rows) == 1 and rows[0]["dish"] == "西红柿炒鸡蛋"
    assert store.verify()["ok"] is True


def test_cook_done_gates_eat_finished_but_kai_fan_logs_current_dish(tmp_path):
    ui = _recipe_ui()
    dish = _recipe()
    ui.cook = cooking.CookSession(dish, {})
    ui.cook.done = False
    ui.cook_step = "装盘"
    q = queue.Queue()
    spoken: list[str] = []
    state = {"phase": 0, "frames": 0}

    def live2():
        if state["phase"] == 0:
            q.put("吃完了")
            state["phase"] = 1
            state["frames"] = 0
        elif state["phase"] == 1:
            # 做菜未完成：不能把“吃完了”抢成记账；等几句语音被消费后再模拟做完
            state["frames"] += 1
            if state["frames"] >= 6 and not any(
                    e.get("event") == "diet_logged" for e in _events(tmp_path)):
                ui.cook.done = True
                state["phase"] = 2
        elif state["phase"] == 2:
            q.put("开饭")
            state["phase"] = 3
        return None

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: state["phase"] == 3 and any("记下了" in s for s in spoken),
        **_kwargs(tmp_path, live_frame_fn=live2, voice_queue=q,
                  sinks={"voice_callout": spoken.append,
                         "log_only": lambda m: None}),
    )
    assert any("记下了：西红柿炒鸡蛋" in s for s in spoken), spoken
    # 只有一次记账（来自完成后的“开饭”），完成前的“吃完了”未记账
    logged = [e for e in _events(tmp_path) if e.get("event") == "diet_logged"]
    assert len(logged) == 1
    assert any(e.get("event") == "diet_log_blocked" for e in _events(tmp_path)) is False
    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    rows = store.entries()
    assert len(rows) == 1 and rows[0]["dish"] == "西红柿炒鸡蛋"
    assert rows[0]["source"] == "voice"
    assert store.verify()["ok"] is True


def test_patrol_page_answers_diet_query_but_chatter_stays_only_output(tmp_path):
    ui = _make_ui()
    ui.page = "patrol"
    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    store.log_meal("西红柿炒鸡蛋", 2.0, source="voice")
    q = queue.Queue()
    spoken: list[str] = []
    state = {"i": 0}
    seq = ["今天营养怎么样", "今天天气不错"]

    def live():
        if state["i"] < len(seq) and state["i"] <= len(spoken):
            q.put(seq[state["i"]])
            state["i"] += 1
        return None

    def done():
        ev = [e.get("event") for e in _events(tmp_path)]
        return "voice_heard" in ev and any("今天已记1顿" in s for s in spoken)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, need_exit=done,
        **_kwargs(tmp_path, live_frame_fn=live, voice_queue=q,
                  sinks={"voice_callout": spoken.append,
                         "log_only": lambda m: None}),
    )
    assert ui.page == "patrol"  # 饮食查询不改页
    assert any("今天已记1顿" in s for s in spoken), spoken
    # 闲聊没被当成命令播报，仍只写 voice_heard
    assert any(e.get("event") == "voice_heard" and e.get("text") == "今天天气不错"
               for e in _events(tmp_path))
    assert not any("天气" in s for s in spoken)


# ---------------------------------------------------------------- UI 渲染

def test_today_strip_only_when_meals_and_does_not_cover_cta(tmp_path):
    ui = _recipe_ui()
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert not any("今日粗估" in t for t in texts)

    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    rec = store.log_meal("西红柿炒鸡蛋", 2.0, source="voice")
    sm = store.summary()
    assert sm["meals"] == 1
    ui.diet_summary = sm
    ui.render()
    canvas = ui._disp.last
    strip = [t for t in canvas.texts if "今日粗估" in t[2]]
    assert len(strip) == 1
    x, y, text, color, scale = strip[0]
    assert "千卡" in text and "蛋白" in text and "蔬菜" in text
    # CRO 可读性修复：0.50 → 0.58（2.4" 屏与实时徽标同级），且宽度不溢出条带
    assert scale == 0.58 and color == board_ui.ACCENT
    assert ui._text_width(text, scale) <= 368 - 16 - 8
    # 位于左侧 368×276 实时台面内、底部食材条上方（不遮主 CTA 按钮）
    assert 16 <= x < 16 + 368
    assert 48 <= y < 48 + 276 - 30
    # 主 CTA 按钮矩形仍完整、在底栏；今日条在它上方不重叠
    cta = ui.button_rects().get("recipe_step") or ui.button_rects().get("pool_confirm")
    assert cta and cta[1] >= 360
    assert y + 24 <= cta[1]
    # 记录数值来自粗估，不是精确承诺
    assert rec["nutrition"]["confidence"] == "estimated"
    assert "estimate" in rec["nutrition"]["confidence"]


def test_empty_recipe_home_mentions_kai_fan_discoverability(tmp_path):
    ui = _make_ui()
    ui.page = "recipe"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    joined = "\n".join(texts)
    assert "开饭" in joined and "记饮食" in joined


# ---------------------------------------------------------------- 启动/坏文件

def test_startup_loads_existing_diet_log(tmp_path):
    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    store.log_meal("西红柿炒鸡蛋", 2.0, source="voice")
    ui = _make_ui()
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        **_kwargs(tmp_path, rounds=1, live_interval=0, live_frame_fn=lambda: None),
    )
    assert ui.diet_summary is not None and ui.diet_summary["meals"] == 1
    loaded = [e for e in _events(tmp_path) if e.get("event") == "diet_loaded"]
    assert loaded and loaded[0]["chain_ok"] is True
    assert loaded[0]["meals_today"] == 1 and loaded[0]["entries"] == 1


def test_corrupt_diet_log_rejected_on_startup_and_voice_errors_safely(tmp_path):
    log = tmp_path / "diet_log.jsonl"
    store = diet_memory.DietMemory(log)
    store.log_meal("西红柿炒鸡蛋", 2.0, source="voice")
    # 篡改记录数值 → 哈希链断裂
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x]
    rows[0]["servings"] = 9
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                   encoding="utf-8")
    ui = _make_ui()
    q = queue.Queue()
    spoken: list[str] = []
    q.put("今天营养怎么样")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: any("校验没通过" in s for s in spoken),
        **_kwargs(tmp_path, live_frame_fn=lambda: None, voice_queue=q,
                  sinks={"voice_callout": spoken.append,
                         "log_only": lambda m: None}),
    )
    assert ui.diet_summary is None  # 坏文件不显示旧数字
    ev = _events(tmp_path)
    assert any(e.get("event") == "diet_load_failed" for e in ev)
    assert not any(e.get("event") == "diet_loaded" and e.get("chain_ok") for e in ev)
    assert any("校验没通过" in s for s in spoken), spoken
    assert any(e.get("event") == "diet_error" and e.get("intent") == "diet_corrupt"
               for e in ev)
    # 拒读旧记录：没有按篡改后的份数汇总/播报
    assert not any("已记" in s or "9人份" in s for s in spoken)
    # 原始坏文件没有被继续改写
    assert any(json.loads(x).get("servings") == 9
               for x in log.read_text(encoding="utf-8").splitlines() if x)


# ---------------------------------------------------------------- 档案/偏好/食材

def test_profile_and_log_persist_across_restart_via_ui(tmp_path):
    ui = _recipe_ui()
    spoken = _run_with_turns(
        tmp_path, ui, ["加一个老人", "记一下这顿 西红柿炒鸡蛋"],
        expect_end=lambda spoken, ui: any("记下了" in s for s in spoken))
    assert any("已加上老人" in s for s in spoken), spoken
    assert ui.diet_summary is not None
    labels = "、".join(ui.diet_summary.get("profile_labels") or [])
    assert "老年人" in labels

    # 重启：新 UI 同 log_path 自动恢复档案与今日记录
    ui2 = _make_ui()
    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True},
        **_kwargs(tmp_path, rounds=1, live_interval=0, live_frame_fn=lambda: None),
    )
    assert ui2.diet_summary is not None
    assert ui2.diet_summary["meals"] == 1
    assert "老年人" in "、".join(ui2.diet_summary.get("profile_labels") or [])
    audit = AuditLog(tmp_path / "audit.jsonl").entries()
    actions = [e["action"] for e in audit if e["kind"] == "diet"]
    assert actions == ["profile", "log"]


def test_gap_recommendation_uses_ui_pool_and_avoids_preferences(tmp_path):
    ui = _recipe_ui()
    ui.preferences.add(avoid_ingredients=["豆腐"])
    spoken = _run_with_turns(
        tmp_path, ui,
        ["记一下这顿 西红柿炒鸡蛋", "还能吃什么"],
        expect_end=lambda spoken, ui: any("按今天的缺口" in s for s in spoken))
    gap = [s for s in spoken if "按今天的缺口" in s][-1]
    # 忌口豆腐不能在推荐里
    assert "豆腐" not in gap
    # 食材齐的菜应优先展示（池里有 青菜/豆腐/西红柿/鸡蛋）
    assert "食材齐" in gap or "青菜" in gap or "西红柿" in gap


def test_diet_voice_does_not_steal_existing_commands(tmp_path):
    ui = _recipe_ui()
    ui.preferences.add(avoid_tags=["辣"])
    q = queue.Queue()
    spoken: list[str] = []
    state = {"i": 0}
    seq = ["今天吃什么", "换一道", "我不吃辣"]

    def live():
        if state["i"] < len(seq) and state["i"] <= len(spoken):
            q.put(seq[state["i"]])
            state["i"] += 1
        return None

    def done():
        ev = _events(tmp_path)
        return ("voice_choice" in " ".join(e.get("event", "") for e in ev)
                or len(spoken) >= 2) and state["i"] == 3

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, need_exit=done,
        **_kwargs(tmp_path, live_frame_fn=live, voice_queue=q,
                  sinks={"voice_callout": spoken.append,
                         "log_only": lambda m: None}),
    )
    events = _events(tmp_path)
    diet_actions = {"diet_logged", "diet_query", "diet_gap_recommend",
                    "diet_corrected", "diet_cleared", "diet_profile_updated",
                    "diet_log_blocked", "diet_error"}
    assert not any(e.get("event") in diet_actions for e in events)
    # 偏好口令仍由既有偏好逻辑处理（不是饮食对话）
    assert ui.preferences.filters()["avoid_tags"] == ("辣",)


def test_audit_page_shows_diet_kind_and_filter_label(tmp_path):
    ui = _recipe_ui()
    _run_with_turns(tmp_path, ui, ["记一下这顿 西红柿炒鸡蛋"],
                    expect_end=lambda spoken, ui: any("记下了" in s for s in spoken))
    ui2 = _make_ui()
    ui2.set_audit_store(tmp_path / "audit.jsonl")
    ui2.page = "audit"
    assert board_ui.AUDIT_KIND_LABELS.get("diet") == "饮食"
    assert "diet" in board_ui.AUDIT_FILTERS
    ui2.audit_filter = "diet"
    items = ui2.audit_filtered()
    assert len(items) == 1 and items[0]["kind"] == "diet"
    ui2.render()
    texts = [t[2] for t in ui2._disp.last.texts]
    assert any("饮食" in t for t in texts)
    assert any("记下这顿" in t for t in texts)

def test_corrupt_log_recovered_only_by_explicit_clear(tmp_path):
    log = tmp_path / "diet_log.jsonl"
    store = diet_memory.DietMemory(log)
    store.log_meal("西红柿炒鸡蛋", 2.0, source="voice")
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x]
    rows[0]["servings"] = 9
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                   encoding="utf-8")
    ui = _make_ui()
    spoken = _run_with_turns(
        tmp_path, ui, ["清空饮食记录", "记一下这顿 西红柿炒鸡蛋"],
        expect_end=lambda spoken, ui: any("记下了" in s for s in spoken))
    assert any("已清空饮食记录" in s for s in spoken), spoken
    assert any("记下了：西红柿炒鸡蛋" in s for s in spoken), spoken
    fresh = diet_memory.DietMemory(log)
    assert fresh.verify()["ok"] is True
    assert len(fresh.entries()) == 1 and fresh.entries()[0]["servings"] == 2
    assert ui.diet_summary is not None and ui.diet_summary["meals"] == 1


def test_patrol_manual_voice_button_answers_diet_query(tmp_path):
    ui = _make_ui()
    ui.page = "patrol"
    store = diet_memory.DietMemory(tmp_path / "diet_log.jsonl")
    store.log_meal("西红柿炒鸡蛋", 2.0, source="voice")
    spoken: list[str] = []
    state = {"pressed": False}

    def live():
        if not state["pressed"]:
            rect = ui.button_rects().get("voice_btn")
            assert rect is not None
            x, y = rect[0] + 2, rect[1] + 2
            ui._touch.events.extend([(x, y, True), (x, y, False)])
            state["pressed"] = True
        return None

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: any("今天已记1顿" in s for s in spoken),
        **_kwargs(tmp_path, live_frame_fn=live,
                  listen_fn=lambda on_tick=None: "今天营养怎么样",
                  sinks={"voice_callout": spoken.append,
                         "log_only": lambda m: None}),
    )
    assert ui.page == "patrol"
    assert any("今天已记1顿" in s for s in spoken), spoken
    assert any(e.get("event") == "diet_query" and e.get("manual") is True
               for e in _events(tmp_path))


def test_audit_diet_visual_cro_fixes(tmp_path):
    ui = _recipe_ui()
    _run_with_turns(tmp_path, ui, ["记一下这顿 西红柿炒鸡蛋"],
                    expect_end=lambda spoken, ui: any("记下了" in s for s in spoken))
    ui2 = _make_ui()
    ui2.set_audit_store(tmp_path / "audit.jsonl")
    ui2.page = "audit"
    ui2.audit_filter = "diet"
    ui2.render()
    texts = [t[2] for t in ui2._disp.last.texts]
    # 饮食事件没有照片：明确说明是纯文本记忆，不显示误导性的“缺照片”
    assert any("饮食记录不含照片" in t for t in texts)
    assert any(t == "食" for t in texts)
    assert board_ui.AUDIT_KIND_COLORS["diet"] == board_ui.PURPLE
    # 空筛选：给出下一步动作，而不是通用巡检/做菜空态
    ui3 = _make_ui()
    ui3.set_audit_store(tmp_path / "audit.jsonl")
    ui3.page = "audit"
    ui3.audit_filter = "diet"
    ui3.audit_entries = [e for e in ui3.audit_entries if e.get("kind") != "diet"]
    ui3.render()
    empty_texts = "".join(t[2] for t in ui3._disp.last.texts)
    assert "还没有饮食记录" in empty_texts and "开饭" in empty_texts
