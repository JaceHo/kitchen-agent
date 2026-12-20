#!/usr/bin/env python3
"""dev mode 刁钻轮 FL1–FL6：新流量（食材池 / 手机补拍 / 语音编排）的时序与数据边界。

覆盖六条真实用户旅程上的裂缝：
- FL1 IngredientPool 脏输入不崩、别名操作（remove/restore/toggle/is_excluded/sources_of）同口径；
- FL2 口述食材的否定作用域不被「和/、」截断（含后置「也没有/都没有」）；
- FL3 补拍账本坏行/半行/脏 ts 不拖垮 receive/status/history，新记录还能独立落行；
- FL4 request/merge 单字符串不逐字拆、别名合并 added 不虚增；
- FL5 选菜阶段空 ASR / 纯标点不误选第一道菜；
- FL6 VoiceFlow 注入 now 穿透到 CookSession.start 让计时兑现，脏 available/盘点返回不崩。
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen.ingredient_pool import (IngredientPool,  # noqa: E402
                                     parse_spoken_ingredients)
from kitchen.photo_inbox import (MAX_BYTES, PhotoInbox,  # noqa: E402
                                 merge_uploads)
from kitchen.voice_flow import VoiceFlow  # noqa: E402


def _png(color=(120, 60, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), color).save(buf, format="PNG")
    return buf.getvalue()


def _sinks():
    out = {"voice": [], "screen": []}
    return out, {"voice": out["voice"].append, "screen": out["screen"].append}


# ---------------------------------------------------------------- FL1 食材池
def test_fl1_pool_scalar_and_dirty_names_do_not_crash():
    p = IngredientPool()
    assert p.add(5, "camera") == []
    assert p.add(None, "phone") == []
    assert p.add({"x": 1}, "voice") == []
    assert p.all_names() == []
    assert p.add([None, "鸡蛋", 3, "", ["x"], True, " 鸡蛋 "], "camera") == ["鸡蛋"]
    assert p.all_names() == ["鸡蛋"]
    assert p.sources_of("鸡蛋") == ["camera"]
    assert p.snapshot() == {
        "items": [{"name": "鸡蛋", "sources": ["camera"], "excluded": False}],
        "active": ["鸡蛋"], "excluded": [],
    }


def test_fl1_pool_sources_mapping_dirty_values():
    p = IngredientPool(sources={
        "camera": 5,
        "phone": [None, "番茄", "西红柿", "", 7],
        "voice": " 鸡蛋 ",
    })
    assert p.all_names() == ["西红柿", "鸡蛋"]
    assert p.source_summary() == "手机1 · 口述1"
    assert IngredientPool(sources="bad").all_names() == []
    assert IngredientPool(sources={"camera": None}).all_names() == []


def test_fl1_pool_alias_remove_restore_toggle_sources_consistent():
    p = IngredientPool()
    assert p.add(["番茄"], "camera") == ["西红柿"]
    assert p.sources_of("番茄") == ["camera"]
    assert p.sources_of(" 西红柿 ") == ["camera"]

    # 用户点掉时用别名「番茄」，规范名与别名的查询/恢复必须一致
    assert p.remove("番茄") is True
    assert p.is_excluded("番茄") is True
    assert p.is_excluded("西红柿") is True
    assert p.active_names() == []

    # 被点掉后同来源/新来源 add 都不能重新激活
    assert p.add(["西红柿"], "phone") == []
    assert p.is_excluded("西红柿") is True
    assert p.sources_of("番茄") == ["camera", "phone"]

    assert p.restore("番茄") is True
    assert p.is_excluded("番茄") is False and p.is_excluded("西红柿") is False
    assert p.active_names() == ["西红柿"]
    assert p.restore("番茄") is False  # 幂等：已恢复再恢复 False

    assert p.toggle("番茄") is False
    assert p.is_excluded("西红柿") is True
    assert p.toggle(" 西红柿 ") is True
    assert p.is_excluded("番茄") is False

    # 未知/非字符串输入不崩，也不制造排除项
    assert p.remove("不存在的菜") is False
    assert p.restore("不存在的菜") is False
    assert p.toggle("不存在的菜") is None
    assert p.remove(123) is False
    assert p.restore(None) is False
    assert p.toggle(None) is None
    assert p.is_excluded(None) is False
    assert p.sources_of(None) == []

    p2 = IngredientPool(["番茄"], excluded=["西红柿"])
    assert p2.is_excluded("番茄") is True and p2.active_names() == []


# ---------------------------------------------------------------- FL2 否定作用域
@pytest.mark.parametrize("text", [
    "没有西红柿和鸡蛋",
    "没有西红柿、鸡蛋",
    "不要西红柿和鸡蛋",
    "也不要西红柿和鸡蛋",
    "也没有鸡蛋",
    "没西红柿跟鸡蛋",
    "没有西红柿以及鸡蛋",
    "没有西红柿，也没有鸡蛋",
    "没有西红柿，鸡蛋也没有",
    "西红柿和鸡蛋都没有",
    "鸡蛋也没了",
    "没有西红柿、鸡蛋！",
])
def test_fl2_spoken_negation_spans_conjunctions(text):
    assert parse_spoken_ingredients(text) == []


@pytest.mark.parametrize("text,expected", [
    ("没有鸡蛋，只有西红柿", ["西红柿"]),
    ("没有西红柿和鸡蛋，只有土豆", ["土豆"]),
    ("没有西红柿，还有鸡蛋", ["鸡蛋"]),
    ("不要西红柿、鸡蛋，来点青菜", ["青菜"]),
    ("没有。西红柿", ["西红柿"]),
    ("还有西红柿和鸡蛋", ["西红柿", "鸡蛋"]),
    ("家里有西红柿和鸡蛋", ["西红柿", "鸡蛋"]),
    ("还有秋葵吗", ["秋葵"]),
])
def test_fl2_spoken_mixed_positive_and_negative_clauses(text, expected):
    assert parse_spoken_ingredients(text) == expected


# ---------------------------------------------------------------- FL3 收件箱坏账本
def test_fl3_status_survives_corrupt_events_and_bad_ts(tmp_path):
    box = PhotoInbox(tmp_path)
    lines = [
        b"null",
        b"[1,2]",
        b'"str"',
        b"\xe8\x8f",  # 半行多字节 UTF-8
        json.dumps({"ts": "bad", "kind": "upload_request"}).encode(),
        json.dumps({"ts": True, "kind": "upload_received"}).encode(),
        json.dumps({"ts": float("nan"), "kind": "upload_received"}).encode(),
        json.dumps({"ts": 123.5, "kind": "upload_request"}).encode(),
    ]
    box.events_path.write_bytes(b"\n".join(lines))  # 注意无结尾换行
    st = box.status()
    assert st["upload_requests"] == 2
    assert st["received"] == 2
    assert st["last_event_ts"] == 123.5

    # 坏尾巴后新写事件必须独立成行，不能被粘进半行坏数据里丢失
    box.request("补拍", dishes=["西红柿炒鸡蛋"])
    st2 = box.status()
    assert st2["upload_requests"] == 3


def test_fl3_receive_and_history_survive_corrupt_consumed(tmp_path):
    box = PhotoInbox(tmp_path)
    img = _png((1, 2, 3))
    h = hashlib.sha256(img).hexdigest()
    raw = (
        b"null\n\"str\"\n[1,2]\n\xff\xfe\n"
        + json.dumps({"sha256": h, "name": "old.png"}, ensure_ascii=False).encode()
        + b"\n"
        + b'{"sha256":"\xe8'  # 无换行的截断半行
    )
    box.consumed_path.write_bytes(raw)

    r_dup = box.receive(img, "fresh.png")
    assert r_dup["ok"] is True and r_dup["duplicate"] is True  # 好账行仍生效
    img2 = _png((9, 9, 9))
    r_new = box.receive(img2, "fresh2.png")
    assert r_new["ok"] is True and r_new["duplicate"] is False

    rows = box.history()
    assert [r["name"] for r in rows] == ["old.png"]
    assert box.status()["consumed"] == 1

    # collect 追加新消费行时，前面无换行的半行坏账不能吞掉新行
    got = box.collect(prepare=False)
    assert len(got) == 1
    assert box.status()["consumed"] == 2
    assert len(box.history()) == 2
    assert box.receive(img2, "fresh2.png")["duplicate"] is True


def test_fl3_history_limit_and_max_bytes_dirty_inputs(tmp_path):
    box = PhotoInbox(tmp_path)
    rows = [
        {"sha256": "a" * 64, "name": "a.png", "ts": 1},
        {"sha256": "b" * 64, "name": "b.png", "ts": 2},
    ]
    box.consumed_path.write_text(
        "null\n" + "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    assert [r["name"] for r in box.history()] == ["b.png", "a.png"]
    assert [r["name"] for r in box.history(limit=1)] == ["b.png"]
    assert [r["name"] for r in box.history(limit="1")] == ["b.png"]
    assert box.history(limit=0) == []
    assert box.history(limit=-5) == []
    assert len(box.history(limit="abc")) == 2
    assert len(box.history(limit=float("inf"))) == 2
    assert len(box.history(limit=True)) == 2
    assert len(box.history(limit=10**9)) == 2

    assert PhotoInbox(tmp_path, max_bytes="abc").max_bytes == MAX_BYTES
    assert PhotoInbox(tmp_path, max_bytes=True).max_bytes == MAX_BYTES
    assert PhotoInbox(tmp_path, max_bytes=0).max_bytes == MAX_BYTES
    assert PhotoInbox(tmp_path, max_bytes=-5).max_bytes == MAX_BYTES
    assert PhotoInbox(tmp_path, max_bytes="1024").max_bytes == 1024


# ---------------------------------------------------------------- FL4 补拍请求与合并口径
def test_fl4_request_dishes_normalization(tmp_path):
    box = PhotoInbox(tmp_path)
    assert box.request("r1", dishes="西红柿炒鸡蛋")["suggested_dishes"] == ["西红柿炒鸡蛋"]
    assert box.request("r2", dishes=["鸡蛋", "鸡蛋", " 西红柿炒蛋 ", None, "", 5, "汤"])[
        "suggested_dishes"] == ["鸡蛋", "西红柿炒蛋", "汤"]
    assert box.request("r3", dishes=5)["suggested_dishes"] == []
    assert box.request("r4", dishes={"x": 1})["suggested_dishes"] == []
    assert box.request("r5", dishes=None)["suggested_dishes"] == []
    assert len(box.request("r6", dishes=["一", "二", "三", "四", "五"])[
        "suggested_dishes"]) == 4


def test_fl4_merge_alias_is_not_counted_as_added(tmp_path):
    box = PhotoInbox(tmp_path)
    assert box.receive(_png((3, 4, 5)), "a.png")["ok"] is True
    out = merge_uploads(
        box, ["番茄"],
        recognize=lambda *a, **kw: {"ingredients": ["西红柿"], "sources": 1, "failed": 0})
    assert out["ingredients"] == ["西红柿"]
    assert out["added"] == 0
    assert out["recognized"] == ["西红柿"]
    assert out["sources"] == 1 and out["failed"] == 0

    box2 = PhotoInbox(tmp_path / "b")
    assert box2.receive(_png((6, 7, 8)), "b.png")["ok"] is True
    out2 = merge_uploads(
        box2, ["鸡蛋", "西红柿"],
        recognize=lambda *a, **kw: {"ingredients": ["番茄", "鸡蛋"], "sources": 1, "failed": 0})
    assert out2["ingredients"] == ["鸡蛋", "西红柿"]
    assert out2["added"] == 0


def test_fl4_merge_string_base_and_empty_inbox(tmp_path):
    box = PhotoInbox(tmp_path)
    assert box.receive(_png((11, 12, 13)), "c.png")["ok"] is True
    out = merge_uploads(
        box, "鸡蛋",
        recognize=lambda *a, **kw: {"ingredients": ["西红柿"], "sources": 1, "failed": 0})
    assert out["ingredients"] == ["鸡蛋", "西红柿"]
    assert out["added"] == 1

    empty = PhotoInbox(tmp_path / "empty")
    out_empty = merge_uploads(empty, "番茄")
    assert out_empty == {"ingredients": ["西红柿"], "added": 0,
                         "recognized": [], "sources": 0, "failed": 0}

    box2 = PhotoInbox(tmp_path / "badbase")
    assert box2.receive(_png((14, 15, 16)), "d.png")["ok"] is True
    out_bad = merge_uploads(
        box2, 5,
        recognize=lambda *a, **kw: {"ingredients": "西红柿", "sources": 1, "failed": 0})
    assert out_bad["ingredients"] == ["西红柿"] and out_bad["added"] == 1


# ---------------------------------------------------------------- FL5 空 ASR 不自动选菜
def test_fl5_choosing_empty_asr_does_not_autochoose():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"])
    assert flow.handle("今天吃什么")["phase"] == "choosing"
    first_name = flow.dishes[0]["name"]
    before_count = len(out["voice"])

    for empty in ("", "。。。", "，，", "   "):
        r = flow.handle(empty)
        assert r["intent"] == "empty", (empty, r)
        assert r["phase"] == "choosing"
        assert flow.cook is None
        assert "没听清做哪道" in r["voice"]
        assert first_name not in r["voice"]
    assert len(out["voice"]) == before_count + 4
    assert all("开始做" not in v for v in out["voice"][before_count:])

    # 空输入之后仍能正常选菜
    r = flow.handle("第一个", now=1000.0)
    assert r["intent"] == "choose" and r["phase"] == "cooking"
    assert r["dish"] == first_name


def test_fl5_empty_asr_in_idle_and_cooking_keeps_phase():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"])
    r = flow.handle("")
    assert r["intent"] == "empty" and r["phase"] == "idle"
    assert "今天吃什么" in r["voice"]

    flow.handle("今天吃什么")
    flow.handle("第一个", now=1000.0)
    cook = flow.cook
    r = flow.handle("。。。", now=1001.0)
    assert r["intent"] == "empty" and r["phase"] == "cooking"
    assert flow.cook is cook and flow.phase == "cooking"


def test_fl5_named_dish_and_change_still_work():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, available=["土豆"])
    flow.handle("今天吃什么")
    name = flow.dishes[0]["name"]
    r = flow.handle(f"就做{name}", now=1000.0)
    assert r["intent"] == "choose" and r["phase"] == "cooking" and r["dish"] == name

    out2, sinks2 = _sinks()
    flow2 = VoiceFlow(sinks=sinks2, available=["土豆", "西红柿", "鸡蛋"], top_k=3)
    flow2.handle("今天吃什么")
    r2 = flow2.handle("换一道")
    assert r2["phase"] == "choosing" and r2["intent"] == "choose"
    assert "看看" in r2["voice"] and flow2.cook is None


# ---------------------------------------------------------------- FL6 时钟穿透与脏输入
_TIMED_DISH = {
    "name": "计时菜",
    "steps": ["腌一下", "下锅"],
    "timers": [{"at": 1, "sec": 5}],
    "needs": ["土豆"],
}


def test_fl6_choose_passes_now_into_cook_session_and_timer_fires():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, recipes=[_TIMED_DISH], available=["土豆"])
    flow.handle("今天吃什么")
    r = flow.handle("第一个", now=1000.0)
    assert r["phase"] == "cooking"
    assert flow.cook._t0 == 1000.0
    assert flow.cook._t0_synthetic is True

    nxt = flow.handle("下一步", now=1001.0)
    assert nxt["timer"] == {"at": 1, "sec": 5}
    fired = flow.cook.tick(now=1006.5)
    assert len(fired) == 1 and "计时到了" in fired[0]["voice"]


def test_fl6_choose_by_dish_name_also_passes_now():
    out, sinks = _sinks()
    flow = VoiceFlow(sinks=sinks, recipes=[_TIMED_DISH], available=["土豆"])
    flow.handle("今天吃什么")
    r = flow.handle("就做计时菜", now=2000.0)
    assert r["phase"] == "cooking"
    assert flow.cook._t0 == 2000.0 and flow.cook._t0_synthetic is True
    flow.handle("下一步", now=2001.0)
    assert len(flow.cook.tick(now=2006.5)) == 1


def test_fl6_dirty_available_and_top_k_normalization():
    _, sinks = _sinks()
    assert VoiceFlow(sinks=sinks, available=5).available == []
    assert VoiceFlow(sinks=sinks, available="西红柿").available == ["西红柿"]
    assert VoiceFlow(sinks=sinks, available=[None, " 鸡蛋 ", "番茄", "", 5]).available == [
        "鸡蛋", "番茄"]

    assert VoiceFlow(sinks=sinks, top_k="abc").top_k == 2
    assert VoiceFlow(sinks=sinks, top_k=0).top_k == 1
    assert VoiceFlow(sinks=sinks, top_k=True).top_k == 2
    assert VoiceFlow(sinks=sinks, top_k=float("inf")).top_k == 2
    assert VoiceFlow(sinks=sinks, top_k="3").top_k == 3


def test_fl6_collect_dirty_inventory_shapes():
    _, sinks = _sinks()
    f = VoiceFlow(sinks=sinks, available=["土豆"], inventory_fn=lambda: {
        "ingredients": "西红柿", "sources": "x", "failed": None})
    got, meta = f._collect()
    assert got == ["西红柿"]
    assert meta == {"live": True, "sources": 0, "failed": 0}

    f2 = VoiceFlow(sinks=sinks, available=["土豆"], inventory_fn=lambda: {
        "ingredients": [None, "鸡蛋", 3, "", "鸡蛋"], "sources": "-2", "failed": "bad"})
    got2, meta2 = f2._collect()
    assert got2 == ["鸡蛋"]
    assert meta2 == {"live": True, "sources": 0, "failed": 0}

    f3 = VoiceFlow(sinks=sinks, available=["土豆"], inventory_fn=lambda: "西红柿")
    got3, meta3 = f3._collect()
    assert got3 == ["西红柿"]
    assert meta3 == {"live": True, "sources": 0, "failed": 0}

    # 现场盘点返回不可解析标量：回退静态食材但如实标注 empty_fallback
    f4 = VoiceFlow(sinks=sinks, available=["土豆"], inventory_fn=lambda: 5)
    r = f4.handle("今天吃什么")
    assert r["phase"] == "choosing"
    assert r["inventory"]["live"] is True
    assert r["inventory"]["empty_fallback"] is True
    assert "现有食材" in r["voice"] and "刚拍的台面" not in r["voice"]