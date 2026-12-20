#!/usr/bin/env python3
"""统一食材池 UI 闭环测试：相机实时 + 手机补图 + 随口说 → 确认页 → 推荐。

覆盖本轮 SOTA 交互审计的 5 个关键场景：
- 空状态两按钮（手机补图 / 随口说）与 ≥44px 热区；
- 相机实时画面变化才识别、并入来源 camera、同画面不重复烧模型；
- 手机/口述/相机跨来源去重合并，保留来源；用户确认前绝不推荐；
- 点 chip 去掉误识别/已用完食材后确认只推荐剩余；推荐后可「改食材」重算；
- 语音闲聊/否定/失败、相机失败、空池确认都被诚实拦截，不伪造。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, camera  # noqa: E402
from kitchen.ingredient_pool import (IngredientPool,  # noqa: E402
                                     parse_spoken_ingredients)
from kitchen.state import KitchenState  # noqa: E402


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


class _LoadedImg:
    def __init__(self, path):
        self.path = path
        self.size = (640, 480)

    def resize(self, w, h):
        return self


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
        return _LoadedImg(path) if Path(path).exists() else None


class _Disp:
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


def _make_ui(tmp_path):
    touch = _Touch()
    disp = _Disp()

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


def _events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _img(path: Path, color) -> str:
    """生成两张「视觉差异明显」的假帧（相机换角度/换食材）。"""
    im = Image.new("RGB", (48, 48), color)
    im.save(path, format="JPEG")
    return str(path)


def _dish(name="西红柿炒鸡蛋"):
    return {"name": name, "mins": 10, "needs": ["西红柿", "鸡蛋"],
            "missing": [], "steps": ["切西红柿", "炒鸡蛋"]}


def test_parse_spoken_variants():
    assert parse_spoken_ingredients("还有西红柿、鸡蛋") == ["西红柿", "鸡蛋"]
    assert parse_spoken_ingredients("有西红柿和鸡蛋。") == ["西红柿", "鸡蛋"]
    assert parse_spoken_ingredients("两个土豆和一点青菜") == ["土豆", "青菜"]
    assert parse_spoken_ingredients("还有番茄") == ["西红柿"]       # 别名归一
    assert parse_spoken_ingredients("没有鸡蛋，只有西红柿") == ["西红柿"]  # 否定分句跳过
    assert parse_spoken_ingredients("今天天气不错") == []          # 闲聊不猜
    assert parse_spoken_ingredients("") == []
    assert parse_spoken_ingredients("还有秋葵吗") == ["秋葵"]       # 菜谱库词表覆盖


def test_pool_source_union_toggle_and_snapshot():
    p = IngredientPool()
    assert p.add(["番茄", "鸡蛋"], "camera") == ["西红柿", "鸡蛋"]
    assert p.add(["西红柿"], "voice") == []                       # 已存在不重复新增
    assert p.sources_of("西红柿") == ["camera", "voice"]
    assert p.add(["鸡蛋"], "phone") == []
    assert p.sources_of("鸡蛋") == ["camera", "phone"]
    assert p.source_summary() == "相机2 · 手机1 · 口述1"
    assert p.toggle("西红柿") is False
    assert p.active_names() == ["鸡蛋"] and p.excluded_names() == ["西红柿"]
    assert p.toggle("西红柿") is True and p.active_names() == ["西红柿", "鸡蛋"]
    snap = p.snapshot()
    assert snap["items"][0] == {"name": "西红柿", "sources": ["camera", "voice"],
                                "excluded": False}


def test_live_camera_realtime_merges_and_skips_same_scene(tmp_path):
    ui, touch = _make_ui(tmp_path)
    f1 = _img(tmp_path / "f1.jpg", (200, 30, 30))
    f2 = _img(tmp_path / "f2.jpg", (30, 200, 30))
    f3 = str(tmp_path / "f3.jpg")
    Path(f3).write_bytes(Path(f2).read_bytes())                  # 同画面不同文件名
    seq = [f1, f1, f2, f2, f3, f3]
    grabs = {"i": 0}
    rec_calls = []

    def live_frame_fn():
        i = grabs["i"]
        grabs["i"] += 1
        return seq[min(i, len(seq) - 1)]

    def recognize(path):
        rec_calls.append(path)
        if Path(path).name == "f1.jpg":
            return {"ingredients": ["西红柿"], "notes": ""}
        return {"ingredients": ["西红柿", "鸡蛋"], "notes": ""}

    ui.page = "recipe"
    t0 = time.time()

    def need_exit():
        return ("鸡蛋" in ui.pool.active_names()) or time.time() - t0 > 3.0

    board_ui.run_ui_loop(
        ui, lambda t: (_ for _ in ()).throw(AssertionError("不应走巡检抓帧")),
        lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0, live_interval=0.02,
        live_frame_fn=live_frame_fn, need_exit=need_exit,
        recognize_fn=recognize,
        sinks={"log_only": lambda m: None},
    )
    assert rec_calls == [f1, f2], rec_calls                   # 同画面（含 f3）不重复识别
    assert ui.pool.sources_of("西红柿") == ["camera"]
    assert ui.pool.sources_of("鸡蛋") == ["camera"]
    assert ui.pool_confirm and ui.recipe_confirmed is False
    ev = [e["event"] for e in _events(tmp_path)]
    assert ev.count("camera_recognized") == 2
    assert "camera_recognize_start" in ev


def test_unified_pool_camera_phone_voice_dedupe_then_confirm(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿"], "camera")                     # 相机先看到西红柿
    r = ui.button_rects()
    up_pt = (r["recipe_upload_btn"][0] + 2, r["recipe_upload_btn"][1] + 2)
    vo_pt = (r["recipe_voice_btn"][0] + 2, r["recipe_voice_btn"][1] + 2)
    ok_pt = (r["recipe_confirm"][0] + 2, r["recipe_confirm"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    recommended = []

    def recommend(ing):
        recommended.append(list(ing))
        return {"dishes": [_dish()], "message": ""}

    def collect(base):
        assert recommended == [], "确认前不能推荐"
        return {"ingredients": list(base) + ["鸡蛋"], "recognized": ["西红柿", "鸡蛋"],
                "added": 1, "sources": 1, "failed": 0}

    def listen(on_tick=None):
        assert recommended == [], "确认前不能推荐"
        if on_tick:
            on_tick("正在听… 2s")
        return "还有鸡蛋和青菜"

    touch.events = (_press(up_pt) + _press(up_pt) + _press(vo_pt)
                    + _press(ok_pt) + _press(ex_pt) + _press(ex_pt))
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, recommend_fn=recommend,
        request_upload_fn=lambda reason, dishes: None, collect_upload_fn=collect,
        listen_fn=listen,
    )
    assert recommended == [["西红柿", "鸡蛋", "青菜"]]
    assert ui.pool.sources_of("西红柿") == ["camera", "phone"]
    assert ui.pool.sources_of("鸡蛋") == ["phone", "voice"]
    assert ui.pool.sources_of("青菜") == ["voice"]
    assert ui.pool.source_summary() == "相机1 · 手机2 · 口述2"
    assert ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋"
    ev = [e["event"] for e in _events(tmp_path)]
    assert "upload_merged" in ev and "voice_added" in ev and "pool_confirmed" in ev


def test_edit_pool_after_recommend_recomputes(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    confirm_pt = (ui.button_rects()["recipe_confirm"][0] + 2,
                  ui.button_rects()["recipe_confirm"][1] + 2)
    # 计算推荐态「改食材」坐标（布局只随状态，不随内容）
    ui.set_dishes([_dish()])
    edit_pt = (ui.button_rects()["recipe_edit_pool"][0] + 2,
               ui.button_rects()["recipe_edit_pool"][1] + 2)
    ex_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    # 重置回确认页
    ui.pool = IngredientPool()
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    chips = ui.pool_chip_rects()
    chip_pt = (chips["西红柿"][0] + 4, chips["西红柿"][1] + 4)
    got = []

    def recommend(ing):
        got.append(list(ing))
        return {"dishes": [_dish("蛋汤")], "message": ""}

    touch.events = (_press(confirm_pt) + _press(edit_pt) + _press(chip_pt)
                    + _press(confirm_pt) + _press(ex_pt) + _press(ex_pt))
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, recommend_fn=recommend,
    )
    assert got == [["西红柿", "鸡蛋"], ["鸡蛋"]]
    assert ui.ingredients == ["鸡蛋"] and ui.pool.is_excluded("西红柿")
    ev = [e["event"] for e in _events(tmp_path)]
    assert "pool_edit" in ev and "pool_item_toggle" in ev
    assert ev.count("pool_confirmed") == 2


def test_voice_unrecognized_and_failure_are_honest(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    r = ui.button_rects()
    vo_pt = (r["recipe_voice_btn"][0] + 2, r["recipe_voice_btn"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    touch.events = _press(vo_pt) + _press(ex_pt) + _press(ex_pt)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        listen_fn=lambda on_tick=None: "今天天气不错",
    )
    assert ui.pool.all_names() == [] and not ui.pool_confirm
    assert "没听出食材" in ui.recipe_status
    assert set(ui.button_rects()) >= {"recipe_upload_btn", "recipe_voice_btn"}
    assert any(e["event"] == "voice_empty" for e in _events(tmp_path))

    ui2, touch2 = _make_ui(tmp_path / "b")
    (tmp_path / "b").mkdir(exist_ok=True)
    ui2.page = "recipe"
    vo2 = (ui2.button_rects()["recipe_voice_btn"][0] + 2,
           ui2.button_rects()["recipe_voice_btn"][1] + 2)
    ex2 = (ui2.button_rects()["exit"][0] + 2, ui2.button_rects()["exit"][1] + 2)
    touch2.events = _press(vo2) + _press(ex2) + _press(ex2)

    def boom(on_tick=None):
        raise RuntimeError("asr down")

    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "b" / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None}, listen_fn=boom,
    )
    assert ui2.pool.all_names() == []
    assert "语音识别失败" in ui2.recipe_status
    assert any(e["event"] == "voice_failed" for e in _events(tmp_path / "b"))


def test_confirm_blocked_when_all_pool_items_excluded(tmp_path):
    ui, touch = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿"], "camera")
    chip = ui.pool_chip_rects()["西红柿"]
    chip_pt = (chip[0] + 4, chip[1] + 4)
    ok_pt = (ui.button_rects()["recipe_confirm"][0] + 2,
             ui.button_rects()["recipe_confirm"][1] + 2)
    ex_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)
    calls = []
    touch.events = _press(chip_pt) + _press(ok_pt) + _press(ex_pt) + _press(ex_pt)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        recommend_fn=lambda ing: calls.append(list(ing)) or {"dishes": [], "message": ""},
    )
    assert calls == []
    assert ui.pool.is_excluded("西红柿") and ui.ingredients == []
    assert "至少留一样食材" in ui.recipe_status
    assert any(e["event"] == "pool_confirm_blocked" for e in _events(tmp_path))


def test_camera_failure_is_honest_and_retries_after_scene_change(tmp_path):
    ui, touch = _make_ui(tmp_path)
    f1 = _img(tmp_path / "a.jpg", (220, 20, 20))
    f2 = _img(tmp_path / "b.jpg", (20, 20, 220))
    seq = [f1, f1, f1, f2, f2, f2]
    idx = {"i": 0}
    calls = []

    def live():
        i = idx["i"]
        idx["i"] += 1
        return seq[min(i, len(seq) - 1)]

    def recognize(path):
        calls.append(path)
        if Path(path).name == "a.jpg" and len(calls) == 1:
            raise RuntimeError("vlm timeout")
        return {"ingredients": ["鸡蛋"] if Path(path).name == "b.jpg" else [],
                "notes": ""}

    ui.page = "recipe"
    t0 = time.time()

    def need_exit():
        return ("鸡蛋" in ui.pool.active_names()) or time.time() - t0 > 3.0

    board_ui.run_ui_loop(
        ui, lambda t: (_ for _ in ()).throw(AssertionError("不应走巡检")),
        lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        live_interval=0.02, live_frame_fn=live, need_exit=need_exit,
        recognize_fn=recognize,
        sinks={"log_only": lambda m: None},
    )
    ev = [e["event"] for e in _events(tmp_path)]
    assert "camera_recognize_failed" in ev       # 失败如实记，不伪造食材
    assert "camera_recognized" in ev
    assert ui.pool.sources_of("鸡蛋") == ["camera"]
    assert ui.pool_confirm and ui.recipe_confirmed is False
    assert calls == [f1, f1, f2], calls          # 失败下一帧重试一次；成功后同画面不重复
