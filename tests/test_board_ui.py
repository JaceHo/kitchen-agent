#!/usr/bin/env python3
"""松果CAM 触屏 UI 测试（fake maix：布局/按钮命中/告警条/交互循环）。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from kitchen.events import Event  # noqa: E402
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
        self.saved = []

    def draw_rect(self, x, y, w, h, color, thickness=-1):
        self.rects.append((x, y, w, h, color))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, x, y, img):
        self.images.append((x, y, img))

    def save(self, path):
        self.saved.append(str(path))
        Path(path).write_bytes(b"fake")


class _LoadedImg:
    def __init__(self, path):
        self.path = path
        self.size = (640, 480)

    def resize(self, w, h):
        self.resized = (w, h)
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
    def __init__(self):
        self.shown = 0

    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        self.shown += 1
        self.last = c


class _Touch:
    def __init__(self):
        self.events = []

    def read(self):
        if self.events:
            return self.events.pop(0)
        return (0, 0, False)


class _Maix:
    def __init__(self):
        self.display = type("D", (), {"Display": lambda self: _Disp()})()
        self.touch = _Touch()

    def modules(self):
        disp = _Disp()
        touch = self.touch

        class Display:
            @staticmethod
            def Display():
                return disp

        class Touchscreen:
            @staticmethod
            def TouchScreen():
                return touch

        return Display, _ImageMod, Touchscreen, None


def _make_ui(tmp_path, events=None):
    fake = _Maix()
    ui = board_ui.KitchenUI(_maix=(fake.modules()[0], _ImageMod, fake.modules()[2], None))
    ui._ensure()
    ui._touch = fake.touch
    if events:
        fake.touch.events = list(events)
    return ui, fake


def test_ui_renders_status_and_buttons(tmp_path):
    ui, fake = _make_ui(tmp_path)
    ui.render()
    canvas = ui._disp.last
    assert ui.w == 640 and ui.h == 480
    texts = [t[2] for t in canvas.texts]
    assert "KitchenAgent" in texts and "退出" in texts
    assert "立即巡检" in texts and "我在这里" in texts
    assert "切到离家" in texts and "模式：在家" in texts
    rects = ui.button_rects()
    assert set(rects) == {"exit", "page", "patrol", "toggle_mode", "ack"}
    assert "菜谱" in texts
    assert ui.hit((rects["patrol"][0] + 5, rects["patrol"][1] + 5)) == "patrol"
    assert ui.hit((rects["exit"][0] + 5, rects["exit"][1] + 5)) == "exit"
    assert ui.hit((5, 300)) is None


def test_ui_report_preview_alert_and_snapshot(tmp_path):
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"fakejpeg")
    ui, _ = _make_ui(tmp_path)
    rep = {"ts": time.time(), "risk": "danger", "summary": "灶台明火离人，请立即查看",
           "detail": [{"target_label": "灶台", "summary": "明火", "normal": False}]}
    ui.set_report(rep, frame=str(frame), state=KitchenState(mode="away"))
    ui.render()
    c = ui._disp.last
    texts = [t[2] for t in c.texts]
    assert "危险" in texts and "模式：离家" in texts
    assert any("灶台明火离人" in t for t in texts)
    assert any("[!] 灶台" in t for t in texts)
    assert c.images, "实拍帧应画进预览"
    assert c.images[0][2].resized[0] <= 320

    assert ui.alert_sink("灶台 明火离人 高") is True
    c2 = ui._disp.last
    assert any("灶台 明火离人 高" in t[2] for t in c2.texts)
    snap = tmp_path / "ui.png"
    assert ui.snapshot(snap) is True and snap.exists()


def test_ui_touch_rising_edge(tmp_path):
    ui, fake = _make_ui(tmp_path)
    fake.touch.events = [(10, 20, True), (10, 20, True), (10, 20, False), (30, 40, True)]
    assert ui.consume_touch() == (10, 20)
    assert ui.consume_touch() is None          # 持续按住不重复触发
    assert ui.consume_touch() is None          # 抬起
    assert ui.consume_touch() == (30, 40)


def test_round_capture_reuses_frame_per_round(tmp_path):
    calls = []

    def inner(target):
        calls.append(target["id"])
        return f"/tmp/{target['id']}.jpg"

    rc = board_ui._RoundCapture(inner)
    assert rc({"id": "stove"}) == "/tmp/stove.jpg"
    assert rc({"id": "sink"}) == "/tmp/stove.jpg"    # 同轮复用
    assert calls == ["stove"]
    rc.next_round()
    assert rc({"id": "sink"}) == "/tmp/sink.jpg"
    assert calls == ["stove", "sink"]


def test_run_ui_loop_one_round_and_screens(tmp_path):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    caps = []

    def capture(target):
        caps.append(target["id"])
        return str(frame)

    def analyze(path):
        return {"scene": "灶台", "normal": True, "hazards": [], "summary": "无异常",
                "confidence": "高", "person_present": True}

    targets = [{"id": "stove", "label": "灶台"}, {"id": "sink", "label": "水槽"}]
    rep = board_ui.run_ui_loop(
        ui, capture, analyze, targets=targets,
        log_path=str(tmp_path / "events.jsonl"), state=KitchenState(mode="home"),
        mode="home", interval=0, rounds=1,
        sinks={"screen_alert": ui.alert_sink, "log_only": lambda m: None},
        snapshot_path=str(tmp_path / "ui.png"),
    )
    assert rep["points"] == 2
    assert len(caps) == 1                       # 一轮只实拍一次（预热一次）
    assert ui.frame_path == str(frame)
    assert (tmp_path / "events.jsonl").exists()
    assert (tmp_path / "ui.png").exists()


def test_run_ui_loop_buttons_toggle_ack_exit(tmp_path):
    ui, _ = _make_ui(tmp_path)
    rects = ui.button_rects()
    tp = (rects["toggle_mode"][0] + 2, rects["toggle_mode"][1] + 2)
    ap = (rects["ack"][0] + 2, rects["ack"][1] + 2)
    xp = (rects["exit"][0] + 2, rects["exit"][1] + 2)
    ui._touch.events = [
        (tp[0], tp[1], True), (tp[0], tp[1], False),
        (ap[0], ap[1], True), (ap[0], ap[1], False),
        (xp[0], xp[1], True), (xp[0], xp[1], False),
    ]
    st = KitchenState(mode="home")
    latest = {}
    board_ui.run_ui_loop(
        ui, lambda t: str(tmp_path / "f.jpg"), lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}], state=st,
        mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        on_state=lambda x: latest.update(st=x),
    )
    assert ui.mode == "away" and st.mode == "away"
    assert latest["st"].acked_until > time.time()
    assert any("我在这里" in t[2] or "已确认" in t[2] for t in ui._disp.last.texts)
    assert ui._disp.shown > 0


def test_recipe_page_render_and_step_flow(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    rects = ui.button_rects()
    assert set(rects) == {"exit", "page", "recipe_scan", "recipe_step", "recipe_next_dish"}
    frame = tmp_path / "dish.jpg"
    frame.write_bytes(b"fake")
    dishes = [
        {"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
         "steps": ["西红柿切块", "鸡蛋打散炒熟盛出", "合炒调味出锅"], "missing": []},
        {"name": "鸡蛋汤", "mins": 8, "needs": ["鸡蛋"],
         "steps": ["水烧开", "淋蛋液调味"], "missing": []},
    ]
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=str(frame))
    ui.render()
    c = ui._disp.last
    texts = [t[2] for t in c.texts]
    assert any("今晚吃什么" in t for t in texts)
    assert any("拍一下盘点" in t for t in texts)
    assert any("开始教学" in t for t in texts)
    assert any("推荐 1/2：西红柿炒鸡蛋" in t for t in texts)
    assert any("西红柿、鸡蛋" in t for t in texts)
    assert c.images, "菜谱帧应画进预览"

    ui.cook_next()                       # 开始教学 → 第 1 步
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "第 1/3 步" in texts and any("西红柿切块" in t for t in texts)
    ui.cook_next()
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "第 2/3 步" in texts
    assert any("下一步" in t for t in texts)

    ui.next_dish()
    assert ui.dish_idx == 1 and ui.cook is None
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("推荐 2/2：鸡蛋汤" in t for t in texts)
    assert any("开始教学" in t for t in texts)


def test_recipe_page_empty_library_shows_message(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["拖鞋"], [], "家里这些暂时凑不出一道菜，常见的还差：鸡蛋。")
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("没找到能做的菜" in t for t in texts)
    assert any("还差：鸡蛋" in t for t in texts)
    ui.cook_next()
    assert "先「拍一下盘点」" in ui.recipe_status


def test_run_ui_loop_recipe_entry_scan_step_exit(tmp_path):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    seen = {"caps": [], "rec": []}

    def capture(target):
        seen["caps"].append(target["id"])
        return str(frame)

    def recognize(path):
        seen["rec"].append(path)
        return {"ingredients": ["西红柿", "鸡蛋"], "notes": ""}

    def recommend(ing):
        seen["ingredients"] = list(ing)
        return {"dishes": [{"name": "西红柿炒鸡蛋", "mins": 10,
                            "needs": ["西红柿", "鸡蛋"], "missing": [],
                            "steps": ["切西红柿", "炒鸡蛋"]}],
                "message": ""}

    ui._ensure()
    r = ui.button_rects()
    page_pt = (r["page"][0] + 2, r["page"][1] + 2)
    ui.page = "recipe"
    r = ui.button_rects()
    scan_pt = (r["recipe_scan"][0] + 2, r["recipe_scan"][1] + 2)
    step_pt = (r["recipe_step"][0] + 2, r["recipe_step"][1] + 2)
    ui.page = "patrol"
    exit_pt = (r["exit"][0] + 2, r["exit"][1] + 2)

    def press(pt):
        return [(pt[0], pt[1], True), (pt[0], pt[1], False)]

    ui._touch.events = [] + press(page_pt) + press(scan_pt) + press(step_pt) + press(exit_pt)
    board_ui.run_ui_loop(
        ui, capture, lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0, sinks={"log_only": lambda m: None},
        recognize_fn=recognize, recommend_fn=recommend,
    )
    assert ui.page == "recipe"
    assert seen["caps"] == ["stove", "stove"] and seen["rec"] == [str(frame)]
    assert seen["ingredients"] == ["西红柿", "鸡蛋"]
    assert ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋"
    assert ui.cook is not None and ui.cook_idx == 1
    assert ui.cook_step == "切西红柿"
