#!/usr/bin/env python3
"""共享全局食材池测试：管理台 editor、板端烹饪、手机补图、随口说共用 pantry.json。

覆盖：
- `pantry_store` 原子写/别名归一/来源叠加/备注/移除/坏文件恢复；
- 管理台维护的家里食材本 → 板端启动/进入烹饪自动载入（不再每次从零开始）；
- 板端口述「还有土豆」写入共享本，管理台立即可见，下一轮烹饪仍复用；
- 板端口述「没有鸡蛋」从共享本移除，不再被下一轮/相机带回；
- 手机补图收下识别结果写回共享本，来源保留 phone。
"""
from __future__ import annotations

import json
import queue
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, pantry_store  # noqa: E402
from kitchen.console import ConsoleApp  # noqa: E402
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


def _make_ui():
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


def _run(ui, tmp_path, **kw):
    kw.setdefault("state", KitchenState(mode="home"))
    kw.setdefault("mode", "home")
    kw.setdefault("interval", 999)
    kw.setdefault("rounds", 0)
    kw.setdefault("sinks", {"log_only": lambda m: None})
    return board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, targets=[{"id": "stove"}],
        log_path=str(tmp_path / "events.jsonl"), **kw)


def test_pantry_store_atomic_normalize_source_and_bad_file(tmp_path):
    path = tmp_path / "pantry.json"
    out = pantry_store.add_items(path, "番茄，鸡蛋、西红柿", source="manual", now=100.0)
    assert out["ok"] and out["added"] == ["西红柿", "鸡蛋"]

    out = pantry_store.add_items(path, ["西红柿", "土豆"], source="phone", now=101.0)
    assert out["added"] == ["土豆"] and out["updated"] == ["西红柿"]
    items = {x["name"]: x for x in pantry_store.load_items(path)}
    assert set(items) == {"西红柿", "鸡蛋", "土豆"}
    assert items["西红柿"]["source"] == "manual+phone"

    out = pantry_store.update_note(path, "西红柿", note="还剩 2 个", now=102.0)
    assert out["ok"] and out["item"]["note"] == "还剩 2 个"
    out = pantry_store.remove_item(path, "鸡蛋", now=103.0)
    assert out["ok"] and out["count"] == 2
    out = pantry_store.remove_item(path, "鸡蛋", now=104.0)
    assert out["ok"] is False

    # 断电半写/坏 JSON 不崩，下一次写入可恢复成合法共享食材本
    path.write_text("{bad json", encoding="utf-8")
    assert pantry_store.load_items(path) == []
    out = pantry_store.add_items(path, "青椒", source="voice", now=105.0)
    assert out["ok"] and [x["name"] for x in pantry_store.load_items(path)] == ["青椒"]


def test_admin_pantry_loaded_into_cooking_and_voice_syncs_back(tmp_path):
    path = tmp_path / "pantry.json"
    console = ConsoleApp(tmp_path, now_fn=lambda: 1000.0)
    out = console.pantry_add("番茄、鸡蛋", source="manual", note="冰箱里")
    assert out["ok"] and out["added"] == ["西红柿", "鸡蛋"]

    # 1) 板端启动即载入管理台共享食材本（无需重新拍照/口述）
    ui, _ = _make_ui()
    _run(ui, tmp_path, need_exit=lambda: True)
    assert ui.pool.active_names() == ["西红柿", "鸡蛋"]
    assert ui.pool.sources_of("西红柿") == ["manual"]
    assert ui.pool_confirm and ui.recipe_confirmed is False
    assert "已载入家里食材本" in ui.recipe_status
    assert any(e["event"] == "pantry_loaded" for e in _events(tmp_path))

    # 2) 下次进入烹饪并通过常驻语音说「还有土豆」→ 共享本回写、管理台可见
    ui2, _ = _make_ui()
    q = queue.Queue()
    q.put("烹饪模式")
    q.put("还有土豆")
    _run(ui2, tmp_path, voice_queue=q, need_exit=lambda: q.empty(),
         live_interval=0)
    assert ui2.page == "recipe"
    assert set(ui2.pool.active_names()) == {"西红柿", "鸡蛋", "土豆"}
    assert ui2.pool.sources_of("土豆") == ["voice"]
    items = {x["name"]: x for x in console.pantry_payload()["items"]}
    assert items["土豆"]["source"] == "voice"
    assert items["西红柿"]["source"] == "manual"
    assert items["西红柿"]["note"] == "冰箱里"  # 共享写不丢管理台备注
    ev = [e["event"] for e in _events(tmp_path)]
    assert "pantry_loaded" in ev and "voice_added" in ev

    # 3) 语音「没有鸡蛋」→ 从全局本移除，下一次启动不再带回
    ui3, _ = _make_ui()
    q2 = queue.Queue()
    q2.put("烹饪模式")
    q2.put("没有鸡蛋")
    _run(ui3, tmp_path, voice_queue=q2, need_exit=lambda: q2.empty(),
         live_interval=0)
    names = {x["name"] for x in console.pantry_payload()["items"]}
    assert "鸡蛋" not in names and {"西红柿", "土豆"} <= names
    assert "鸡蛋" not in ui3.pool.active_names()

    ui4, _ = _make_ui()
    _run(ui4, tmp_path, need_exit=lambda: True)
    assert "鸡蛋" not in ui4.pool.active_names()
    assert {"西红柿", "土豆"} <= set(ui4.pool.active_names())


