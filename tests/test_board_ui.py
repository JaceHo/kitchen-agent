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
        if x == 0 and y == 0 and w == self.w and h == self.h:
            # 每次 render 先整屏铺底：清掉上一帧的绘制记录
            self.texts.clear()
            self.rects.clear()
            self.images.clear()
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
    assert "灶灵" in texts and "退出" in texts
    assert "巡检" in texts and "烹饪" in texts
    assert "立即巡检" in texts and "我在这里" in texts
    assert "切到离开厨房" in texts and "模式：在家" in texts
    rects = ui.button_rects()
    assert set(rects) == {"exit", "tab_patrol", "tab_recipe", "voice_btn",
                          "patrol", "toggle_mode", "ack"}
    assert ui.hit((rects["tab_recipe"][0] + 5, rects["tab_recipe"][1] + 5)) == "tab_recipe"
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
    assert "危险" in texts and "模式：离开厨房" in texts
    assert any("灶台明火离人" in t for t in texts)
    assert any("[!] 灶台" in t for t in texts)
    assert c.images, "实拍帧应画进预览"
    # 巡检页与烹饪页统一相机优先几何：预览 368×276（57.5% 宽）
    assert c.images[0][2].resized == (368, 276)
    assert c.images[0][0:2] == (16, 58)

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


def test_live_preview_keeps_updating_while_patrol_is_slow(tmp_path):
    """启动巡检的 MAP/VLM 很慢时，主循环不能被阻塞：实时预览要持续刷新。

    真机 MAP 三目标实测 ~25s；若 patrol 同步跑，默认巡检页会一直停在
    静态/占位帧，等于回到「启动静态图」问题。
    """
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"j")
    live_hits_during = {"n": 0}
    state = {"analyzing": False}

    def slow_analyze(path):
        state["analyzing"] = True
        time.sleep(0.25)
        state["analyzing"] = False
        return {"normal": True, "hazards": [], "summary": "ok", "confidence": "高"}

    def live_frame():
        if state["analyzing"]:
            live_hits_during["n"] += 1
        return str(frame)

    rep = board_ui.run_ui_loop(
        ui, lambda t: str(frame), slow_analyze,
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"), state=KitchenState(mode="home"),
        mode="home", interval=0, rounds=1, sinks={},
        snapshot_path=str(tmp_path / "live.png"),
        live_interval=0.05, live_frame_fn=live_frame,
    )
    assert rep["points"] == 1
    assert live_hits_during["n"] >= 2, "巡检判定期间实时预览必须仍在刷帧"
    assert ui.live_frame == str(frame)
    assert (tmp_path / "live.png").exists()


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
        (xp[0], xp[1], True), (xp[0], xp[1], False),   # 二次确认退出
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


