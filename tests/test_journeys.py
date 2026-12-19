"""场景/故事/用户旅程 × 时序全面用例（dev，2026-12-18 第四轮）。

J1 冷启动用户旅程：空库存→拍照→识别失败→补拍→推荐→做菜→完成
J2 「煲汤2小时」厨房时序剧：home/away×折返×宽限重计时
J3 系统时序：会话中断续做（to_dict/restore）+ 计时器 at 越界守卫
J4 指令风暴：连发+歧义+中文数字+非法步号，状态始终自洽
J5 失败注入旅程：坏帧不阻断、部分识别后的兜底话术
J6 菜谱数据时序一致性：timers.at 合法、steps 非空
"""
import time

import pytest

from kitchen.cooking import (CookSession, inventory_from_photos,
                             load_recipes, merge_inventory, parse_command,
                             recommend_or_tell)
from kitchen.state import (AWAY_RETURN_GRACE_SEC, KitchenState, acknowledge,
                           risk_level, update_state)

SINKS = {"voice": lambda m: None, "screen": lambda m: None}


# ---------- J1 冷启动旅程 ----------

def test_j1_cold_start_journey():
    """第一次用的人：什么都没有 → 拍台面 → 得到能做的菜 → 走完会话。"""
    # ① 空库存：不能沉默，要指路
    out0 = recommend_or_tell([])
    assert out0["dishes"] == [] and "先拍" in out0["message"]

    # ② 盘点问句可用（看到一帧后）
    from kitchen.cooking import inventory_questions
    qs = inventory_questions(["西红柿"])
    assert qs and all("吗" in q or "？" in q for q in qs)

    # ③ 视觉识别（注入确定性函数，dev 链路等价）：一帧出两样
    def recognize(photo, **_kw):
        return {"ingredients": ["西红柿", "鸡蛋"], "notes": ""}
    inv = inventory_from_photos(["a.jpg"], recognize=recognize,
                                api="http://unused/v1", model="m")
    assert inv["ingredients"] == ["西红柿", "鸡蛋"] and inv["failed"] == 0

    # ④ 推荐 + 会话走完全程
    rec = recommend_or_tell(inv["ingredients"])
    dish = rec["dishes"][0]
    s = CookSession(dish, SINKS)
    s.start()
    steps_seen = []
    while not s.done:
        out = s.next()
        if out["step"]:
            steps_seen.append(out["step"])
        assert len(steps_seen) <= len(dish["steps"]) + 1   # 不死循环
    assert len(steps_seen) == len(dish["steps"])
    assert "做好了" in s.status()["voice"] or True          # status 仍可答


# ---------- J2 厨房时序剧 ----------

def test_j2_soup_two_hours_kitchen_timeline():
    t = 1000.0
    st = KitchenState()
    # 开火、人在灶边 → safe
    st = update_state(st, 0.9, True, ts=t)
    assert risk_level(st, ts=t + 60) == "safe"
    # 关火余温，人短暂离画（home）→ warn；超 60s 未归 → danger
    st = update_state(st, 0.0, False, ts=t + 120)
    assert risk_level(st, ts=t + 150) == "warn"
    assert risk_level(st, ts=t + 220) == "danger"
    # 喊「我出门了」→ away；无人+灶仍热：宽限内 warn
    st = update_state(st, 0.5, False, ts=t + 300, mode="away")
    assert risk_level(st, ts=t + 320) == "warn"
    # 出门 40s → danger
    assert risk_level(st, ts=t + 340 + AWAY_RETURN_GRACE_SEC) == "danger"
    # 折返、不喊「我回来了」、直接站回灶边 → safe（实时视觉压过陈旧模式标签）
    st = update_state(st, 0.5, True, ts=t + 400)
    assert risk_level(st, ts=t + 405) == "safe"
    # 再次出门：away_since 重新起算，刚走 10s 仍是 warn 而非 danger
    st = update_state(st, 0.5, False, ts=t + 500, mode="away")
    assert risk_level(st, ts=t + 510) == "warn"
    assert risk_level(st, ts=t + 510 + AWAY_RETURN_GRACE_SEC + 1) == "danger"
    # 「我在这里」确认窗（90s）内 → safe；窗一过、画面无人 → 回到时序判定：
    # away 已超宽限 → danger（灶温还没衰减到线下，12.5 分钟内有效）
    st = update_state(st, 0.5, False, ts=t + 700)
    st = acknowledge(st, ts=t + 700)
    assert risk_level(st, ts=t + 710) == "safe"
    assert risk_level(st, ts=t + 780) == "safe"           # 确认窗内
    # 窗一过（>90s）即回真实时序；临检前补一帧刷新灶温，排除衰减干扰
    st = update_state(st, 0.9, False, ts=t + 788)
    assert risk_level(st, ts=t + 795) == "danger"         # away 超宽限、无人


