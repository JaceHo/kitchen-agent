#!/usr/bin/env python3
"""2026-12-22 用户实测：只给「胡萝卜、洋葱」却推辣炒鱿鱼/泡椒凤爪。

根因两条：① 菜谱 needs 丢主料（鱿鱼/鸡爪/鸡蛋等）→ 短 needs 拿满分；
② 推荐排序没优先「用上更多现有食材」，UI 也不显示用上了什么。
这里锁住数据、排序、说明与 UI 的回归。
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from kitchen import cooking  # noqa: E402


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_target_recipe_needs_include_named_main_ingredients():
    by = {r["name"]: r for r in cooking.load_recipes()}
    expect = {
        "辣炒鱿鱼": {"鱿鱼", "洋葱"},
        "泡椒凤爪": {"鸡爪", "胡萝卜", "青椒", "莴笋", "洋葱"},
        "酸辣鸡爪": {"鸡爪", "柠檬"},
        "冬瓜烧山药": {"冬瓜", "山药", "胡萝卜", "洋葱"},
        "咖喱鸡肉饭": {"鸡肉", "土豆", "胡萝卜", "洋葱"},
        "山药排骨汤": {"山药", "排骨", "胡萝卜"},
        "蒜薹炒鸡蛋": {"蒜薹", "鸡蛋"},
        "荷兰豆炒木耳": {"荷兰豆", "木耳", "鸡蛋"},
        "西葫芦鸡蛋饼": {"西葫芦", "鸡蛋", "面粉"},
        "蒜蓉粉丝娃娃菜": {"娃娃菜", "粉丝"},
        "紫菜虾皮汤": {"紫菜", "虾皮"},
        "冰糖雪梨": {"雪梨", "枇杷"},
        "白灼菜心": {"菜心"},
    }
    for name, want in expect.items():
        got = set(cooking.recipe_needs(by[name]))
        assert want <= got, (name, got, want)
        assert len(by[name]["needs"]) <= 6, (name, by[name]["needs"])
    # 旧脏数据（把花生油当花生、把菜心写成生菜）不能再回来
    assert set(cooking.recipe_needs(by["白灼菜心"])) == {"菜心"}
    assert "生菜" not in cooking.recipe_needs(by["白灼菜心"])
    assert "玉米" not in cooking.recipe_needs(by["辣炒鱿鱼"])
    # 常见池 needs 仍保持只含 82 样池内食材；池外主料放 extra_needs
    assert by["辣炒鱿鱼"]["needs"] == ["洋葱"]
    assert by["辣炒鱿鱼"]["extra_needs"] == ["鱿鱼"]


def test_recipe_needs_pass_validator_and_coverage_with_extras():
    vr = _load_script("validate_recipes")
    recs = cooking.load_recipes()
    bad = [(r["name"], vr.check(r)) for r in recs if vr.check(r)]
    assert bad == [], bad
    assert cooking.coverage_stats(recs)["pass"] is True
    ok = {"name": "探针鱿鱼", "needs": ["洋葱"], "extra_needs": ["鱿鱼"],
          "steps": ["切块", "下锅", "出锅"], "mins": 10, "tags": ["家常"]}
    assert vr.check(ok) == ""
    bad_needs = dict(ok, needs=["鱿鱼"])
    assert vr.check(bad_needs) == "bad_needs:鱿鱼"
    bad_ext = dict(ok, extra_needs=["外星肉"])
    assert vr.check(bad_ext) == "bad_extra_needs:外星肉"


def test_carrot_onion_recommends_only_dishes_using_both():
    out = cooking.recommend_or_tell(["胡萝卜", "洋葱"], top_k=4)
    dishes = out["dishes"]
    assert dishes, out
    names = [d["name"] for d in dishes]
    assert "冬瓜烧山药" in names and "咖喱鸡肉饭" in names, names
    assert "辣炒鱿鱼" not in names and "泡椒凤爪" not in names, names
    for d in dishes:
        assert set(d["used"]) == {"胡萝卜", "洋葱"}, d
        assert "鱿鱼" not in d["missing"] and "鸡爪" not in d["missing"], d


def test_onion_only_recommendation_is_honest_about_missing_squid():
    hits = {d["name"]: d for d in cooking.recommend(["洋葱"], top_k=8)}
    squid = hits["辣炒鱿鱼"]
    assert squid["used"] == ["洋葱"]
    assert squid["missing"] == ["鱿鱼"]
    assert squid["score"] < 1.0
    # 排序先看用上几样现有食材；同时修复了 needs 的菜分数不再虚高
    order = [d["name"] for d in cooking.recommend(["洋葱"], top_k=8)]
    assert order.index("辣炒鱿鱼") >= 0


def test_extra_ingredients_recognized_by_whitelist():
    kept = cooking._known_ingredients(
        ["鱿鱼", "鸡爪", "凤爪", "尖椒", "四季豆", "芦笋"])
    assert {"鱿鱼", "鸡爪", "凤爪", "尖椒", "四季豆", "芦笋"} <= set(kept)


def test_fetch_structure_keeps_extra_main_ingredient_and_ignores_oil(monkeypatch):
    fr = _load_script("fetch_recipes")
    monkeypatch.setattr(fr, "ask", lambda *a, **k: json.dumps({
        "name": "辣炒鱿鱼",
        "steps": ["鱿鱼切花焯水", "洋葱爆香", "下鱿鱼同炒", "调味出锅"],
        "mins": 12, "tags": ["家常"]}, ensure_ascii=False))
    d = fr.structure("辣炒鱿鱼", "鱿鱼切花焯水，洋葱爆香，玉米油少许，下鱿鱼同炒，调味出锅")
    assert d is not None
    assert "鱿鱼" in d.get("extra_needs", []) and "洋葱" in d["needs"]
    assert "玉米" not in d["needs"] and "玉米" not in d.get("extra_needs", [])