def test_exit_requires_second_tap(tmp_path):
    ui, _ = _make_ui(tmp_path)
    xp = ui.button_rects()["exit"]
    ui._touch.events = [(xp[0] + 2, xp[1] + 2, True), (xp[0] + 2, xp[1] + 2, False)]
    # 只点一次退出：进确认态，不退出；touch 队列耗尽后由 need_exit 结束循环
    board_ui.run_ui_loop(
        ui, lambda t: str(tmp_path / "f.jpg"), lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        need_exit=lambda: len(ui._touch.events) == 0,
        log_path=str(tmp_path / "events.jsonl"),
    )
    assert ui.exit_confirm is True
    assert any("确认退出" in t[2] for t in ui._disp.last.texts)
    ev = (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8")
    assert '"exit_armed"' in ev and '"exit"' not in ev


def test_recipe_page_empty_has_upload_and_voice_ctas(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    rects = ui.button_rects()
    assert set(rects) == {"exit", "tab_patrol", "tab_recipe", "voice_btn",
                          "recipe_upload_btn", "recipe_voice_btn"}
    assert rects["recipe_upload_btn"][3] >= 74      # 空状态两个大按钮
    assert rects["recipe_voice_btn"][3] >= 74
    assert rects["recipe_upload_btn"][2] >= 290
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("还没看到食材" in t for t in texts)
    assert any("手机补图" in t for t in texts)
    assert any("随口说" in t for t in texts)
    assert any("把食材放到镜头下" in t for t in texts)

    # 相机识别并入后进入食材池确认页：chips 可点、3 个动作按钮
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    assert ui.pool_confirm and set(ui.ingredients) == {"西红柿", "鸡蛋"}
    rects = ui.button_rects()
    assert {"recipe_confirm", "recipe_upload_btn", "recipe_voice_btn"} <= set(rects)
    chips = ui.pool_chip_rects()
    assert set(chips) == {"西红柿", "鸡蛋"}
    assert all(w >= 44 and h >= 44 for _, _, w, h in chips.values())  # 热区 ≥44
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("食材池（2）" in t for t in texts)
    assert "西红柿" in texts and "相机" in texts
    # 点 chip 可移除，再点恢复
    cx, cy, cw, ch = chips["西红柿"]
    assert ui.hit((cx + 4, cy + 4)) == "pool_chip:西红柿"
    assert ui.toggle_pool_item("西红柿") is False and ui.ingredients == ["鸡蛋"]
    assert ui.pool.source_summary() == "相机1"
    assert ui.toggle_pool_item("西红柿") is True and set(ui.ingredients) == {"西红柿", "鸡蛋"}

    ui.set_recipe(["拖鞋"], [], "家里这些暂时凑不出一道菜——没认出熟悉的食材（看到：拖鞋）。")
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("没找到能做的菜" in t for t in texts)
    assert "没认出熟悉的食材" in "".join(texts)
    ui.cook_next()
    assert "先确认食材" in ui.recipe_status


def test_recipe_page_dishes_and_cooking_mode(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    frame = tmp_path / "dish.jpg"
    frame.write_bytes(b"fake")
    dishes = [
        {"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
         "steps": ["西红柿切块", "鸡蛋打散炒熟盛出", "合炒调味出锅"], "missing": []},
        {"name": "鸡蛋汤", "mins": 8, "needs": ["鸡蛋"],
         "steps": ["水烧开", "淋蛋液调味"], "missing": []},
    ]
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=str(frame))
    rects = ui.button_rects()
    assert set(rects) == {"exit", "tab_patrol", "tab_recipe", "voice_btn",
                          "recipe_step", "recipe_next_dish", "recipe_edit_pool"}
    ui.render()
    c = ui._disp.last
    texts = [t[2] for t in c.texts]
    assert "灶台私厨" in texts
    assert any("西红柿炒鸡蛋" in t for t in texts)
    assert any("推荐 1/2" in t for t in texts)
    assert any("西红柿、鸡蛋" in t for t in texts)
    assert "开始教学" in texts and any("换一道 1/2" in t for t in texts) and "改食材" in texts
    assert c.images, "菜谱帧应画进预览"

    ui.cook_next()                       # 开始教学 → 第 1 步（做菜模式）
    rects = ui.button_rects()
    assert set(rects) == {"exit", "tab_patrol", "tab_recipe", "voice_btn",
                          "recipe_step", "recipe_repeat", "recipe_next_dish"}
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "第 1 / 3 步" in texts and any("西红柿切块" in t for t in texts)
    assert "下一步" in texts and "重做" in texts and "换一道" in texts
    # 做菜模式隐藏预览，把空间让给步骤大字
    assert not ui._disp.last.images

    ui.cook_next()
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "第 2 / 3 步" in texts
    ui.repeat_step()
    assert ui.cook_step == "鸡蛋打散炒熟盛出"

    ui.next_dish()
    assert ui.dish_idx == 1 and ui.cook is None
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("鸡蛋汤" in t for t in texts)
    assert any("推荐 2/2" in t for t in texts)
    assert "开始教学" in texts


def test_recipe_done_then_restart_works(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["鸡蛋"], [{"name": "鸡蛋汤", "mins": 8, "needs": ["鸡蛋"],
                             "steps": ["水烧开", "淋蛋液"], "missing": []}])
    ui.cook_next()
    ui.cook_next()
    ui.cook_next()                       # 完成
    assert ui.cook and ui.cook.done and "做好了" in ui.cook_step
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "再做一遍" in texts
    ui.cook_next()                       # 重开新会话 → 第 1 步
    assert ui.cook is not None and not ui.cook.done
    assert ui.cook_idx == 1 and ui.cook_step == "水烧开"


def test_run_ui_loop_recipe_voice_confirm_step_exit(tmp_path):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    seen = {"recommend": [], "ticks": []}

    def capture(target):
        return str(frame)

    def recommend(ing):
        seen["recommend"].append(list(ing))
        return {"dishes": [{"name": "西红柿炒鸡蛋", "mins": 10,
                            "needs": ["西红柿", "鸡蛋"], "missing": [],
                            "steps": ["切西红柿", "炒鸡蛋"]}],
                "message": ""}

    def listen(on_tick=None):
        if on_tick:
            on_tick("正在听…")
        return {"text": "还有西红柿、鸡蛋"}

    ui._ensure()
    page_pt = (ui.button_rects()["tab_recipe"][0] + 2,
               ui.button_rects()["tab_recipe"][1] + 2)
    ui.page = "recipe"
    r = ui.button_rects()
    voice_pt = (r["recipe_voice_btn"][0] + 2, r["recipe_voice_btn"][1] + 2)
    ui.page = "patrol"
    exit_pt = (ui.button_rects()["exit"][0] + 2, ui.button_rects()["exit"][1] + 2)

    def press(pt):
        return [(pt[0], pt[1], True), (pt[0], pt[1], False)]

    # 确认按钮与「开始教学/下一步」同一位置（底部最左），可连续点击
    ui.page = "recipe"
    ui.add_ingredients(["西红柿", "鸡蛋"], "voice")
    confirm_pt = (ui.button_rects()["recipe_confirm"][0] + 2,
                  ui.button_rects()["recipe_confirm"][1] + 2)
    ui.page = "patrol"
    ui.pool.clear()
    ui.ingredients = []
    ui.pool_confirm = False
    ui.recipe_confirmed = False
    ui._touch.events = (press(page_pt) + press(voice_pt) + press(confirm_pt)
                        + press(confirm_pt) + press(confirm_pt)
                        + press(exit_pt) + press(exit_pt))
    board_ui.run_ui_loop(
        ui, capture, lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=999, rounds=0, sinks={"log_only": lambda m: None},
        recommend_fn=recommend, listen_fn=listen,
    )
    assert ui.page == "recipe"
    assert seen["recommend"] == [["西红柿", "鸡蛋"]]  # 只在用户确认后调用一次
    assert ui.pool.sources_of("西红柿") == ["voice"]
    assert ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋"
    assert ui.cook is not None and ui.cook_idx == 2
    assert ui.cook_step == "炒鸡蛋"
    lines = [line for line in (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8").splitlines() if line]
    events_logged = [__import__("json").loads(x)["event"] for x in lines]
    assert "page_view" in events_logged and "voice_added" in events_logged
    assert "pool_confirmed" in events_logged
    assert "recipe_start" in events_logged and "recipe_next" in events_logged
    assert events_logged[-1] == "exit"


def test_live_frame_set_and_failure_keeps_previous(tmp_path):
    ui, _ = _make_ui(tmp_path)
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(b"a"); b.write_bytes(b"b")
    ui.set_live_frame(str(a), now=1.0)
    assert ui.live_frame == str(a) and ui.live_error == ""
    ui.set_live_frame(None, now=1.1, error="抓帧失败：CameraBusy")
    assert ui.live_frame == str(a), "失败保留上一帧，不闪黑屏"
    assert "CameraBusy" in ui.live_error


def test_cooking_mode_draws_live_preview_when_frame_set(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"x")
    dishes = [{"name": "酸辣土豆丝", "mins": 10, "needs": ["土豆"],
               "steps": ["土豆切丝泡水", "下锅翻炒"], "missing": []}]
    ui.set_recipe(["土豆"], dishes, frame=str(frame))
    ui.cook_next()
    # 无实时帧：做菜模式整屏大字（旧行为）
    ui._canvas.images.clear()
    ui.render()
    assert ui._canvas.images == [], "无实时帧时做菜模式不画预览"
    # 设实时帧：右侧画实时台面窗，步骤大字仍在
    ui.set_live_frame(str(frame), now=1.0)
    ui.render()
    assert len(ui._canvas.images) == 1, ui._canvas.images
    texts = [t[2] for t in ui._canvas.texts]
    assert "实时台面" in texts and any("土豆切丝" in t for t in texts), texts


def test_run_ui_loop_recipe_live_capture(tmp_path):
    ui, fake = _make_ui(tmp_path)
    live = tmp_path / "live.jpg"
    live.write_bytes(b"L")
    grabs = []

    def capture(target):
        raise AssertionError("recipe 实时抓帧应走 live_frame_fn，不碰巡检 capture")

    def live_frame_fn():
        grabs.append(1)
        return str(live)

    def analyze(path):
        return {"scene": "台面", "normal": True, "hazards": [], "summary": "ok",
                "confidence": "高", "person_present": True}

    # 进 recipe 页：注入一次 tab 点击，随后 need_exit 立刻停，控制只跑几轮
    tab_pt = (ui.button_rects()["tab_recipe"][0] + 2,
              ui.button_rects()["tab_recipe"][1] + 2)
    fake.touch.events = [(tab_pt[0], tab_pt[1], True)]
    stops = [False, False, False, True]  # 几轮后退出，给实时抓帧机会

    def need_exit():
        return stops.pop(0) if stops else True

    board_ui.run_ui_loop(
        ui, capture, analyze, targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "e.jsonl"), state=KitchenState(mode="home"),
        mode="home", interval=100, rounds=0, live_interval=0.01,
        live_frame_fn=live_frame_fn, need_exit=need_exit,
        sinks={"screen_alert": ui.alert_sink, "log_only": lambda m: None},
    )
    assert ui.page == "recipe", ui.page
    assert grabs and ui.live_frame == str(live), (grabs, ui.live_frame)

def test_recipe_layout_preview_is_main_view_and_text_rail_narrow(tmp_path):
    """SOTA 边缘屏布局：烹饪页 4:3 实时台面是主视图（≥55% 宽），文字/食材池只占右侧窄栏。"""
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    live = tmp_path / "live.jpg"
    live.write_bytes(b"L")
    ui.set_live_frame(str(live), now=1.0)
    dishes = [{"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
               "steps": ["西红柿切块", "鸡蛋打散炒熟盛出", "合炒调味出锅"], "missing": []}]
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=str(live))
    ui.render()
    # 预览被画成 368×276，覆盖屏幕宽 57.5%（> 屏幕一半）
    assert ui._canvas.images, "推荐页应画实时台面"
    ix, iy, img = ui._canvas.images[0]
    assert (ix, iy) == (16, 58)
    assert img.resized == (368, 276), img.resized
    assert img.resized[0] / 640 >= 0.55
    # 文字卡片只在右侧 228px 窄栏（不再占 360px）
    card_rects = [(x, y, w, h) for (x, y, w, h, _c) in ui._canvas.rects
                  if x >= 390 and w <= 240 and h >= 60]
    assert any(x == 396 and w == 228 for (x, _y, w, _h) in card_rects), card_rects
    assert all(w <= 228 for (_x, _y, w, _h) in card_rects)

    # 食材池确认页同样是左侧大预览 + 右侧 2×4 窄栏 chips
    ui.add_ingredients(["青菜"], "voice")
    ui.pool_confirm = True
    ui.set_live_frame(str(live), now=2.0)
    chips = ui.pool_chip_rects()
    assert len(chips) == 3
    assert all(x >= 396 and w >= 90 and h >= 44 for x, y, w, h in chips.values())
    ui.render()
    ix2, iy2, img2 = ui._canvas.images[0]
    assert img2.resized == (368, 276)

    # 做菜模式有实时帧：预览仍是主视图，右侧窄栏放大字步骤
    ui.set_recipe(["西红柿", "鸡蛋"], dishes, frame=str(live))
    ui.set_live_frame(str(live), now=3.0)
    ui.cook_next()
    ui.set_live_frame(str(live), now=3.0)
    ui.render()
    assert ui._canvas.images[0][2].resized == (368, 276)
    texts = [t[2] for t in ui._canvas.texts]
    assert "实时台面" in texts and any("西红柿切块" in t for t in texts)


def test_voice_btn_switches_between_patrol_and_recipe_with_log(tmp_path):
    """v2a：巡检/烹饪两页都能用语音口令切换；每次写 voice_mode_switch + page_view。"""
    import json
    ui, _ = _make_ui(tmp_path)
    vb = ui.button_rects()["voice_btn"]
    vpt = (vb[0] + 2, vb[1] + 2)
    xp = ui.button_rects()["exit"]
    expt = (xp[0] + 2, xp[1] + 2)

    def press(pt):
        return [(pt[0], pt[1], True), (pt[0], pt[1], False)]

    answers = iter(["烹饪模式", "开始巡检", "今天吃什么", "结束烹饪模式"])
    ui._touch.events = sum((press(vpt) for _ in range(4)), []) + press(expt) + press(expt)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        listen_fn=lambda on_tick=None: next(answers),
    )
    assert ui.page == "patrol"
    assert ui.pool.all_names() == [], "模式口令不能被误当成食材"
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    switches = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [(e["text"], e["target"]) for e in switches] == [
        ("烹饪模式", "recipe"), ("开始巡检", "patrol"),
        ("今天吃什么", "recipe"), ("结束烹饪模式", "patrol")]
    page_views = [e for e in ev if e["event"] == "page_view" and e.get("source") == "voice"]
    assert [e["page"] for e in page_views] == ["recipe", "patrol", "recipe", "patrol"]


def test_ambient_voice_queue_consumes_commands_and_ignores_chatter(tmp_path):
    """常驻监听线程 → voice_queue → 主循环切页；非口令只记 voice_heard 不切页。"""
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    q = queue.Queue()
    q.put("烹饪模式")
    q.put("今天天气不错")       # 闲聊：不切页
    q.put("今天吃什么")         # 已在菜谱：记录 changed=False
    q.put("开始巡检")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(),
    )
    assert ui.page == "patrol"
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    switches = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [(e["text"], e["target"], e["changed"], e["source"]) for e in switches] == [
        ("烹饪模式", "recipe", True, "ambient"),
        ("今天吃什么", "recipe", False, "ambient"),
        ("开始巡检", "patrol", True, "ambient"),
    ]
    assert any(e["event"] == "voice_heard" and e["text"] == "今天天气不错" for e in ev)


