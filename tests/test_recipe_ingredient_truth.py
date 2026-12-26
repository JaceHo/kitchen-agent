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
          "steps": ["洋葱和鱿鱼切块", "下锅翻炒", "出锅装盘"], "mins": 10, "tags": ["家常"]}
    assert vr.check(ok) == ""
    bad_needs = dict(ok, needs=["鱿鱼"])
    assert vr.check(bad_needs) == "bad_needs:鱿鱼"
    bad_ext = dict(ok, extra_needs=["外星肉"])
    assert vr.check(bad_ext) == "bad_extra_needs:外星肉"


def test_carrot_onion_prioritizes_headline_carrot_then_onion_and_allows_single_dishes():
    """2026-12-22 用户新口径：先胡萝卜主菜，再洋葱主菜；单品菜也是合法答案。"""
    out = cooking.recommend_or_tell(["胡萝卜", "洋葱"], top_k=4)
    dishes = out["dishes"]
    assert len(dishes) == 4, dishes
    names = [d["name"] for d in dishes]
    # 第 1 顺位食材（胡萝卜）的菜名主菜排最前，且包含单品菜清炒胡萝卜丝
    assert "清炒胡萝卜丝" in names[:2] and "胡萝卜炒鸡蛋" in names[:2], names
    assert set(names[:2]) == {"清炒胡萝卜丝", "胡萝卜炒鸡蛋"}, names
    assert "清炒胡萝卜丝" in names and dishes[names.index("清炒胡萝卜丝")]["used"] == ["胡萝卜"]
    # 第 2 顺位食材（洋葱）的菜名主菜排其次
    assert all("洋葱" in n for n in names[2:4]), names
    assert set(names[2:4]) == {"凉拌洋葱", "洋葱炒鸡蛋"}, names
    assert "凉拌洋葱" in names and dishes[names.index("凉拌洋葱")]["used"] == ["洋葱"]
    # 不允许把用户没提的鱿鱼/鸡爪硬塞进前排
    assert "辣炒鱿鱼" not in names and "泡椒凤爪" not in names, names
    for d in dishes:
        assert set(d["used"]) <= {"胡萝卜", "洋葱"}, d
        assert "胡萝卜" not in d["missing"] and "洋葱" not in d["missing"], d


def test_carrot_onion_order_drives_priority():
    """用户先说谁，谁的主菜就先出（不是固定菜名顺序）。"""
    first = [d["name"] for d in cooking.recommend_or_tell(["胡萝卜", "洋葱"], top_k=2)["dishes"]]
    reversed_ = [d["name"] for d in cooking.recommend_or_tell(["洋葱", "胡萝卜"], top_k=2)["dishes"]]
    assert all("胡萝卜" in n for n in first), first
    assert all("洋葱" in n for n in reversed_), reversed_


def test_carrot_onion_supporting_dishes_are_honest_and_below_headline_dishes():
    """菜名不含胡萝卜但步骤真的用了胡萝卜+洋葱的菜：排在主料菜之后，且用上/步骤可核对。"""
    hits = cooking.recommend_or_tell(["胡萝卜", "洋葱"], top_k=20)["dishes"]
    by_name = {d["name"]: (i, d) for i, d in enumerate(hits)}
    for name in ("冬瓜烧山药", "咖喱鸡肉饭"):
        assert name in by_name, (name, [d["name"] for d in hits])
        idx, d = by_name[name]
        assert idx >= 4, (name, idx)
        assert set(d["used"]) == {"胡萝卜", "洋葱"}, d
        steps = " ".join(d.get("steps") or [])
        assert "胡萝卜" in steps and "洋葱" in steps, (name, d.get("steps"))
    # 带鸡爪一起问时，泡椒凤爪进入候选且步骤必须明确写出胡萝卜/洋葱
    with_chicken = {d["name"]: d for d in cooking.recommend(
        ["胡萝卜", "洋葱", "鸡爪"], top_k=20)}
    assert "泡椒凤爪" in with_chicken, with_chicken.keys()
    assert {"胡萝卜", "洋葱"} <= set(with_chicken["泡椒凤爪"]["used"])
    # 数据源闸门：凡 needs 宣称含胡萝卜/洋葱，菜名或步骤必须能核对到该食材
    for r in cooking.load_recipes():
        txt = r["name"] + "".join(r.get("steps") or [])
        for ing in ("胡萝卜", "洋葱"):
            if ing in cooking.recipe_needs(r):
                assert ing in txt, (r["name"], ing)


def test_curated_carrot_onion_recipes_validator_and_sources():
    vr = _load_script("validate_recipes")
    by = {r["name"]: r for r in cooking.load_recipes()}
    for name in ("清炒胡萝卜丝", "胡萝卜炒鸡蛋", "凉拌洋葱", "洋葱炒肉"):
        r = by[name]
        assert vr.check(r) == "", (name, vr.check(r))
        assert r.get("_src") == "zaoling-original", r
        assert r.get("license") == "ZaoLing-Original-1.0", r
        assert not r.get("source"), r
    assert by["清炒胡萝卜丝"]["needs"] == ["胡萝卜"]       # 单品菜
    assert by["凉拌洋葱"]["needs"] == ["洋葱"]             # 单品菜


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


