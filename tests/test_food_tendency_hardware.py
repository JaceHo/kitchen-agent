#!/usr/bin/env python3
"""找饭吃/做饭倾向口语 · dev mode 真硬件声学回环（Mac 扬声器 → USB 麦 → SenseVoice）。

用户 2026-12-22 列出的口语（今晚吃什么 / 今天吃什么 / 早餐吃什么 / 午餐吃什么 /
晚餐吃什么 / 早上吃什么 / 吃点什么呢？ / 想吃点东西 / 做点什么吃呢？）必须与
「烹饪模式」走同一入口：板端切烹饪页 + VoiceFlow 进 cook_start 推荐流程。

- 真实硬件：macOS `say -v Tingting` → Mac mini Speakers → 空气 →
  UGREEN USB MIC-CM564 → 真 SenseVoice ASR；
- 其余 VLM/推荐 LLM/手机补图/MiniCPM-o 全部确定性 mock；
- 缺失硬件/模型时自动 skip；关闭用 `KITCHEN_TEST_HARDWARE=0`。

运行：
  KITCHEN_DEV_MIMIC=0 KITCHEN_TEST_HARDWARE=1 pytest tests/test_food_tendency_hardware.py -q
"""
from __future__ import annotations

import json
import queue
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import (classify_intent, classify_mode_command,  # noqa: E402
                                is_food_tendency)

from test_current_hardware_angles import acoustic  # noqa: E402
from test_hardware_dev_angles import _base_kwargs, _make_ui  # noqa: E402

USER_PHRASES = (
    "今晚吃什么？",
    "今天吃什么？",
    "早餐吃什么？",
    "午餐吃什么？",
    "晚餐吃什么？",
    "早上吃什么？",
    "吃点什么呢？",
    "想吃点东西。",
    "做点什么吃呢？",
)


def test_g1_user_food_tendency_phrases_real_asr_route_to_recipe(acoustic):
    """九句用户原话走真实声学回环，ASR 文本必须同时命中烹饪模式与 cook_start。"""
    results = []
    for idx, phrase in enumerate(USER_PHRASES):
        heard = acoustic.roundtrip(phrase, tag=f"food_tend_{idx}")["text"]
        results.append((phrase, heard))
        assert is_food_tendency(heard), (phrase, heard, "tendency")
        assert classify_mode_command(heard) == "recipe", (phrase, heard, "mode")
        assert classify_intent(heard) == "cook_start", (phrase, heard, "intent")
    assert len(results) == len(USER_PHRASES)


def test_g2_real_asr_food_tendency_switches_ui_and_confirms_pool(tmp_path, acoustic):
    """真实麦克风听到「想吃点东西」→ 巡检页切菜谱并确认食材池 → mock 推荐出菜。"""
    heard = acoustic.roundtrip("想吃点东西", tag="food_tend_ui")["text"]
    assert classify_mode_command(heard) == "recipe", heard

    ui, _touch = _make_ui()
    ui.page = "patrol"
    ui.add_ingredients(["西红柿", "鸡蛋"], "camera")
    ui.pool_confirm = True
    q: queue.Queue = queue.Queue()
    q.put(heard)
    seen = []

    def fake_recommend(names):
        seen.append(list(names))
        return {"dishes": [{
            "name": "西红柿炒鸡蛋", "mins": 10, "needs": list(names),
            "steps": ["西红柿切块", "鸡蛋炒熟", "合炒调味"], "missing": [],
        }], "message": ""}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: q.empty(),
        **_base_kwargs(
            tmp_path, voice_queue=q, recommend_fn=fake_recommend,
            sinks={"log_only": lambda m: None},
        ),
    )
    assert ui.page == "recipe", (heard, ui.page)
    assert ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋", (heard, ui.dishes)
    assert seen and set(seen[0]) == {"西红柿", "鸡蛋"}, (heard, seen)
    events = [
        json.loads(x) for x in (tmp_path / "ui_events.jsonl").read_text(
            encoding="utf-8").splitlines() if x
    ]
    switches = [e for e in events if e["event"] == "voice_mode_switch"]
    assert any(e["text"] == heard and e["target"] == "recipe" for e in switches), (
        heard, switches)