def test_food_tendency_phrases_switch_and_confirm_pool_like_what_to_eat(tmp_path):
    """新增找饭吃/做饭倾向口语：切烹饪页，且在食材池待确认时可直接确认出推荐。"""
    import json
    import queue
    phrases = ("想吃点东西", "做点什么吃呢？", "早餐吃什么", "来点吃的", "推荐个菜")
    for idx, phrase in enumerate(phrases):
        work = tmp_path / f"case{idx}"
        work.mkdir()
        ui, _ = _make_ui(work)
        ui.page = "patrol"
        ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
        ui.pool_confirm = True
        q = queue.Queue()
        q.put(phrase)
        seen = []

        def fake_recommend(names):
            seen.append(list(names))
            return {"dishes": [{
                "name": "西红柿炒鸡蛋", "mins": 10, "needs": list(names),
                "steps": ["西红柿切块", "鸡蛋炒熟", "合炒调味"], "missing": [],
            }], "message": ""}

        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            targets=[{"id": "stove", "label": "灶台"}], interval=999, rounds=0,
            log_path=str(work / "events.jsonl"),
            state=KitchenState(mode="home"), mode="home",
            sinks={"log_only": lambda m: None},
            voice_queue=q, need_exit=lambda: q.empty(),
            recommend_fn=fake_recommend,
        )
        assert ui.page == "recipe", (phrase, ui.page)
        assert ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋", (phrase, ui.dishes)
        assert seen and set(seen[0]) == {"西红柿", "鸡蛋"}, (phrase, seen)
        ev = [json.loads(x) for x in (work / "ui_events.jsonl").read_text(
            encoding="utf-8").splitlines() if x]
        switches = [e for e in ev if e["event"] == "voice_mode_switch"]
        assert [(e["text"], e["target"]) for e in switches] == [
            (phrase, "recipe")], (phrase, switches)
        assert any(e["event"] == "pool_confirmed" and e.get("trigger") == phrase[:40]
                   for e in ev), (phrase, ev)


