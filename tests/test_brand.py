#!/usr/bin/env python3
"""灶灵 ZaoLing 品牌单一真源与板端资产契约测试。"""
from __future__ import annotations

import struct
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_brand_constants():
    from kitchen import brand

    assert brand.BRAND_NAME == "灶灵"
    assert brand.BRAND_NAME_EN == "ZaoLing"
    assert brand.BRAND_TITLE == "灶灵 ZaoLing"
    assert "盯灶" in brand.BRAND_TAGLINE and "小灶" in brand.BRAND_TAGLINE
    assert brand.SKILL_SAFETY_NAME == "灶台哨兵"
    assert brand.SKILL_COOKING_NAME == "灶台私厨"
    assert "今晚吃什么" in brand.SKILL_COOKING_ALIASES
    assert "安全" in brand.BRAND_DESC_ZH and "料理" in brand.BRAND_DESC_ZH
    assert "灶台私厨" in brand.BRAND_DESC_ZH and "今晚吃什么" not in brand.BRAND_DESC_ZH


def test_app_yaml_brand_and_compatibility_id():
    cfg = yaml.safe_load((ROOT / "board_app" / "app.yaml").read_text(encoding="utf-8"))
    assert cfg["id"] == "kitchen_agent"      # 兼容板端目录/launcher
    assert cfg["name"] == "ZaoLing"
    assert cfg["name[zh]"] == "灶灵"
    assert cfg["author"] == "Jace / ZaoLing"
    assert "ZaoLing" in cfg["desc"]
    assert "Stove Sentinel" in cfg["desc"] and "Kitchen Private Chef" in cfg["desc"]
    assert "灶台哨兵" in cfg["desc[zh]"] and "灶台私厨" in cfg["desc[zh]"]
    assert "今晚吃什么" not in cfg["desc[zh]"]


def test_board_icon_is_160_rgba_png():
    icon = (ROOT / "board_app" / "icon.png").read_bytes()
    assert icon[:8] == b"\x89PNG\r\n\x1a\n"
    w, h, depth, ctype = struct.unpack(">IIBB", icon[16:26])
    assert (w, h, depth, ctype) == (160, 160, 8, 6)
    assert len(icon) > 1000


def test_brand_assets_exist():
    for rel in (
        "assets/brand/zaoling-logo-master.png",
        "assets/brand/zaoling-icon-master.png",
        "assets/brand/zaoling-icon-1024.png",
    ):
        p = ROOT / rel
        assert p.exists() and p.stat().st_size > 1000, rel


def test_user_facing_brand_strings_no_legacy_drift():
    """当前用户可见入口不得残留旧品牌；内部类名/历史文档不在此检查范围。"""
    targets = {
        "board_app/main.py": (ROOT / "board_app" / "main.py").read_text(encoding="utf-8"),
        "kitchen/board.py": (ROOT / "kitchen" / "board.py").read_text(encoding="utf-8"),
        "kitchen/notifier.py": (ROOT / "kitchen" / "notifier.py").read_text(encoding="utf-8"),
        "kitchen/local_voice.py": (ROOT / "kitchen" / "local_voice.py").read_text(encoding="utf-8"),
        "kitchen/omni_realtime.py": (ROOT / "kitchen" / "omni_realtime.py").read_text(encoding="utf-8"),
        "scripts/board_run.py": (ROOT / "scripts" / "board_run.py").read_text(encoding="utf-8"),
        "README.md": (ROOT / "README.md").read_text(encoding="utf-8"),
        "docs/PITCH.md": (ROOT / "docs" / "PITCH.md").read_text(encoding="utf-8"),
        "docs/SUBMISSION-CHEATSHEET.md": (ROOT / "docs" / "SUBMISSION-CHEATSHEET.md").read_text(encoding="utf-8"),
    }
    for name, text in targets.items():
        assert "松果厨房助手" not in text, f"legacy brand in {name}"
        assert "KitchenAgent 厨房助手" not in text, f"legacy brand in {name}"
        assert "今晚吃什么" not in text, f"narrow time-bound skill name in {name}"
        assert ("灶灵" in text or "brand." in text), f"new brand missing in {name}"


def test_skill_two_name_is_broad_and_aliases_still_route():
    """对外名「灶台私厨」覆盖全时段；「今晚吃什么」只作为语音别名保留兼容。"""
    from kitchen.voice_flow import classify_intent, classify_mode_command

    for phrase in ("灶台私厨", "今天吃什么", "早餐吃什么"):
        assert classify_intent(phrase) == "cook_start", phrase
        assert classify_mode_command(phrase) == "recipe", phrase
    assert classify_mode_command("今晚吃什么") == "recipe"
    assert classify_mode_command("切到灶台私厨") == "recipe"
    ui_src = (ROOT / "kitchen" / "board_ui.py").read_text(encoding="utf-8")
    social_src = (ROOT / "kitchen" / "social.py").read_text(encoding="utf-8")
    from kitchen import cooking
    assert "今晚" not in ui_src
    assert "今晚" not in social_src
    photo_src = (ROOT / "kitchen" / "photo_inbox.py").read_text(encoding="utf-8")
    assert "今晚" not in photo_src
    assert "食材识别" in cooking.PROMPT_RECOGNIZE
    assert "今晚吃什么" not in cooking.PROMPT_RECOGNIZE
    assert "灶台私厨" not in cooking.PROMPT_RECOGNIZE
    assert "brand.SKILL_COOKING_NAME" in ui_src


def test_ui_and_notifier_use_brand_constant():
    from kitchen import brand, omni_realtime

    prompt = omni_realtime.build_system_prompt(None)
    assert f"你是{brand.BRAND_NAME}的实时语音伙伴" in prompt
    board_src = (ROOT / "kitchen" / "board.py").read_text(encoding="utf-8")
    ui_src = (ROOT / "kitchen" / "board_ui.py").read_text(encoding="utf-8")
    notifier_src = (ROOT / "kitchen" / "notifier.py").read_text(encoding="utf-8")
    voice_src = (ROOT / "kitchen" / "local_voice.py").read_text(encoding="utf-8")
    assert "brand.BRAND_TITLE" in board_src
    assert "brand.BRAND_NAME" in ui_src
    assert "brand.BRAND_NAME" in notifier_src
    assert "{brand.BRAND_NAME}" in voice_src