def test_phone_capture_recognized_ingredients_write_shared_pantry(tmp_path):
    path = tmp_path / "pantry.json"
    pantry_store.add_items(path, ["西红柿"], source="manual", now=10.0)
    console = ConsoleApp(tmp_path, now_fn=lambda: 20.0)

    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.bind_pantry(str(path))
    ui.sync_from_pantry_items(pantry_store.load_items(path), replace=True)
    ui.pool_confirm = True
    r = ui.button_rects()
    up_pt = (r["recipe_upload_btn"][0] + 2, r["recipe_upload_btn"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    touch.events = _press(up_pt) + _press(up_pt) + _press(ex_pt) + _press(ex_pt)

    calls = []

    def collect(base):
        calls.append(list(base))
        return {"ingredients": list(base) + ["青椒"], "recognized": ["青椒"],
                "added": 1, "sources": 1, "failed": 0}

    _run(ui, tmp_path, request_upload_fn=lambda reason, dishes: None,
         collect_upload_fn=collect, need_exit=lambda: len(calls) >= 1)

    assert calls and "西红柿" in calls[0]
    assert "青椒" in ui.pool.active_names()
    assert ui.pool.sources_of("青椒") == ["phone"]
    items = {x["name"]: x for x in console.pantry_payload()["items"]}
    assert items["青椒"]["source"] == "phone"
    assert items["西红柿"]["source"] == "manual"
    # 下一次启动仍可复用手机补图结果
    ui2, _ = _make_ui()
    _run(ui2, tmp_path, need_exit=lambda: True)
    assert {"西红柿", "青椒"} <= set(ui2.pool.active_names())
    ev = [e["event"] for e in _events(tmp_path)]
    assert "upload_merged" in ev and "pantry_loaded" in ev


def test_admin_edit_after_board_start_syncs_on_tab_entry(tmp_path):
    path = tmp_path / "pantry.json"
    pantry_store.add_items(path, ["西红柿"], source="manual", now=10.0)

    ui, touch = _make_ui()
    ui.page = "patrol"
    orig_read = touch.read
    calls = {"n": 0}

    def read():
        calls["n"] += 1
        if calls["n"] == 1:  # 板端运行中、点烹饪 Tab 前，管理台 editor 新增了「土豆」
            pantry_store.add_items(path, ["土豆"], source="manual", now=20.0)
        return orig_read()

    touch.read = read
    r = ui.button_rects()
    tab_pt = (r["tab_recipe"][0] + 2, r["tab_recipe"][1] + 2)
    ex_pt = (r["exit"][0] + 2, r["exit"][1] + 2)
    touch.events = _press(tab_pt) + _press(ex_pt) + _press(ex_pt)
    _run(ui, tmp_path, need_exit=lambda: False)
    assert ui.page == "recipe"
    assert {"西红柿", "土豆"} <= set(ui.pool.active_names())
    assert any(e["event"] == "pantry_synced" and e.get("source") == "tab"
               for e in _events(tmp_path))