def test_patrol_voice_overlay_shows_mode_prompt_and_hides_bottom_ctas(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"
    ui.voice_state = "listening"
    ui.voice_prompt = "请说：菜谱 / 开始巡检 / 今天吃什么 / 结束烹饪模式"
    rects = ui.button_rects()
    assert set(rects) == {"exit", "tab_patrol", "tab_recipe", "voice_btn"}
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert "正在听你说…" in texts
    assert any("开始巡检" in t and "今天吃什么" in t for t in texts)


def _wait_spoken(pred, timeout=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_patrol_ambient_voice_is_only_output_and_mode_switch_speaks(tmp_path):
    """巡检页 only-output：背景闲聊/安全词不动作不播报；模式口令可切菜谱并播报。"""
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"
    spoken = []
    q = queue.Queue()
    q.put("今天天气不错")
    q.put("我出门了")           # 安全唤醒词也不能被 UI 语音队列当指令执行
    q.put("烹饪模式")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.page == "recipe"
    assert ui.pool.all_names() == [] and ui.cook is None
    assert _wait_spoken(lambda: any("进入烹饪模式" in s for s in spoken)), spoken
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    heard = [e["text"] for e in ev if e["event"] == "voice_heard"]
    assert "今天天气不错" in heard and "我出门了" in heard
    assert not any(e["event"] in ("voice_added", "voice_cook_cmd", "voice_empty")
                   for e in ev)
    assert ui.voice_out is None
    # 巡检页手动语音按钮：非模式口令也不改页、不产生播报
    ui2, fake2 = _make_ui(tmp_path / "b")
    (tmp_path / "b").mkdir(exist_ok=True)
    ui2.page = "patrol"
    vb = ui2.button_rects()["voice_btn"]
    ex = ui2.button_rects()["exit"]
    vpt = (vb[0] + 2, vb[1] + 2)
    expt = (ex[0] + 2, ex[1] + 2)

    def press(pt):
        return [(pt[0], pt[1], True), (pt[0], pt[1], False)]

    spoken2 = []
    fake2.touch.events = press(vpt) + press(expt) + press(expt)
    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "b" / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken2.append, "log_only": lambda m: None},
        listen_fn=lambda on_tick=None: "今天天气不错",
        live_interval=0,
    )
    assert ui2.page == "patrol" and ui2.pool.all_names() == []
    time.sleep(0.05)
    assert spoken2 == [], "巡检页聊天不得触发任何播报"