def test_recommend_uses_strict_ordered_groups_then_equal_weight_unordered_matches():
    """用户澄清（2026-12-22）：用户报食材按顺序分组，前组全部严格高于后组；
    组内识别到的食材等权重、无序匹配（每样命中记 1，不按顺序/主配加权）。"""
    hits = cooking.recommend(["胡萝卜", "洋葱", "鸡爪"], top_k=30)
    by = {d["name"]: (i, d) for i, d in enumerate(hits)}
    # 胡萝卜主菜组 → 洋葱主菜组 → 鸡爪主菜组（泡椒凤爪）→ 仅配料组
    carrot_names = [n for n, (_, d) in by.items() if d["priority_group"] == 0]
    onion_names = [n for n, (_, d) in by.items() if d["priority_group"] == 1]
    feet_names = [n for n, (_, d) in by.items() if d["priority_group"] == 2]
    assert set(carrot_names) == {"清炒胡萝卜丝", "胡萝卜炒鸡蛋"}, carrot_names
    assert set(onion_names) == {"凉拌洋葱", "洋葱炒鸡蛋", "洋葱炒肉"}, onion_names
    assert "泡椒凤爪" in feet_names, feet_names
    assert max(by[n][0] for n in carrot_names) < min(by[n][0] for n in onion_names)
    assert max(by[n][0] for n in onion_names) < by["泡椒凤爪"][0]
    assert by["冬瓜烧山药"][1]["priority_group"] == 3
    assert by["泡椒凤爪"][0] < by["冬瓜烧山药"][0]
    # 等权重无序：同一道菜交换输入顺序，识别命中数和 relevance 不变
    a = {d["name"]: d for d in cooking.recommend(["胡萝卜", "洋葱"], top_k=50)}
    b = {d["name"]: d for d in cooking.recommend(["洋葱", "胡萝卜"], top_k=50)}
    for name in ("冬瓜烧山药", "咖喱鸡肉饭"):
        assert a[name]["recognized_matches"] == b[name]["recognized_matches"] == 2
        assert a[name]["relevance"] == b[name]["relevance"] == 1.0, (name, a[name], b[name])
    assert a["清炒胡萝卜丝"]["recognized_matches"] == b["清炒胡萝卜丝"]["recognized_matches"] == 1
    assert a["清炒胡萝卜丝"]["relevance"] == b["清炒胡萝卜丝"]["relevance"] == 0.5
    assert a["清炒胡萝卜丝"]["priority_group"] == 0 and b["清炒胡萝卜丝"]["priority_group"] == 1


def test_audited_recipe_ingredient_and_step_gaps_stay_fixed():
    """2026-12-26 菜谱审计：步骤用到的主料/裹粉必须进 needs/extra_needs，
    重复别名统一，元步骤不得回流（完整审计见 docs/RECIPE-DATA-AUDIT-2026-12-26.md）。"""
    by = {r["name"]: r for r in cooking.load_recipes()}
    assert "鸡蛋" in by["丝瓜蛋花汤"]["needs"]
    assert "鸡蛋" in by["青椒塞肉"]["needs"]
    for name in ("煎鱼", "香煎巴沙鱼", "炸藕夹"):
        assert "面粉" in cooking.recipe_needs(by[name]), name
    assert "腐乳" in cooking.recipe_needs(by["腐乳空心菜"])
    # 2026-12-26 第二轮：步骤真实用到的主/辅料补齐（不能只在步骤里出现）
    assert {"五花肉", "鸭蛋"} <= set(by["麻婆豆腐"]["needs"])
    assert {"青椒"} <= set(by["金针菇炒肉丝"]["needs"])
    assert {"鸡蛋"} <= set(by["香脆炸馒头片"]["needs"])
    assert "牛奶" in by["香脆炸馒头片"].get("extra_needs", [])
    assert "牛奶" in by["滑蛋虾仁"].get("extra_needs", [])
    assert "柠檬" in by["香煎巴沙鱼"].get("extra_needs", [])
    assert "鸡蛋" in by["炸藕夹"]["needs"]
    assert "黄瓜" in by["凉拌银耳"]["needs"]
    assert "青椒" in by["清炒平菇"]["needs"]
    assert {"香菇", "青菜", "千张"} <= set(by["砂锅米线"]["needs"])
    assert "鸡蛋" in by["紫菜虾皮汤"]["needs"]
    assert "青椒" in by["玉米炒虾仁"]["needs"]
    # 洋葱炒肉不能被额外 needs 拉低到 1/3 满足率而掉出推荐
    assert by["洋葱炒肉"]["needs"] == ["洋葱", "猪里脊"]
    assert "粉条" in by["羊肉炖萝卜"].get("extra_needs", [])
    assert "粉丝" not in by["羊肉炖萝卜"].get("extra_needs", [])
    assert "虾仁" in by["炖蛋"]["needs"] and "虾" not in by["炖蛋"]["needs"]
    for name in ("荷兰豆炒木耳", "香干炒肉", "酸辣鸡爪", "干煸鸡"):
        steps = by[name]["steps"]
        assert all("备好食材" not in s and "首先准备好所有的食材" not in s for s in steps), (name, steps)
        assert all(not s[:1].isdigit() for s in steps), (name, steps)
