"""背景污染防护反脆弱测试（2026-12-20 真机事故）。

真实现场：松果CAM 摄像头拍到旁边显示器，桌面上摆着
「newtrend / aiserv / 何岩峙」三个图标，MiniCPM-V 把它们当成食材吐出，
UI 显示「食材：何岩峙、newtrend、aiserv」「没认出熟悉的食材（看到：…）」。

两道防线：
  ① 提示侧负向约束（PROMPT_RECOGNIZE / STRICT 都含「忽略屏幕/文字/图标」）；
  ② 代码侧白名单（inventory_from_photos 盘点层只留 COMMON_INGREDIENTS/PANTRY
     及别名原词），非食材串直接丢弃，不进库存/推荐/UI 提示。

本文件不连模型、不依赖 :8081，全部确定性可复算。
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import cooking  # noqa: E402
from kitchen.cooking import (  # noqa: E402
    COMMON_INGREDIENTS, PANTRY, PROMPT_RECOGNIZE, PROMPT_RECOGNIZE_STRICT,
    _clean_ingredients, _known_ingredients, _norm, inventory_from_photos,
    recommend_or_tell,
)

# 真机事故里被误读的三个词 + 常见背景污染词
POLLUTION = ["何岩峙", "newtrend", "aiserv", "何岩", "Google Play", "登录",
             "文件夹", "Console", "favicon", "README"]


# ---------- ① 提示侧负向约束 ----------

@pytest.mark.parametrize("prompt", [PROMPT_RECOGNIZE, PROMPT_RECOGNIZE_STRICT])
def test_prompt_has_negative_screen_constraint(prompt):
    """两段提示都必须含「忽略屏幕/显示器/文字/图标」约束，防模型侧污染。"""
    assert "忽略" in prompt and "屏幕" in prompt and "图标" in prompt
    assert "真实摆放" in prompt


# ---------- ② 白名单丢弃非食材串 ----------

def test_whitelist_drops_real_incident_words():
    """真机事故三词必须被白名单丢弃。"""
    out = _known_ingredients(POLLUTION)
    assert out == [], out


def test_whitelist_keeps_real_ingredients_and_aliases():
    """合法食材（含别名原词、中英混吐）必须保留，不能误杀。"""
    items = ["西红柿", "鸡蛋", "土豆", "番茄", "tomato", "鸡蛋",
             "小葱", "豆腐", "五花肉"]
    out = _known_ingredients(items)
    assert out == items, out


def test_whitelist_norm_maps_alias_to_canonical():
    """别名归一后必须命中白名单（番茄→西红柿 / tomato→西红柿）。"""
    for alias, canonical in [("番茄", "西红柿"), ("tomato", "西红柿"),
                             ("马铃薯", "土豆"), ("eggs", "鸡蛋")]:
        assert _norm(alias) == canonical
        assert _known_ingredients([alias]) == [alias]


def test_whitelist_source_covers_all_recipe_needs():
    """白名单真源必须覆盖菜谱库全部 needs，否则会漏推可做的菜。"""
    from kitchen.cooking import load_recipes
    wl = cooking._ingredient_whitelist()
    needs = {_norm(n) for r in load_recipes() for n in r["needs"]}
    assert needs <= wl, f"needs not in whitelist: {sorted(needs - wl)}"


# ---------- ③ 盘点层端到端：污染帧不进库存 ----------

def test_inventory_drops_screen_pollution_end_to_end():
    """真机复现：识别器吐出三词+一个真食材，库存只留真食材。"""
    def recognize(photo, **kw):
        return {"ingredients": ["何岩峙", "newtrend", "aiserv", "西红柿"],
                "notes": ""}
    inv = inventory_from_photos(["frame.jpg"], recognize=recognize)
    assert inv["ingredients"] == ["西红柿"], inv
    assert inv["failed"] == 0


def test_inventory_all_pollution_yields_empty_not_fake():
    """整帧全是背景污染 → 库存为空，不伪造任何食材。"""
    def recognize(photo, **kw):
        return {"ingredients": list(POLLUTION), "notes": ""}
    inv = inventory_from_photos(["frame.jpg"], recognize=recognize)
    assert inv["ingredients"] == [], inv
    assert inv["failed"] == 0     # 识别成功，只是没有可用食材


def test_inventory_mixed_frames_pollution_does_not_block_good():
    """一帧污染 + 一帧正常：污染帧不阻断正常帧，也不串入坏词。"""
    def recognize(photo, **kw):
        if "bad" in photo:
            return {"ingredients": ["何岩峙", "newtrend"], "notes": ""}
        return {"ingredients": ["鸡蛋", "土豆"], "notes": ""}
    inv = inventory_from_photos(["bad.jpg", "good.jpg"], recognize=recognize)
    assert inv["ingredients"] == ["鸡蛋", "土豆"], inv
    assert inv["failed"] == 0


# ---------- ④ UI 提示层：污染词不出现在「看到：…」 ----------

def test_recommend_message_never_shows_pollution():
    """盘点后推荐："没认出熟悉的食材（看到：…）" 不得再泄漏背景词。"""
    def recognize(photo, **kw):
        return {"ingredients": list(POLLUTION), "notes": ""}
    inv = inventory_from_photos(["frame.jpg"], recognize=recognize)
    res = recommend_or_tell(inv["ingredients"])
    msg = res.get("message", "")
    for word in POLLUTION:
        assert word not in msg, (word, msg)


# ---------- ⑤ 对抗：不破坏既有清洗/形状契约 ----------

def test_clean_then_whitelist_does_not_crash_on_dirty_shapes():
    """脏形状（None/dict/bool/数字）先清洗再过白名单，不崩。"""
    dirty = [None, {"x": 1}, True, " ", "鸡蛋", "西红柿", 3]
    cleaned = _clean_ingredients(dirty)
    out = _known_ingredients(cleaned)
    assert "鸡蛋" in out and "西红柿" in out
    assert all(isinstance(x, str) for x in out)


def test_pantry_is_allowed_into_inventory():
    """佐料（小葱/大蒜等）是真食材，允许进库存；只是不进 needs。"""
    wl = cooking._ingredient_whitelist()
    for x in PANTRY:
        assert _norm(x) in wl, x


# ---------- ⑥ 单点收口：recognize_ingredients 自身也过白名单（板端 UI 直连路径） ----------

def test_recognize_ingredients_filters_non_food_directly(monkeypatch):
    """板端 UI 直接调 recognize_ingredients，污染词不得从这里漏出。"""
    from kitchen import cooking
    raw = '{"ingredients": ["何岩峙", "newtrend", "aiserv", "西红柿", "鸡蛋（煎蛋）"], "notes": ""}'
    monkeypatch.setattr(cooking, "_ask_vision", lambda *a, **k: raw)
    out = cooking.recognize_ingredients("/tmp/x.jpg", api="http://unused/v1", model="m")
    assert out["ingredients"] == ["西红柿", "鸡蛋"], out


def test_recognize_ingredients_47_variants_and_retry_when_all_filtered(monkeypatch):
    """4.7-1B 兼容：中文变体/英文别名归一，白名单全滤空时走严格重试。"""
    answers = iter([
        '{"ingredients": ["番茄酱", "欧芹"], "notes": "首答全被白名单滤掉"}',
        '{"ingredients": ["土豆块", "煎蛋"], "notes": "重试成功"}',
    ])
    calls = []
    def fake(*a, **k):
        calls.append(1)
        return next(answers)
    monkeypatch.setattr(cooking, "_ask_vision", fake)
    out = cooking.recognize_ingredients("/tmp/x.jpg", api="http://unused/v1", model="m")
    assert out["ingredients"] == ["土豆", "鸡蛋"], out
    assert len(calls) == 2
    monkeypatch.setattr(cooking, "_ask_vision",
                        lambda *a, **k: '{"ingredients": ["tomatoes", "eggs"], "notes": ""}')
    out2 = cooking.recognize_ingredients("/tmp/x.jpg", api="http://unused/v1", model="m")
    assert out2["ingredients"] == ["西红柿", "鸡蛋"], out2


def test_known_ingredients_handles_bracket_and_slash_modifiers():
    assert _known_ingredients(["鸡蛋（煎蛋）", "土豆(切块)", "番茄/西红柿", "salt and pepper"]) == \
        ["鸡蛋", "土豆", "番茄"]


@pytest.mark.parametrize("prompt", [PROMPT_RECOGNIZE, PROMPT_RECOGNIZE_STRICT])
def test_prompt_defaults_to_empty_not_guess(prompt):
    """真机复现：无食材的显示器帧旧提示仍吐「土豆/豆腐」（都在示例里）。
    新提示必须要求：无真实食材返回空数组、不猜不凑数、屏幕里的食物不算。"""
    assert "空数组" in prompt and "不要猜" in prompt
    assert "屏幕/图片里的食物" in prompt
    assert "如：西红柿、鸡蛋" not in prompt