def test_voice_callout_pauses_ambient_watch_around_tts(tmp_path):
    """播报期间必须暂停常驻监听，播完留尾音再恢复（防麦克风听到板子自己的 TTS）。"""
    import queue
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"
    q = queue.Queue()
    q.put("烹饪模式")
    calls = []
    spoken = []

    def callout(m):
        calls.append("speak")
        spoken.append(m)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": callout, "log_only": lambda m: None},
        voice_queue=q,
        watch_pause_fn=lambda: calls.append("pause"),
        watch_resume_fn=lambda: calls.append("resume"),
        need_exit=lambda: q.empty() and bool(spoken), live_interval=0,
    )
    time.sleep(0.6)
    assert spoken, "切到烹饪页应播报"
    assert calls[0] == "pause" and calls[-1] == "resume", calls
    assert calls.index("pause") < calls.index("speak") < calls.index("resume")


def test_recipe_ambient_voice_adds_ingredients_and_speaks(tmp_path):
    """烹饪页 ambient 口述食材入池（输入）并用 voice_callout 播报（输出）。"""
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    spoken = []
    q = queue.Queue()
    q.put("还有西红柿和鸡蛋")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.pool.sources_of("西红柿") == ["voice"]
    assert ui.pool.sources_of("鸡蛋") == ["voice"]
    assert _wait_spoken(lambda: any("西红柿" in s and "鸡蛋" in s for s in spoken)), spoken
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    added = [e for e in ev if e["event"] == "voice_added"]
    assert len(added) == 1 and added[0]["source"] == "ambient"
    assert ui.voice_out is None


def test_recipe_ambient_voice_cook_commands_advance_and_speak(tmp_path):
    """菜谱做菜中 ambient 语音命令「下一步/重复」推进步骤并有语音输出。"""
    import json
    import queue
    ui, fake = _make_ui(tmp_path)
    ui.page = "recipe"
    dish = {"name": "西红柿炒鸡蛋", "mins": 10,
            "needs": ["西红柿", "鸡蛋"], "missing": [],
            "steps": ["切西红柿", "炒鸡蛋", "装盘"]}
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    ui.set_dishes([dish], "")
    ui.recipe_confirmed = True
    step_rect = ui.button_rects()["recipe_step"]
    spt = (step_rect[0] + 2, step_rect[1] + 2)
    fake.touch.events = [(spt[0], spt[1], True), (spt[0], spt[1], False)]
    spoken = []
    q = queue.Queue()
    pushed = {"next": False, "repeat": False}

    def live():
        if ui.cook is not None and ui.cook_step and not pushed["next"]:
            q.put("下一步")
            pushed["next"] = True
        elif pushed["next"] and not pushed["repeat"] and q.empty():
            q.put("重复")
            pushed["repeat"] = True
        return None

    def done():
        return (pushed["repeat"] and q.empty()
                and ui.cook is not None and ui.cook_idx >= 2
                and any("重复一遍" in s for s in spoken))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=done, live_interval=0.01,
        live_frame_fn=live,
    )
    assert ui.cook is not None and ui.cook_idx == 2
    assert ui.cook_step == "炒鸡蛋"
    assert _wait_spoken(lambda: any("第1步" in s for s in spoken)
                        and any("第2步" in s for s in spoken)
                        and any("重复一遍" in s for s in spoken)), spoken
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [(e["text"], e["source"]) for e in cmds] == [
        ("下一步", "ambient"), ("重复", "ambient")]


def test_recipe_confirmed_ambient_chatter_does_not_touch_pool(tmp_path):
    """已确认推荐后，ambient 食材闲聊不得静默改池打断当前菜（手动语音仍可改）。"""
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    ui.set_dishes([{"name": "西红柿炒鸡蛋", "steps": ["切", "炒"]}], "")
    q = queue.Queue()
    q.put("还有青菜")
    spoken = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.pool.sources_of("青菜") == []
    assert ui.dishes and ui.recipe_confirmed
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    assert any(e["event"] == "voice_heard" and e["text"] == "还有青菜" for e in ev)
    assert not any(e["event"] == "voice_added" for e in ev)
    time.sleep(0.05)
    assert spoken == []


# ══════════════════════════════════════════════════════════════════════
# 边端 CRO v2（edge-camera-first-v2）：相机为主视图 / 可读性 / 决策信息 / 防误触
# ══════════════════════════════════════════════════════════════════════

def test_edge_cro_recipe_rail_shows_decision_info_and_no_redundant_hint(tmp_path):
    """推荐页窄栏主信息：缺料数量+缺料清单+需要清单；不再放与按钮重复的提示。"""
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿"], "camera")
    ui.set_recipe(["西红柿"], [{
        "name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
        "missing": ["鸡蛋"], "steps": ["切", "炒"],
    }], "")
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert "缺 1 样" in texts and "鸡蛋" in texts
    assert "需要" in texts and any("西红柿、鸡蛋" in t for t in texts)
    assert not any("点下方" in t for t in texts)
    assert "食材：西红柿" in texts


