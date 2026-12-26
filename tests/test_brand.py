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
    assert brand.SKILL_VOICE_NAME == "语音模式"
    assert brand.SKILL_VOICE_DESC == "带上下文的 AI 自由问答"
    assert "语音模式（带上下文的 AI 自由问答）" in brand.BRAND_DESC_ZH


def test_app_yaml_brand_and_compatibility_id():
    cfg = yaml.safe_load((ROOT / "board_app" / "app.yaml").read_text(encoding="utf-8"))
    assert cfg["id"] == "kitchen_agent"      # 兼容板端目录/launcher
    assert cfg["name"] == "ZaoLing"
    assert cfg["name[zh]"] == "灶灵"
    assert cfg["author"] == "Jace / ZaoLing"
    assert "ZaoLing" in cfg["desc"]
    assert "Stove Sentinel" in cfg["desc"] and "Kitchen Private Chef" in cfg["desc"]
    assert "灶台哨兵" in cfg["desc[zh]"] and "灶台私厨" in cfg["desc[zh]"]
    assert "语音模式（带上下文的 AI 自由问答）" in cfg["desc[zh]"]
    assert "Voice Mode" in cfg["desc"] and "contextual AI free Q&A" in cfg["desc"]
    assert "今晚吃什么" not in cfg["desc[zh]"]


def test_board_icon_is_160_rgba_png():
    from PIL import Image

    icon = (ROOT / "board_app" / "icon.png").read_bytes()
    assert icon[:8] == b"\x89PNG\r\n\x1a\n"
    w, h, depth, ctype = struct.unpack(">IIBB", icon[16:26])
    assert (w, h, depth, ctype) == (160, 160, 8, 6)
    assert len(icon) > 1000
    im = Image.open(ROOT / "board_app" / "icon.png").convert("RGBA")
    # launcher 上应直接叠在深色背景上：四角透明，不能是一块不透明深色方形底板
    for xy in ((0, 0), (159, 0), (0, 159), (159, 159)):
        assert im.getpixel(xy)[3] == 0, xy
    assert im.getpixel((80, 80))[3] > 200
    transparent = im.getchannel("A").histogram()[0]
    assert transparent > 160 * 160 * 0.35


def test_board_icon_lottie_is_rlottie_shape_only_and_animated():
    import json

    doc = json.loads((ROOT / "board_app" / "icon.json").read_text(encoding="utf-8"))
    assert doc["v"].split(".")[0] == "5"
    assert doc["fr"] >= 24 and doc["op"] > doc["ip"]
    assert doc["w"] == doc["h"] and doc["w"] >= 256
    assert doc.get("assets", []) == []       # rlottie 不接 image loader：禁止位图资产
    assert all(layer.get("ty") == 4 for layer in doc["layers"])
    names = {layer.get("nm") for layer in doc["layers"]}
    assert {"ZaoLing mascot", "lid_dome", "lid_rim"} <= names
    assert any(n and (n.startswith("ember") or n.startswith("sparkle")) for n in names)

    def has_keyframes(node):
        if isinstance(node, dict):
            if node.get("a") == 1 and isinstance(node.get("k"), list) and node["k"]:
                return True
            return any(has_keyframes(v) for v in node.values())
        if isinstance(node, list):
            return any(has_keyframes(v) for v in node)
        return False

    assert has_keyframes(doc["layers"])
    # 循环首尾必须闭合（2.4s 循环无跳帧）
    rot = next(l for l in doc["layers"] if l["nm"] == "ZaoLing mascot")["ks"]
    assert rot["r"]["a"] == 1 and rot["s"]["a"] == 1
    assert rot["r"]["k"][0]["s"] == rot["r"]["k"][-1]["s"]
    assert rot["s"]["k"][0]["s"] == rot["s"]["k"][-1]["s"]


def test_board_icon_lottie_animation_is_visible_at_launcher_size():
    """防回归：160px launcher 上要明显灵动，且全程不发胖（宽高比不高于静止轮廓）。"""
    import json

    doc = json.loads((ROOT / "board_app" / "icon.json").read_text(encoding="utf-8"))
    layers = {layer["nm"]: layer for layer in doc["layers"]}
    assert doc["fr"] == 30 and doc["op"] == 72      # 72 帧 / 2.4s 循环
    for nm in ("sparkle 1", "sparkle 2"):
        assert nm in layers, nm

    def values(anim):
        assert anim["a"] == 1 and len(anim["k"]) >= 2
        return [kf["s"] for kf in anim["k"]]

    # 主体：明显起跳（>24px）、修长拉伸（scaleY 到 106%+、scaleX 收窄到 97%-），
    # 且任何关键帧都不比静止轮廓更宽/更矮（scaleX <= 100 且 scaleX/scaleY <= 1）。
    mk = layers["ZaoLing mascot"]["ks"]
    ys = [v[1] for v in values(mk["p"])]
    assert max(ys) - min(ys) >= 24, (min(ys), max(ys))
    scales = values(mk["s"])
    sx = [v[0] for v in scales]
    sy = [v[1] for v in scales]
    assert max(sx) <= 100.01, max(sx)
    assert min(sx) <= 97 and max(sy) >= 106
    assert all(v[0] / v[1] <= 1.0001 for v in scales), [v for v in scales if v[0] / v[1] > 1.0001]
    assert (scales[0][0], scales[0][1]) == (100, 100) and scales[0] == scales[-1]
    assert mk["p"]["k"][0]["s"] == mk["p"]["k"][-1]["s"]

    # 锅盖：独立弹起（>=20px）+ 倾斜回弹，不是旧版的 5px 微动
    dome = layers["lid_dome"]["ks"]
    dy = [v[1] for v in values(dome["p"])]
    dr = [v[0] for v in values(dome["r"])]
    assert max(dy) - min(dy) >= 20, (min(dy), max(dy))
    assert max(dr) - min(dr) >= 6.5, (min(dr), max(dr))
    assert layers["lid_dome"]["parent"] == layers["ZaoLing mascot"]["ind"]
    assert layers["lid_rim"]["parent"] == layers["ZaoLing mascot"]["ind"]

    # 表情：眼睛有眨眼（scaleY 压到 <=20%），笑脸有开合
    mascot_grps = {g.get("nm"): g for g in layers["ZaoLing mascot"]["shapes"] if isinstance(g, dict)}
    eyes_tr = next(it for it in mascot_grps["eyes"]["it"] if it.get("ty") == "tr")
    eye_sy = [v[1] for v in values(eyes_tr["s"])]
    assert min(eye_sy) <= 20, eye_sy
    smile_tr = next(it for it in mascot_grps["smile"]["it"] if it.get("ty") == "tr")
    smile_sx = [v[0] for v in values(smile_tr["s"])]
    assert max(smile_sx) - min(smile_sx) >= 10, smile_sx

    # 星芒：有独立透明度/缩放关键帧，首尾透明；不再有像气泡的圆火星
    assert not any(nm.startswith("ember") for nm in layers)
    for nm in ("sparkle 1", "sparkle 2"):
        ks = layers[nm]["ks"]
        op = values(ks["o"])
        assert op[0] == [0] and op[-1] == [0] and max(op) == [100], (nm, op)
        assert ks["s"]["a"] == 1 and ks["s"]["k"][0]["s"] == ks["s"]["k"][-1]["s"], nm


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