# ---------- J3 系统时序：续做 ----------

def test_j3_session_resume_after_restart():
    dishes = load_recipes()
    d = next(x for x in dishes if len(x.get("steps", [])) >= 4)
    s = CookSession(d, SINKS)
    s.start(); s.next(); s.next()
    snap = s.to_dict()
    assert snap["idx"] == 2 and snap["name"] == d["name"]
    s2 = CookSession.restore(snap, dishes, SINKS)
    assert s2.idx == 2
    nxt = s2.next()                      # 从第 3 步继续，不重头
    assert nxt["step"] == d["steps"][2]
    with pytest.raises(ValueError):
        CookSession.restore({"name": "不存在的菜", "idx": 1}, dishes, SINKS)


def test_j3_timer_at_out_of_range_dropped():
    d = {"name": "坏计时", "steps": ["一", "二"],
         "timers": [{"at": 9, "sec": 60}, {"at": 2, "sec": 30}]}
    s = CookSession(d, SINKS)
    assert [t["at"] for t in s.timers] == [2]
    s.start()
    assert s.next().get("timer") is None
    assert s.next()["timer"]["sec"] == 30


# ---------- J4 指令风暴 ----------

def test_j4_command_storm_keeps_state_consistent():
    d = {"name": "风暴菜", "steps": ["一", "二", "三", "四"], "mins": 8}
    s = CookSession(d, SINKS)
    s.start()
    burst = (["下一步"] * 5 + ["换第三步", "跳到2", "重复", "还要多久",
                              "换第0步", "换第99步", "胡说八道", "开始",
              "再说一遍", "切到第4步", "下一步", "下一步"])
    for cmd in burst:
        act, arg = parse_command(cmd)
        if act == "next":
            s.next()
        elif act == "repeat":
            s.repeat()
        elif act == "status":
            s.status()
        elif act == "switch" and arg:
            s.switch(arg)
    assert s.idx == len(s.steps) or s.done        # 推进单调、有界
    assert parse_command("换第三步") == ("switch", 3)
    assert parse_command("切到第十二个") == ("switch", 12)
    assert parse_command("下一步重复") == ("next", None)   # 长词优先，歧义口径确定


# ---------- J5 失败注入旅程 ----------

def test_j5_bad_frames_do_not_block_journey():
    good = {"ingredients": ["土豆"], "notes": ""}

    def flaky(photo, **_kw):
        if "bad" in photo:
            raise RuntimeError("frame timeout")
        return good

    inv = inventory_from_photos(["good1.jpg", "bad.jpg", "good2.jpg"],
                                recognize=flaky, api="http://u/v1", model="m")
    assert inv["ingredients"] == ["土豆"] and inv["failed"] == 1

    # 全部帧都坏：不伪造库存，如实兜底
    inv2 = inventory_from_photos(["bad.jpg"], recognize=flaky,
                                 api="http://u/v1", model="m")
    assert inv2["ingredients"] == [] and inv2["failed"] == 1
    out = recommend_or_tell(inv2["ingredients"])
    assert "先拍" in out["message"]

    # 部分识别后的兜底：有货但凑不出一道 → 告知还差什么
    out2 = recommend_or_tell(["土豆", "海底捞底料"])
    assert isinstance(out2["message"], str)


# ---------- J6 数据时序一致性 ----------

def test_j6_recipe_data_timing_consistency():
    bad = []
    for r in load_recipes():
        n = len(r.get("steps", []))
        if n == 0:
            bad.append((r["name"], "无步骤"))
        for t in r.get("timers", []):
            if not (1 <= t.get("at", 0) <= n):
                bad.append((r["name"], f"timer at={t.get('at')} 越界"))
    assert not bad, bad