def test_edge_cro_recipe_rail_shows_used_ingredients(tmp_path):
    """2026-12-22：推荐卡必须显式写「用上：胡萝卜、洋葱」，别让用户问食材去哪了。"""
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["胡萝卜", "洋葱"], "camera")
    ui.set_recipe(["胡萝卜", "洋葱"], [{
        "name": "冬瓜烧山药", "mins": 20,
        "needs": ["冬瓜", "山药", "胡萝卜", "洋葱"],
        "used": ["胡萝卜", "洋葱"], "missing": ["冬瓜", "山药"],
        "steps": ["切", "炒"],
    }], "")
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert any("用上：" in t and "胡萝卜" in t and "洋葱" in t for t in texts), texts
    assert "缺 2 样" in texts and "需要" in texts


def test_edge_cro_all_recipe_steps_fit_and_longest_rendered_in_live_rail(tmp_path):
    """库内全部菜谱步骤在实时窄栏/无实时整宽下都不截断；最长 76 字步骤真渲染完整。"""
    import json
    from pathlib import Path
    recipes = json.loads(Path("kitchen/recipes.json").read_text(encoding="utf-8"))["recipes"]
    assert len(recipes) >= 150
    for r in recipes:
        for st in r.get("steps", []):
            sc, mc, lh, ml = board_ui.fit_reading_layout(
                str(st), 208, 180, scales=(0.86, 0.80, 0.74, 0.68))
            assert len(board_ui.board._wrap_text(str(st), mc)) <= ml, (r["name"], st)
            sc2, mc2, lh2, ml2 = board_ui.fit_reading_layout(
                str(st), 588, 134, scales=(1.0, 0.94, 0.88, 0.82))
            assert len(board_ui.board._wrap_text(str(st), mc2)) <= ml2, (r["name"], st)

    long_dish = max(recipes, key=lambda r: max(len(str(st)) for st in r.get("steps", [])))
    long_step = max(long_dish["steps"], key=lambda st: len(str(st)))
    assert len(long_step) >= 40
    tail = str(long_step)[-8:]
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    live = tmp_path / "live.jpg"
    live.write_bytes(b"L")
    dish = {"name": long_dish["name"], "mins": long_dish.get("mins", 30),
            "needs": list(long_dish.get("needs", [])), "missing": [],
            "steps": list(long_dish["steps"])}
    ings = list(long_dish.get("needs", []))[:2]
    ui.add_ingredients(ings, "camera")
    ui.set_recipe(ings, [dish], frame=str(live))
    ui.recipe_confirmed = True
    ui.set_live_frame(str(live), now=1.0)
    for _ in range(list(long_dish["steps"]).index(long_step) + 1):
        ui.cook_next()
    assert ui.cook_step == long_step
    ui.render()
    drawn = "".join(t[2] for t in ui._canvas.texts)
    assert tail in drawn, drawn
    # 无实时整宽分支同样完整
    ui.set_live_frame("", now=2.0)
    ui.live_frame = ""
    ui.render()
    drawn_wide = "".join(t[2] for t in ui._canvas.texts)
    assert tail in drawn_wide, drawn_wide


def test_edge_cro_omni_preview_camera_first_and_badge_honest(tmp_path):
    """omni 实时问答共用主从几何；只有真 live 帧才显示「实时台面」徽标。"""
    ui, _ = _make_ui(tmp_path)
    still = tmp_path / "still.jpg"
    still.write_bytes(b"J")
    ui.frame_path = str(still)
    ui.live_frame = ""
    ui.omni_state = "active"
    ui.omni_reply = "先热锅再倒油，油热后下鸡蛋。"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert ui._canvas.images and ui._canvas.images[0][2].resized == (368, 276)
    assert "实时台面" not in texts, "静态图不得冒充实时台面"
    assert any(x == 396 and w == 228 for (x, y, w, h, c) in ui._canvas.rects
               if h >= 120)

    live = tmp_path / "live.jpg"
    live.write_bytes(b"L")
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    assert ui._canvas.images[0][2].resized == (368, 276)
    assert "实时台面" in [t[2] for t in ui._canvas.texts]


def test_edge_cro_patrol_live_badge_and_risk_color_bar(tmp_path):
    """巡检页与烹饪页几何一致：368×276 预览 + 228 窄栏 + 风险左侧色条 + 实时徽标。"""
    ui, _ = _make_ui(tmp_path)
    live = tmp_path / "live.jpg"
    live.write_bytes(b"L")
    ui.set_live_frame(str(live), now=1.0)
    ui.risk = "high"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert ui._canvas.images[0][2].resized == (368, 276)
    assert (ui._canvas.images[0][0], ui._canvas.images[0][1]) == (16, 58)
    assert "实时台面" in texts
    assert any(x == 396 and y == 58 and w == 6 and h == 112
               for (x, y, w, h, c) in ui._canvas.rects)
    assert any(x == 396 and w == 228 and h >= 90
               for (x, y, w, h, c) in ui._canvas.rects)


def test_live_badge_text_and_indicator_are_vertically_centered(tmp_path):
    """实时台面徽标内：文字与圆点指示器都对齐徽标垂直中线，不偏高/偏低。"""
    ui, _ = _make_ui(tmp_path)
    live = tmp_path / "live.jpg"
    live.write_bytes(b"L")
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    # 主视图 (16,58,368,276) → 徽标 (24,66,w≥88,28)
    badge = next(r for r in ui._canvas.rects
                 if r[0] == 24 and r[1] == 66 and r[3] == 28)
    dot = next(r for r in ui._canvas.rects
               if r[2] == 8 and r[3] == 8 and r[0] == 32 and 66 <= r[1] <= 86)
    tx, ty, label, _, scale = next(t for t in ui._canvas.texts
                                   if t[2] == "实时台面")
    badge_cy = badge[1] + badge[3] / 2
    dot_cy = dot[1] + dot[3] / 2
    text_cy = ty + round(24 * scale) / 2
    assert abs(dot_cy - badge_cy) <= 0.5, (dot, badge)
    assert abs(text_cy - badge_cy) <= 0.5, (ty, scale, badge)
    assert abs(text_cy - dot_cy) <= 0.5, (ty, scale, dot)
    assert label == "实时台面" and tx == 46


