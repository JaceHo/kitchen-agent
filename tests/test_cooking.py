#!/usr/bin/env python3
"""技能二：识别解析容错、菜谱检索、会话状态机（全部离线 stub）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitchen.cooking import (CookSession, _jaccard, inventory_from_photos,
                            inventory_questions, load_recipes, merge_inventory,
                            parse_json_loose, recommend, recipe_needs)


def test_parse_loose_fixes_broken_json():
    bad = '{"dishes:[{"name":"西红柿炒鸡蛋"}]}'
    d = parse_json_loose(bad)
    assert d and d["dishes"][0]["name"] == "西红柿炒鸡蛋", d
    assert parse_json_loose("完全不是JSON") is None


def test_recommend_full_match():
    hits = recommend(["西红柿", "鸡蛋"])
    names = [h["name"] for h in hits]
    assert hits[0]["score"] == 1.0 and "西红柿炒鸡蛋" in names, names


def test_recommend_partial_and_missing():
    hits = recommend(["土豆"])
    assert any(h["name"] == "酸辣土豆丝" for h in hits)
    part = [h for h in hits if h["missing"]]
    assert part, hits  # 缺配菜的会带 missing 说明


def test_avoid_tags():
    hits = recommend(["土豆"], avoid_tags=("辣",))
    assert all("辣" not in h["tags"] for h in hits), hits


def test_inventory_questions_excludes_seen():
    qs = inventory_questions(["西红柿", "鸡蛋"])
    assert qs and len(qs) <= 2, qs
    blob = " ".join(qs)
    assert "西红柿" not in blob and "鸡蛋" not in blob, blob
    assert "冰箱" in blob or "柜子" in blob, blob


def test_inventory_main_ingredient_first():
    # 主材优先：第一问必须出主材（决定吃什么方向），而不是配菜
    qs = inventory_questions([])
    mains = ["五花肉", "猪里脊", "牛肉", "鸡肉", "鸡翅", "排骨", "鸡蛋", "豆腐"]
    assert any(m in qs[0] for m in mains), qs[0]


def test_inventory_cooccurrence_driven():
    # 见过西红柿 -> 第一问必含与它共现的食材（缺什么问什么），而非固定序凑巧
    qs = inventory_questions(["西红柿"])
    assert "鸡蛋" in qs[0] or "牛腩" in qs[0], qs[0]


def test_merge_inventory_dedup():
    merged = merge_inventory(["西红柿", "鸡蛋"], ["鸡蛋", "土豆"])
    assert merged == ["西红柿", "鸡蛋", "土豆"], merged
    assert merge_inventory(["Tomato", "tomato"]) == ["西红柿"]  # 归一化到标准名再去重（探针 V4）
    assert merge_inventory(["tomatoes", "西红柿"]) == ["西红柿"]  # 跨语言同义折叠


def test_decide_before_shopping():
    # 决策时序：盘点(视觉+口头) -> 推荐 -> 才轮到人拿菜
    seen = ["西红柿"]                       # 台面上看见的
    qs = inventory_questions(seen)
    assert any("鸡蛋" in q for q in qs), qs   # 盲区被问出来
    stock = merge_inventory(seen, ["鸡蛋"])   # 用户口头确认有鸡蛋
    hits = recommend(stock)
    assert hits[0]["name"] == "西红柿炒鸡蛋" and hits[0]["score"] == 1.0, hits


def test_inventory_from_photos_merges_and_tolerates_failure():
    # 2026-12-20：原用 f"食材-{path}" 假串区分帧，背景污染白名单上线后非食材
    # 一律丢弃；改用不同真实食材区分帧，保留「去重+失败帧不阻断」原语义。
    frame_ingredient = {"a.jpg": "西红柿", "b.jpg": "鸡蛋"}

    def fake_recognize(path, **kw):
        if "bad" in path:
            raise RuntimeError("timeout")
        return {"ingredients": [frame_ingredient[path]]}
    r = inventory_from_photos(["a.jpg", "bad.jpg", "b.jpg", "a.jpg"],
                              recognize=fake_recognize)
    assert r["ingredients"] == ["西红柿", "鸡蛋"], r  # 去重+失败帧不阻断
    assert r["failed"] == 1 and r["sources"] == 4, r


def test_recommend_diversity_no_dup_pair():
    # 「撞车」去重：top2 不许是同一食材组合的两个名字（Jaccard>0.6 跳过后补位）
    fake = [
        {"name": "菜A", "needs": ["西红柿", "鸡蛋"], "steps": ["1", "2", "3"],
         "mins": 10, "tags": []},
        {"name": "菜B", "needs": ["西红柿", "鸡蛋"], "steps": ["1", "2", "3"],
         "mins": 10, "tags": []},   # 与 A 完全同组 —— 应被去重
        {"name": "菜C", "needs": ["土豆", "青椒"], "steps": ["1", "2", "3"],
         "mins": 12, "tags": []},
    ]
    hits = recommend(["西红柿", "鸡蛋", "土豆", "青椒"], recipes=fake, top_k=2)
    names = [h["name"] for h in hits]
    assert len(hits) == 2 and "菜B" not in names and "菜C" in names, names


def test_jaccard_threshold():
    assert _jaccard(["a", "b"], ["a", "b"]) == 1.0
    assert abs(_jaccard(["a", "b"], ["a", "c"]) - 1 / 3) < 1e-9
    assert _jaccard(["a", "b"], ["c", "d"]) == 0.0


def test_ingredient_aliases():
    # 刁钻探针 A（2026-12-18）：VLM/用户叫法 → 词库标准名，否则「番茄+鸡蛋」少推、「马铃薯」零推
    assert recommend(["番茄", "鸡蛋"])[0]["name"] == "西红柿炒鸡蛋"
    by_alias = {h["name"] for h in recommend(["马铃薯"])}
    by_std = {h["name"] for h in recommend(["土豆"])}
    assert by_alias == by_std
    by_corn_alias = {h["name"] for h in recommend(["苞米"])}
    by_corn = {h["name"] for h in recommend(["玉米"])}
    assert by_corn_alias == by_corn


def test_recommend_or_tell_fallback():
    from kitchen.cooking import recommend_or_tell
    r = recommend_or_tell([])
    assert r["dishes"] == [] and "拍一下" in r["message"]
    r = recommend_or_tell(["西瓜"])
    assert r["dishes"] == [] and "凑不出一道菜" in r["message"]
    r = recommend_or_tell(["西红柿", "鸡蛋"])
    assert len(r["dishes"]) == 2 and r["message"] == ""


def test_recipes_snapshot_wellformed():
    rs = load_recipes()
    assert len(rs) >= 48
    for r in rs:
        assert r["name"] and 1 <= len(recipe_needs(r)) <= 6, r["name"]
        assert 3 <= len(r["steps"]) <= 8, r["name"]
        assert all(len(s) >= 2 for s in r["steps"]), r["name"]  # 步骤非空泛（防漂移）
        assert isinstance(r.get("mins", 0), int), r["name"]


def test_session_flow():
    dish = {"name": "测试菜", "needs": ["a", "b"], "mins": 5,
            "steps": ["切菜", "下锅", "出锅"], "timers": [{"at": 2, "sec": 10}]}
    said, shown = [], []
    s = CookSession(dish, {"voice": said.append, "screen": shown.append})
    s.start()
    r = s.next()
    assert "第1步" in r["voice"]
    r = s.next()
    assert r["timer"]["sec"] == 10 and "计时" in r["voice"]
    r = s.repeat()
    assert "重复一遍" in r["voice"]
    r = s.switch(3)
    assert "第3步" in r["voice"]
    r = s.next()
    assert r["done"] and len(said) >= 5


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("test_cooking OK")


def test_recommend_or_tell_unknown_ingredients_actionable():
    from kitchen.cooking import recommend_or_tell
    r = recommend_or_tell(["纸巾", "塑料包装物", "白色盒子"])
    assert r["dishes"] == []
    assert "没认出熟悉的食材" in r["message"] and "纸巾" in r["message"]
    assert "凑不出一道菜" in r["message"]
