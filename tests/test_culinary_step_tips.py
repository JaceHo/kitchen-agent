#!/usr/bin/env python3
"""步骤上下文小知识回归：菜谱只写「排骨焯水」时，自然口语问水要答得上来。

覆盖 2026-12-23 真机事故：ASR 把「排骨焯水用什么水」截成
「排骨焯水用什」「排骨焯水的水」，系统落入通用没听懂修复，
反问「你是问这一步多久，还是下一步」。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import culinary_tips, social  # noqa: E402
from kitchen.cooking import CookSession, load_recipes  # noqa: E402


def _start_rib_soup():
    dish = next(r for r in load_recipes() if r["name"] == "冬瓜排骨汤")
    spoken = []
    s = CookSession(dish, {"voice": spoken.append})
    s.start(now=1000.0)
    s.next(now=1001.0)
    return s, spoken


def test_blanch_water_variants_answer_cold_water_not_repair():
    s, _ = _start_rib_soup()
    for i, text in enumerate((
            "呃，排骨焯水用什。",       # 真机 ASR 截断 1
            "排骨焯水的水。",           # 真机 ASR 截断 2
            "这个水用什么水？",         # 真机原话
            "排骨焯水用冷水还是热水？",
    )):
        out = s.handle(text, now=1010.0 + i * 3)
        assert out.get("qa") is True, (text, out)
        assert out.get("intent") == "step_tip", (text, out)
        assert "冷水下锅" in out["voice"], (text, out["voice"])
        assert "没听懂" not in out["voice"], (text, out["voice"])
        # 不应误触发下一步
        assert s.idx == 1


def test_blanch_tip_works_when_auto_ai_flag_suppresses_deferral():
    """「用什么水」会被 is_open_question 判为开放问题，但确定性小知识优先。"""
    s, _ = _start_rib_soup()
    out = s.handle("这个水用什么水？", now=1010.0,
                   allow_unknown_repair=False, suppress_ai_deferral=True)
    assert out.get("qa") is True
    assert out.get("intent") == "step_tip"
    assert "冷水下锅" in out["voice"]
    assert not out.get("ignored")


def test_vegetable_blanch_uses_boiling_water():
    dish = {"name": "清炒西兰花", "mins": 8,
            "steps": ["西兰花焯水", "蒜蓉下锅翻炒"]}
    s = CookSession(dish, {})
    s.start(now=1000.0)
    s.next(now=1001.0)
    out = s.handle("焯水用什么水？", now=1002.0)
    assert out.get("intent") == "step_tip"
    assert "水大开" in out["voice"] and "冷水下锅" not in out["voice"]


def test_step_anchored_duration_question_answers_step_time():
    s, _ = _start_rib_soup()
    for i, text in enumerate(("排骨焯水要多久？", "焯水多久？")):
        out = s.handle(text, now=1010.0 + i * 4)
        assert out.get("intent") == "step_time", (text, out)
        assert "第1步" in out["voice"]


def test_duration_question_not_stolen_by_water_tip():
    s, _ = _start_rib_soup()
    out = s.handle("排骨焯水要多久？", now=1010.0)
    assert out.get("intent") == "step_time"
    assert "冷水下锅" not in out["voice"]


def test_stew_water_tip_and_steamed_egg_tip():
    stew = {"name": "玉米排骨汤", "mins": 30,
            "steps": ["加姜片热水炖30分钟"]}
    ans = culinary_tips.answer_step_tip("这个水用什么水？", stew, 1, False)
    assert ans and "热水或开水" in ans["voice"]

    egg = {"name": "鸡蛋羹", "mins": 12, "steps": ["蛋液加温水搅匀"]}
    ans2 = culinary_tips.answer_step_tip("用什么水？", egg, 1, False)
    assert ans2 and "温水" in ans2["voice"]


def test_unknown_repair_names_current_step_and_offers_ai():
    msg = social.cook_unknown_reply("冬瓜排骨汤", 1, 4, False,
                                     attempt=1, step="排骨焯水")
    assert "没听懂" in msg and "第1步" in msg and "共4步" in msg
    assert "排骨焯水" in msg
    assert "这一步多久" in msg and "下一步" in msg and "问AI" in msg
    assert "还是让我「下一步」？" in msg


def test_unrelated_unknown_still_tiers_and_resets():
    s, _ = _start_rib_soup()
    r1 = s.handle("今天天气怎么样", now=1010.0)
    assert r1.get("unknown") is True and "排骨焯水" in r1["voice"]
    s.handle("排骨焯水的水", now=1013.0)
    assert s._unknown_streak == 0