def test_edge_cro_pool_chips_enlarged_and_zero_active_confirm_disabled_look(tmp_path):
    """食材池 chips 48px 高、名字/来源字号更大；全去掉时确认按钮显示「至少留1样」灰态。"""
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    ui.pool_confirm = True
    chips = ui.pool_chip_rects()
    assert all(h == 48 and w >= 90 for (x, y, w, h) in chips.values()), chips
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert "确认看推荐" in texts

    for name in list(chips):
        ui.pool.toggle(name)
    assert ui.pool.active_names() == []
    ui.render()
    texts2 = [t[2] for t in ui._canvas.texts]
    assert "至少留1样" in texts2 and "确认看推荐" not in texts2


# ══════════════════════════════════════════════════════════════════════
# 边端 CRO v3（edge-camera-first-v3）：中文禁则换行 / 顶栏降噪 / 任务化标题 /
# 单一主 CTA / 用户语言状态 / 价值锚点
# ══════════════════════════════════════════════════════════════════════

def test_wrap_text_kinsoku_avoids_leading_punctuation_and_split_units():
    """2.4" 屏折行不得让标点/闭括号掉到行首，也不拆开 300g 这类数字单位。"""
    step = ("将雪梨和枇杷平均的分别放在两个炖盅中，加入冰糖和水"
            "（水每个盅放约300g），冰糖喜甜的可以每个放30g，不喜甜的放25g，"
            "20g都可以，按照自己喜好来！")
    lines = board_ui.board._wrap_text(step, 12)
    assert "".join(lines) == step
    for ln in lines:
        assert ln[0] not in "，。、；：！？）】》」』", lines
        assert ln[-1] not in "（【《「『", lines
    assert any("300g）" in ln for ln in lines), lines
    for ln in lines:
        assert len(ln) <= 12, (ln, len(ln))


def test_edge_cro_v3_recipe_rail_tags_value_and_user_language_status(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["西红柿"], "phone")
    assert "手机" in ui.recipe_status and "phone" not in ui.recipe_status
    ui.set_recipe(["西红柿"], [{
        "name": "西红柿炒鸡蛋", "mins": 10, "tags": ["家常", "快手"],
        "needs": ["西红柿", "鸡蛋"], "missing": ["鸡蛋"], "steps": ["切", "炒"],
    }], "")
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert any("家常 · 快手" in t for t in texts), texts
    assert any("预计比外卖省 15～25 元" in t for t in texts), texts
    # 单一主 CTA：开始教学是绿底；换一道/改食材降为深底/灰底，不再同时高饱和
    rects = ui.button_rects()
    by_pos = {(x, y, w, h): color for (x, y, w, h, color) in ui._canvas.rects}
    assert by_pos[rects["recipe_step"]] == board_ui.ACCENT
    assert by_pos[rects["recipe_next_dish"]] == board_ui.CARD_LIGHT
    assert by_pos[rects["recipe_edit_pool"]] == board_ui.GREY


def test_edge_cro_v3_contextual_title_and_quiet_topbar(tmp_path):
    """顶栏标题跟随任务；非激活的语音/问AI按钮深底亮字，不与主 CTA 抢眼。"""
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.render()
    assert "灶台私厨" in [t[2] for t in ui._canvas.texts]
    rects = ui.button_rects()
    by_pos = {(x, y, w, h): color for (x, y, w, h, color) in ui._canvas.rects}
    assert by_pos[rects["voice_btn"]] == board_ui.CARD_LIGHT
    voice_text = next(t for t in ui._canvas.texts
                      if t[2] == "语音" and t[1] == rects["voice_btn"][1] + 12)
    assert voice_text[3] == board_ui.BLUE

    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    ui.render()
    assert "核对食材" in [t[2] for t in ui._canvas.texts]
    # 确认页：确认是唯一主 CTA，手机补图/随口说降为灰色次级
    rects = ui.button_rects()
    by_pos = {(x, y, w, h): color for (x, y, w, h, color) in ui._canvas.rects}
    assert by_pos[rects["recipe_confirm"]] == board_ui.ACCENT
    assert by_pos[rects["recipe_upload_btn"]] == board_ui.GREY
    assert by_pos[rects["recipe_voice_btn"]] == board_ui.GREY

    ui.set_dishes([{"name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
                    "missing": [], "steps": ["切西红柿", "炒鸡蛋"]}], "")
    ui.cook_next()
    ui.render()
    assert "跟着做" in [t[2] for t in ui._canvas.texts]

    # 语音监听中：顶栏语音按钮才亮起绿色反馈
    ui.voice_state = "listening"
    ui.render()
    rects = ui.button_rects()
    by_pos = {(x, y, w, h): color for (x, y, w, h, color) in ui._canvas.rects}
    assert by_pos[rects["voice_btn"]] == board_ui.ACCENT


