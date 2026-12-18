#!/usr/bin/env python3
"""技能二：识别解析容错、菜谱检索、会话状态机（全部离线 stub）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel.cooking import (CookSession, parse_json_loose, recommend)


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
