#!/usr/bin/env python3
"""P1-A/B 语音路由 + 板端 UI 集成（dev mode，确定性 fake maix）。"""
from __future__ import annotations

import json
import queue
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from test_board_ui import _make_ui  # noqa: E402

from kitchen import audit_log, board_ui, cooking, voice_flow  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402

SIMILAR_REPLY = "换一道类似的"


def _sinks():
    out = {"voice": [], "screen": []}
    return out, {"voice": out["voice"].append, "screen": out["screen"].append}


def _events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _run_voices(tmp_path, ui, texts):
    q = queue.Queue()
    for text in texts:
        q.put(text)
    spoken = []
    need = len(texts)
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q,
        need_exit=lambda: q.empty() and len(spoken) >= need,
    )
    return spoken


def _recipe_ui(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    live = tmp_path / "live.jpg"
    live.write_bytes(b"jpeg")
    dish1 = {
        "name": "西红柿炒鸡蛋", "mins": 10, "needs": ["西红柿", "鸡蛋"],
        "tags": ["家常", "快"], "missing": [], "used": ["西红柿", "鸡蛋"],
        "steps": ["西红柿切块", "炒鸡蛋", "合炒调味"], "timers": [],
    }
    dish2 = {
        "name": "酸辣土豆丝", "mins": 10, "needs": ["土豆"],
        "tags": ["家常", "素", "辣"], "missing": ["土豆"], "used": [],
        "steps": ["土豆切丝", "下锅翻炒"], "timers": [],
    }
    ui.set_recipe(["西红柿", "鸡蛋"], [dict(dish1), dict(dish2)], frame=str(live))
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    return ui


def test_voice_routes_similar_substitute_without_breaking_legacy():
    for text in ("换一道类似的", "换个差不多的", "换一道相似菜",
                 "还有类似的吗", "有没有类似的"):
        assert voice_flow.is_similar_dish_command(text) is True, text
        assert voice_flow.is_change_dish_command(text) is False, text
        assert voice_flow.classify_recipe_choice(
            text, ["西红柿炒鸡蛋", "酸辣土豆丝"]) == ("similar", None)
        assert voice_flow.classify_intent(text) == "choose"
    # 旧换菜口语与步骤切步完全不变
    for text in ("换一道", "下一道", "换一道菜"):
        assert voice_flow.is_similar_dish_command(text) is False, text
        assert voice_flow.is_change_dish_command(text) is True, text
        assert voice_flow.classify_recipe_choice(
            text, ["西红柿炒鸡蛋", "酸辣土豆丝"]) == ("change", None)
        assert voice_flow.classify_intent(text) == "choose"
    assert voice_flow.is_change_dish_command("换第 3 步") is False
    assert voice_flow.is_similar_dish_command("换第 3 步") is False
    assert voice_flow.classify_intent("换第 3 步") == "cook_cmd"
    # 替代口令与显式改池指令区分
    assert voice_flow.parse_substitute_request("没有西红柿怎么办") == "西红柿"
    assert voice_flow.parse_substitute_request("西红柿可以用什么代替") == "西红柿"
    assert voice_flow.parse_substitute_request("没木耳换什么") == "木耳"
    assert voice_flow.parse_substitute_request("没有番茄了怎么办") == "西红柿"
    assert voice_flow.parse_substitute_request("把西红柿换成青椒") is None
    assert voice_flow.parse_substitute_request("西红柿怎么办") is None


def test_voice_flow_similar_rotation_cooking_guard_and_substitute_hint():
    out, sinks = _sinks()
    flow = voice_flow.VoiceFlow(sinks=sinks, available=["西红柿", "鸡蛋"],
                                recipes=cooking.load_recipes(), top_k=2)
    flow.handle("今天吃什么")
    assert flow.phase == "choosing" and flow.dishes
    anchor = cooking.dish_name(flow.dishes[0])
    seen_dishes = {cooking.dish_name(d) for d in flow.dishes}
    r = flow.handle("换一道类似的")
    assert r["intent"] == "similar" and r["phase"] == "choosing", r
    assert r["dish"] != anchor and r["shared"], r
    assert cooking.dish_name(flow.dishes[0]) == r["dish"]
    assert cooking.dish_name(flow.dishes[0]) not in seen_dishes
    assert flow.cook is None
    assert "共有" in r["voice"] and "现有食材" in r["voice"]
    assert any(s in out["voice"] for s in [r["voice"]])
    # 连续轮换最多 5 次，之后诚实说没有更多
    history = [anchor, r["dish"]]
    for _ in range(4):
        nxt = flow.handle("换一道类似的")
        if nxt.get("exhausted"):
            break
        assert nxt["intent"] == "similar" and nxt["dish"] not in history, nxt
        history.append(nxt["dish"])
    assert flow._similar_steps <= 5
    last = flow.handle("换一道类似的")
    assert last["intent"] == "similar" and last.get("exhausted") is True
    assert "没有更多类似" in last["voice"]

    # 替代提示：只给建议，不改菜、不改阶段
    before = [cooking.dish_name(d) for d in flow.dishes]
    sub = flow.handle("没有西红柿怎么办")
    assert sub["intent"] == "substitute_hint" and sub["phase"] == "choosing"
    assert [cooking.dish_name(d) for d in flow.dishes] == before
    assert sub["candidates"] and sub["candidates"][0]["group"] == "veg"
    assert "不是营养等价" in sub["voice"]
    none = flow.handle("没有土豆怎么办")
    assert none["intent"] == "substitute_hint" and none["candidates"] == []
    assert "找不到合适的替代，建议换一道菜" in none["voice"]

    # 做菜中：不静默换菜；替代提示仍可回答但不打断
    flow.handle("第一个")
    assert flow.phase == "cooking"
    dish_before = cooking.dish_name(flow.cook.dish)
    r = flow.handle("换一道类似的")
    assert r["intent"] == "similar" and r.get("handled") is False
    assert r.get("reason") == "cooking" and "正在做菜" in r["voice"]
    assert flow.phase == "cooking" and cooking.dish_name(flow.cook.dish) == dish_before


def test_board_ui_similar_voice_replaces_slot_and_writes_audit(tmp_path):
    ui = _recipe_ui(tmp_path)
    buttons_before = ui.button_rects()
    assert "recipe_next_dish" in buttons_before
    spoken = _run_voices(tmp_path, ui, [SIMILAR_REPLY])
    assert spoken and "换成" in spoken[-1] and "共有" in spoken[-1], spoken
    assert ui.dishes[0]["name"] != "西红柿炒鸡蛋"
    assert ui.dishes[0]["name"] in {"西红柿鸡蛋汤", "西红柿鸡蛋面", "葱花摊鸡蛋"}
    assert ui.dishes[0]["similar_to"] == "西红柿炒鸡蛋"
    assert ui.dishes[0]["similar_score"] > 0
    assert ui.dish_idx == 0 and ui.cook is None
    assert "共有" in ui.recipe_status
    # 不新增按钮 / 不改变布局：只允许 run_ui_loop 绑定审计后出现既有 tab_audit
    after_buttons = ui.button_rects()
    assert set(after_buttons) - set(buttons_before) <= {"tab_audit"}
    for key in ("recipe_step", "recipe_next_dish", "recipe_edit_pool"):
        assert after_buttons[key] == buttons_before[key], key
    ev = _events(tmp_path)
    assert any(e["event"] == "recipe_similar_dish" and e.get("ok") is True
               and e.get("anchor") == "西红柿炒鸡蛋"
               and e.get("source") == "ambient" for e in ev), ev
    a = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert any(e["kind"] == "select" and e["action"] == "similar_dish"
               and e["meta"]["anchor"] == "西红柿炒鸡蛋" for e in a), a
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


def test_board_ui_similar_rotation_exhausts_and_keeps_legacy_change(tmp_path):
    ui = _recipe_ui(tmp_path)
    # 普通「换一道」仍是原 next_dish/audit，不走相似索引
    spoken = _run_voices(tmp_path, ui, ["换一道"])
    assert spoken and "换到酸辣土豆丝" in spoken[-1], spoken
    assert ui.dish_idx == 1
    ev = _events(tmp_path)
    assert any(e["event"] == "recipe_switch_dish" for e in ev)
    assert not any(e["event"] == "recipe_similar_dish" for e in ev)
    # 回到第一道，连续相似轮换最多 5 次，第 6 次诚实提示
    ui.dish_idx = 0
    ui.next_dish()          # 重置到索引 0 的另一处？直接显式设置并清状态
    ui.dish_idx = 0
    ui.similar_seen.clear()
    ui.similar_steps = 0
    spoken2 = _run_voices(tmp_path, ui, [SIMILAR_REPLY] * 6)
    assert ui.similar_steps == 5, ui.similar_steps
    assert "没有更多类似" in spoken2[-1], spoken2
    ev2 = _events(tmp_path)
    sim_ev = [e for e in ev2 if e["event"] == "recipe_similar_dish"]
    assert sum(1 for e in sim_ev if e.get("ok")) == 5, sim_ev
    assert any(e.get("reason") == "exhausted" for e in sim_ev), sim_ev
    a = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert sum(1 for e in a if e["kind"] == "select"
               and e["action"] == "similar_dish") == 5
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


def test_board_ui_similar_blocked_while_cooking(tmp_path):
    ui = _recipe_ui(tmp_path)
    ui.cook_next()
    assert ui.cook is not None and ui.cook_step
    dish_before = ui.dishes[0]["name"]
    idx_before = ui.cook.idx
    spoken = _run_voices(tmp_path, ui, [SIMILAR_REPLY])
    assert spoken and "正在做菜" in spoken[-1], spoken
    assert ui.dishes[0]["name"] == dish_before
    assert ui.cook is not None and ui.cook.idx == idx_before
    ev = _events(tmp_path)
    assert any(e["event"] == "recipe_similar_dish"
               and e.get("reason") == "cooking" and e.get("ok") is False
               for e in ev), ev
    a = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert not any(e["kind"] == "select" and e["action"] == "similar_dish"
                   for e in a)


def test_board_ui_substitute_hint_voice_screen_audit_no_mutation(tmp_path):
    ui = _recipe_ui(tmp_path)
    dishes_before = json.dumps(ui.dishes, ensure_ascii=False, sort_keys=True)
    pool_before = ui.pool.snapshot()
    spoken = _run_voices(tmp_path, ui, ["没有西红柿怎么办"])
    assert spoken and "可以试试" in spoken[-1], spoken
    assert "不是营养等价" in spoken[-1]
    assert "不是营养等价" in ui.recipe_status
    assert json.dumps(ui.dishes, ensure_ascii=False, sort_keys=True) == dishes_before
    assert ui.pool.snapshot() == pool_before
    ev = _events(tmp_path)
    hint = [e for e in ev if e["event"] == "recipe_substitute_hint"]
    assert hint and hint[0]["target"] == "西红柿" and hint[0]["found"] is True
    assert hint[0]["group"] == "veg" and hint[0]["candidates"], hint
    a = audit_log.read_audit(tmp_path / "audit.jsonl")
    sub = [e for e in a if e["kind"] == "select" and e["action"] == "substitute"]
    assert sub and sub[0]["meta"]["target"] == "西红柿"
    assert sub[0]["meta"]["found"] is True
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True

    # 无可靠候选：诚实说找不到，不硬编替代
    tmp_path.joinpath("none").mkdir()
    ui2 = _recipe_ui(tmp_path / "none")
    spoken2 = _run_voices(tmp_path / "none", ui2, ["没有土豆怎么办"])
    assert spoken2 and "找不到合适的替代，建议换一道菜" in spoken2[-1], spoken2
    ev2 = _events(tmp_path / "none")
    hint2 = [e for e in ev2 if e["event"] == "recipe_substitute_hint"]
    assert hint2 and hint2[0]["found"] is False and hint2[0]["candidates"] == []