def test_edge_cro_v3_patrol_abnormal_detail_uses_danger_color(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.set_report({
        "risk": "danger", "summary": "灶台明火离人",
        "detail": [
            {"target_label": "灶台", "summary": "明火", "normal": False},
            {"target_label": "水槽", "summary": "已关", "normal": True},
        ],
    })
    ui.render()
    abnormal = next(t for t in ui._canvas.texts if t[2].startswith("[!] 灶台"))
    normal = next(t for t in ui._canvas.texts if t[2].startswith("[OK] 水槽"))
    assert abnormal[3] == board_ui.DANGER
    assert normal[3] == board_ui.MUTED


# ---------- 第八轮：语音口语跨层一致性（dev mode 全 mimic，无硬件） ----------

def test_dev_ui_explicit_start_keeps_cooking_and_change_batch(tmp_path):
    """「开始做菜」先于选菜层分类也不能只提示；做菜中找饭吃只报进度；
    「换一批」清掉当前 cook 回到选菜，「开始做这个」再开做新选中的菜。"""
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    dishes = [
        {"name": "番茄炒蛋", "mins": 10, "needs": ["番茄", "鸡蛋"],
         "missing": [], "steps": ["番茄切块", "鸡蛋打散", "下锅合炒"]},
        {"name": "清炒时蔬", "mins": 8, "needs": ["青菜"],
         "missing": [], "steps": ["青菜洗净", "热锅下油", "大火清炒"]},
    ]
    ui.set_recipe(["番茄", "鸡蛋", "青菜"], dishes)
    ui.page = "recipe"
    q = queue.Queue()
    for text in ("开始做菜", "开始做菜", "今晚吃什么", "进度怎么样",
                 "换一批", "开始做这个"):
        q.put(text)
    spoken = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}], interval=999, rounds=0,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(),
    )
    assert ui.cook is not None and ui.cook.dish["name"] == "清炒时蔬"
    assert ui.dish_idx == 1 and ui.cook_idx == 1 and ui.cook_step == "青菜洗净"
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    names = [e["event"] for e in ev]
    assert names.count("recipe_start") == 2, names   # 首句开做 + 末句换菜后再开做
    assert "recipe_switch_dish" in names
    starts = [e for e in ev if e["event"] == "recipe_start"]
    assert [e["dish"] for e in starts] == ["番茄炒蛋", "清炒时蔬"]


def test_dev_ui_pool_confirm_accepts_change_and_confirm_variants(tmp_path):
    import json
    import queue
    for idx, phrase in enumerate(("换一批", "就这些", "确认一下推荐", "给我推荐")):
        work = tmp_path / f"pool{idx}"
        work.mkdir()
        ui, _ = _make_ui(work)
        ui.add_ingredients(["番茄", "鸡蛋"], "camera")
        assert ui.pool_confirm and not ui.dishes
        ui.page = "recipe"
        seen = []

        def fake_recommend(names):
            seen.append(list(names))
            return {"dishes": [{"name": "番茄炒蛋", "mins": 10,
                                "needs": list(names), "missing": [],
                                "steps": ["番茄切块", "鸡蛋打散", "下锅合炒"]}],
                    "message": ""}

        q = queue.Queue()
        q.put(phrase)
        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            targets=[{"id": "stove", "label": "灶台"}], interval=999, rounds=0,
            log_path=str(work / "events.jsonl"),
            state=KitchenState(mode="home"), mode="home",
            sinks={"log_only": lambda m: None},
            voice_queue=q, need_exit=lambda: q.empty(),
            recommend_fn=fake_recommend,
        )
        assert ui.recipe_confirmed and ui.dishes, (phrase, ui.dishes, ui.pool_confirm)
        assert seen and set(seen[0]) == {"西红柿", "鸡蛋"}, (phrase, seen)


def test_dev_ui_choosing_ordinal_option_reject_and_stop_keep_state(tmp_path):
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    dishes = [
        {"name": "番茄炒蛋", "mins": 10, "needs": ["番茄", "鸡蛋"],
         "missing": [], "steps": ["番茄切块", "鸡蛋打散", "下锅合炒"]},
        {"name": "清炒时蔬", "mins": 8, "needs": ["青菜"],
         "missing": [], "steps": ["青菜洗净", "热锅下油", "大火清炒"]},
    ]
    ui.set_recipe(["番茄", "鸡蛋", "青菜"], dishes)
    ui.page = "recipe"
    q = queue.Queue()
    for text in ("第二道菜叫什么", "第一个不要了", "1号", "暂停", "进度怎么样"):
        q.put(text)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}], interval=999, rounds=0,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        sinks={"log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(),
    )
    assert ui.cook is not None and ui.cook.dish["name"] == "番茄炒蛋"
    assert ui.cook_idx == 1 and ui.cook_step == "番茄切块"
    assert ui.dish_idx == 0
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    names = [e["event"] for e in ev]
    assert "recipe_option_info" in names, names
    assert "voice_select_rejected" in names, names
    assert "voice_stop" in names, names
    # 询问选项/拒选/暂停/问进度都不能误开做或推进步骤
    assert names.count("recipe_start") == 1, names
    assert "recipe_next" not in names and "voice_cook_cmd" in names, names


def test_dev_ui_ambient_voice_switch_into_and_out_of_cook_mode(tmp_path):
    """常驻监听直接说「开始做菜 / 退出做菜」即可切页，无需手动点语音。"""
    import json
    import queue
    ui, _ = _make_ui(tmp_path)
    assert ui.page == "patrol"
    q = queue.Queue()
    q.put({"text": "开始做菜", "confidence": 0.95})
    q.put({"text": "退出做菜", "confidence": 0.95})
    spoken = []
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}], interval=999, rounds=0,
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(),
    )
    ev = [json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
        encoding="utf-8").splitlines() if x]
    switches = [e for e in ev if e.get("event") == "voice_mode_switch"]
    assert [(e["target"], e["source"]) for e in switches] == [
        ("recipe", "ambient"), ("patrol", "ambient")], switches
    assert ui.page == "patrol"
    assert any("烹饪" in s for s in spoken)
