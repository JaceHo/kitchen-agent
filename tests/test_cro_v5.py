#!/usr/bin/env python3
"""CRO v5：边端 640×480 单一主 CTA 与空态预期管理。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402


def _bg_map(ui):
    return {(x, y, w, h): color for (x, y, w, h, color) in ui._canvas.rects}


def test_patrol_single_primary_normal_and_danger(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"

    # 正常态：只有「立即巡检」是亮绿主 CTA；「切到离开厨房」退为深底亮蓝字次级
    ui.set_report({"ts": time.time(), "risk": "safe", "summary": "无异常", "detail": []})
    ui.render()
    rects = ui.button_rects()
    bg = _bg_map(ui)
    assert bg[rects["patrol"]] == board_ui.ACCENT
    assert bg[rects["toggle_mode"]] == board_ui.CARD_LIGHT
    assert bg[rects["ack"]] == board_ui.GREY

    # 危险态：主 CTA 切给「我在这里」；模式切换仍不抢眼
    ui.set_report({"ts": time.time(), "risk": "danger",
                   "summary": "灶台明火离人，请立即查看", "detail": []})
    ui.alert_sink("灶台明火离人，请立即查看")
    ui.render()
    rects = ui.button_rects()
    bg = _bg_map(ui)
    assert bg[rects["ack"]] == board_ui.ACCENT
    assert bg[rects["patrol"]] == board_ui.CARD_LIGHT
    assert bg[rects["toggle_mode"]] == board_ui.CARD_LIGHT


def test_recipe_recommend_single_primary_and_empty_expectation_copy(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"

    # 空态：不再重复按钮名，改为明确「识别 → 用户核对 → 确认看推荐」的预期
    ui.render()
    empty_texts = [t[2] for t in ui._canvas.texts]
    joined = "".join(empty_texts)
    assert "把食材放到镜头下" in joined
    assert "识别后先由你核对" in joined
    assert "确认看推荐" in joined
    assert "手机补图" in empty_texts and "随口说" in empty_texts  # 入口仍在底部

    # 推荐态：只有「开始教学」亮绿主 CTA，「换一道」降为深底亮蓝字次级
    ui.set_recipe(["西红柿", "鸡蛋", "小葱"], [{
        "name": "西红柿炒鸡蛋", "mins": 8, "needs": ["西红柿", "鸡蛋", "小葱"],
        "missing": [], "tags": ["家常", "快手"], "steps": ["切", "炒"],
    }, {
        "name": "番茄蛋汤", "mins": 10, "needs": ["西红柿", "鸡蛋"],
        "missing": [], "tags": ["清淡"], "steps": ["切", "煮"],
    }], "")
    ui.render()
    rects = ui.button_rects()
    bg = _bg_map(ui)
    assert bg[rects["recipe_step"]] == board_ui.ACCENT
    assert bg[rects["recipe_next_dish"]] == board_ui.CARD_LIGHT
    assert bg[rects["recipe_edit_pool"]] == board_ui.GREY
