#!/usr/bin/env python3
"""CRO v8：社交化交互（Socialized Interaction）回归。

覆盖本轮 4 个社交触点：
1. 做菜完成态：家人式奖励 + 明天再来的回访钩子（保留「做好了」事实契约）；
2. 每日简报：安全事实不稀释，补一句「厨房我替你看着」的家人式收尾；
3. 语音就绪：首屏主动告诉用户「我在呢，怎么开口」；
4. 手机补拍页：把「板子/补拍上传」内部口吻改成家人协作语气，协议字段不动。
"""
from __future__ import annotations

import queue
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from kitchen import board_ui  # noqa: E402
from kitchen.briefing import render_briefing  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.photo_inbox import UPLOAD_PAGE  # noqa: E402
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
    def read(self):
        return (0, 0, False)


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
    ui.ui_log = str(tmp_path / "ui_events.jsonl")
    return ui


def test_cook_done_voice_has_social_reward_and_return_hook():
    s = CookSession({"name": "西红柿炒鸡蛋", "steps": ["下锅翻炒"]}, {})
    s.start()
    step = s.next()
    assert step["done"] is False
    res = s.next()
    assert res["done"] is True
    v = res["voice"]
    # 事实契约保留：既有回归依赖「做好了」「趁热吃」
    assert "西红柿炒鸡蛋做好了，趁热吃" in v
    # 社交化：完成奖励 + 回访钩子
    assert "辛苦啦" in v and "慢慢享用" in v
    assert "明天想吃什么" in v and "再来叫我" in v
    # 完成后重复 next 仍返回完整社交收尾，不因幂等丢失温度
    again = s.next()
    assert again["done"] and "辛苦啦" in again["voice"] and "再来叫我" in again["voice"]


def test_cook_done_ui_sets_social_status_and_notice(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["鸡蛋"], [{"name": "鸡蛋汤", "mins": 8, "needs": ["鸡蛋"],
                             "steps": ["水烧开"], "missing": []}])
    ui.cook_next()                     # 创建会话并报第 1 步
    assert not ui.cook.done
    ui.cook_next()                     # 最后一步完成
    assert ui.cook.done
    assert "做好了" in ui.cook_step
    assert ui.recipe_status == "完成 · 开饭啦"
    assert ui._active_notice() == board_ui.COOK_DONE_NOTICE
    assert "开饭啦" in board_ui.COOK_DONE_NOTICE
    ui.render()
    rendered = "".join(t[2] for t in ui._disp.last.texts)
    assert "开饭啦" in rendered, "完成提示条应真正画到屏上"


def test_cook_done_via_voice_sets_social_notice(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.set_recipe(["鸡蛋"], [{"name": "鸡蛋汤", "mins": 8, "needs": ["鸡蛋"],
                             "steps": ["水烧开"], "missing": []}])
    spoken = []
    ui.voice_out = spoken.append       # 让 CookSession 的语音 sink 可被测试捕获
    ui.cook_next()                     # 第 1 步
    q = queue.Queue()
    q.put("下一步")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.cook and ui.cook.done
    assert ui.recipe_status == "完成 · 开饭啦"
    assert ui._active_notice() == board_ui.COOK_DONE_NOTICE
    assert any("辛苦啦" in s and "明天想吃什么" in s for s in spoken), spoken


def test_briefing_social_signoffs_preserve_safety_facts():
    v_safe, s_safe = render_briefing({"total": 4, "high": 0, "top_hazards": []},
                                     risk="safe", day_label="今天")
    assert "一切正常" in v_safe and "厨房我替你看着" in v_safe
    assert "明天这个点我再来报平安" in v_safe and "状态：safe" in s_safe

    v_safe_h, _ = render_briefing({"total": 4, "high": 1,
                                   "top_hazards": ["灶台干烧"]}, risk="safe")
    assert "详情已发到手机" in v_safe_h and "厨房我继续替你盯着" in v_safe_h

    v_warn, s_warn = render_briefing({"total": 3, "high": 1,
                                      "top_hazards": ["灶台干烧"]}, risk="warn")
    assert "预警" in v_warn and "灶台干烧" in v_warn
    assert "我会继续盯着" in v_warn and "一切正常" not in v_warn
    assert "状态：warn" in s_warn

    v_unknown, s_unknown = render_briefing({"total": 2, "high": 1,
                                            "top_hazards": ["水槽积水"]},
                                           risk="unknown")
    assert "未知" in v_unknown and "水槽积水" in v_unknown
    assert "再确认一轮" in v_unknown and "一切正常" not in v_unknown
    assert "状态：unknown" in s_unknown

    v_danger, s_danger = render_briefing({"total": 3, "high": 1,
                                          "top_hazards": ["灶台干烧"]},
                                         risk="danger")
    assert "持续异常" in v_danger and "请尽快回去查看" in v_danger
    assert "路上别急" in v_danger and "注意安全" in v_danger
    assert "状态：danger" in s_danger

    v_empty, s_empty = render_briefing({"total": 0, "high": 0,
                                        "top_hazards": []}, risk="safe")
    assert "还没有巡检记录" in v_empty and "我在呢" in v_empty
    assert s_empty == "今日无记录"


def test_board_run_ready_greeting_sets_status_notice_and_renders(monkeypatch):
    import board_run as br

    class UI:
        def __init__(self):
            self.status = ""
            self.notice = ""
            self.seconds = None
            self.renders = 0

        def set_status(self, text):
            self.status = text

        def set_notice(self, text, *, seconds=4.0):
            self.notice = text
            self.seconds = seconds

        def render(self):
            self.renders += 1

    from datetime import datetime
    ui = UI()
    fixed = datetime(2026, 12, 22, 19, 0).timestamp()
    assert br._greet_ready(ui, now=fixed) is True
    assert ui.status == "晚上好，我在呢，说「今晚吃什么」或「开始巡检」"
    assert "我在呢" in ui.status and "今晚吃什么" in ui.status
    assert ui.notice == ui.status and ui.seconds == 6.0
    assert ui.renders == 1

    class Broken(UI):
        def render(self):
            raise RuntimeError("screen offline")

    assert br._greet_ready(Broken()) is False
    src = (ROOT / "scripts" / "board_run.py").read_text(encoding="utf-8")
    warm = src.index("if voice_input.warmup_sync():")
    greet = src.index("_greet_ready(ui)", warm)
    fail = src.index("else:", warm)
    assert warm < greet < fail, "只有语音预热成功才问候，失败不假报「我在呢」"


def test_phone_upload_page_speaks_as_family_collaborator_not_internal_tool():
    page = UPLOAD_PAGE.replace("__TOKEN__", "tok123")
    for text in ("家人协作", "帮忙补张照片", "拍一张", "传给我", "回板子收下",
                 "收到啦，谢谢你", "家里的食材本", "记进食材本",
                 "等板子收下的照片", "暂时没读到状态，不影响你传照片"):
        assert text in page, text
    for jargon in ("补拍上传", "板子收图状态", "已传到板子，还差一步",
                   "已并入盘点的照片", "已收到，等板子收图"):
        assert jargon not in page, f"内部口吻残留：{jargon}"
    # 上传/状态协议与安全钩子一个不能少
    for contract in ('type="file"', "capture=", "/upload?name=", "arrayBuffer",
                     "waiting_rows", "j.waiting!==undefined", "renderPending",
                     "技术计数（排障用）", "已并入", "上传成功",
                     "TOKEN=\"tok123\""):
        assert contract in page, contract