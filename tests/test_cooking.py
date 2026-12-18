#!/usr/bin/env python3
"""技能二：识别解析容错、菜谱检索、会话状态机（全部离线 stub）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitchen.cooking import (CookSession, inventory_from_photos, inventory_questions,
                            merge_inventory, parse_json_loose, recommend)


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
    assert merge_inventory(["Tomato", "tomato"]) == ["Tomato"]  # 归一化去重


def test_decide_before_shopping():
    # 决策时序：盘点(视觉+口头) -> 推荐 -> 才轮到人拿菜
    seen = ["西红柿"]                       # 台面上看见的
    qs = inventory_questions(seen)
    assert any("鸡蛋" in q for q in qs), qs   # 盲区被问出来
    stock = merge_inventory(seen, ["鸡蛋"])   # 用户口头确认有鸡蛋
    hits = recommend(stock)
    assert hits[0]["name"] == "西红柿炒鸡蛋" and hits[0]["score"] == 1.0, hits


def test_inventory_from_photos_merges_and_tolerates_failure():
    def fake_recognize(path, **kw):
        if "bad" in path:
            raise RuntimeError("timeout")
        return {"ingredients": [f"食材-{path}"]}
    r = inventory_from_photos(["a.jpg", "bad.jpg", "b.jpg", "a.jpg"],
                              recognize=fake_recognize)
    assert r["ingredients"] == ["食材-a.jpg", "食材-b.jpg"], r  # 去重+失败帧不阻断
    assert r["failed"] == 1 and r["sources"] == 4, r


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
    test_parse_loose_fixes_broken_json()
    test_recommend_full_match()
    test_recommend_partial_and_missing()
    test_avoid_tags()
    test_session_flow()
    print("test_cooking OK")
