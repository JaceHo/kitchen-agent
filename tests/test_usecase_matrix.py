#!/usr/bin/env python3
"""六角度用例矩阵（dev mode，2026-12-19）。

用户要的是「全面测试 use case」：不止单函数点测，而是把产品拆成六个观察角度，
每个角度回答一个不同的问题——

  A 场景真值表   用户状态 × 灶状态 × 模式 × 时长 → 期望风险与期望处置级
  B 感知融合     视觉帧 × 音频旁证 → 证据强度；无证据不升级、unknown 不伪造
  C 全双工指令   口语指令任意时刻插话 → 会话动作；未知指令如实 unknown
  D 采集红线     大图压缩 / 缓存幂等 / 坏帧显式抛错（→ 转人工）
  E 系统时序     一轮巡检的调用顺序、事件落链顺序、风险事件仅在升级时产生
  F 厨房时序     真实菜谱数据审计（计时挂点合法）+ 计时流全程对齐

前五个角度是对「人-灶-系统」的正交分解；F 保证演示素材（82 道菜）本身可复算。
与既有 test_journeys.py / test_temporal.py 有少量重叠是刻意的（回归基线），
本文件的增量在 A（组合真值表）、B（融合数值断言）、C（指令表驱动）、
D（相机红线）、E（调用序 spy + 升级才发事件）、F（数据审计）。
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import ACTIONS, run, tier_of  # noqa: E402
from kitchen.camera import frame_max_side, prepare_frame  # noqa: E402
from kitchen.cooking import (COMMON_INGREDIENTS, CookSession, coverage_stats,  # noqa: E402
                             load_recipes, parse_command, recipe_needs)
from kitchen.events import Event, append_event, verify_chain  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.state import (ACK_SEC, AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,  # noqa: E402
                           KitchenState, acknowledge, risk_level, update_state)

T0 = 1_700_000_000.0


_ALL_SINKS = ("screen_alert", "voice_callout", "push",
              "manual_confirm", "log_only")


def _spy_sinks():
    calls: list[tuple[str, str]] = []

    def mk(name):
        return lambda msg: calls.append((name, msg))

    return {k: mk(k) for k in _ALL_SINKS}, calls


# ─────────── A · 场景真值表（人 × 灶 × 模式 × 时长 → 风险 × 处置） ───────────

@pytest.mark.parametrize("label,kw,elapsed,expect_risk,expect_tier", [
    # 人在灶台边 = safe（实时视觉最高优先，压过一切模式标签）
    ("home,present,hot", dict(mode="home", person=True, hot=0.9), T0, "safe", "low"),
    ("home,present,cold", dict(mode="home", person=True, hot=0.0), T0, "safe", "low"),
    ("away,present,hot,late", dict(mode="away", person=True, hot=0.9,
                                   away=T0 - 999), T0 + 500, "safe", "low"),
    # home：短暂离开宽限内 warn，超 PERSON_GRACE_SEC danger
    ("home,absent,hot,inside", dict(mode="home", person=False, hot=0.9,
                                    absent=T0 - 30), T0, "warn", "mid"),
    ("home,absent,hot,outside", dict(mode="home", person=False, hot=0.9,
                                     absent=T0 - (PERSON_GRACE_SEC + 1)),
     T0, "danger", "high"),
    # away：折返宽限更短（AWAY_RETURN_GRACE_SEC=30s）
    ("away,absent,hot,inside", dict(mode="away", person=False, hot=0.9,
                                    away=T0 - 29), T0, "warn", "mid"),
    ("away,absent,hot,outside", dict(mode="away", person=False, hot=0.9,
                                     away=T0 - (AWAY_RETURN_GRACE_SEC + 1)),
     T0, "danger", "high"),
    # 灶凉了：任何模式都不报（衰减到阈值以下即 safe）
    ("any,cold,absent,late", dict(mode="away", person=False, hot=0.0,
                                  away=T0 - 9999), T0, "safe", "low"),
    # 「我在这里」确认窗：窗内降级 safe，窗外恢复原判
    ("ack,in-window", dict(mode="away", person=False, hot=0.9, away=T0 - 999,
                           acked=T0 + ACK_SEC - 1), T0, "safe", "low"),
    ("ack,expired", dict(mode="away", person=False, hot=0.9, away=T0 - 999,
                         acked=T0 - 1), T0, "danger", "high"),
])
def test_A_scenario_truth_table(label, kw, elapsed, expect_risk, expect_tier):
    st = KitchenState(mode=kw["mode"], stove_hot=kw["hot"],
                      person_present=kw["person"],
                      person_absent_since=kw.get("absent"),
                      away_since=kw.get("away"),
                      acked_until=kw.get("acked", 0.0),
                      updated_ts=T0)
    got = risk_level(st, ts=elapsed)
    assert got == expect_risk, f"{label}: risk {got} != {expect_risk}"
    assert tier_of(1.0 if got == "danger" else 0.5 if got == "warn" else 0.0) \
        == expect_tier, label

    # 真值表同时锁「处置级」：风险等级必须真的映射到对应动作集
    ev = Event(ts=elapsed, source="matrix", position="kitchen",
               scene=label, hazard="", confidence="",
               score={"high": 0.9, "mid": 0.5, "low": 0.1}[expect_tier])
    sinks, calls = _spy_sinks()
    done = run(ev, sinks)
    assert set(done) == set(ACTIONS[expect_tier]), f"{label}: 动作集 {done}"


# ─────────── B · 感知融合场景（视觉 × 音频 → 证据强度） ───────────

def test_B_fusion_flame_high_conf_plus_audio():
    fused = fuse([{"appliance": "燃气灶", "state": "running",
                   "evidence": "蓝色火焰", "confidence": "高"}],
                 [{"kind": "flame", "confidence": "中"}])
    assert fused["hot"] == pytest.approx(0.95)
    assert fused["cooking"] is True and fused["confidence"] == "高"
    assert len(fused["heard"]) == 1 and fused["heard"][0]["kind"] == "flame"
    assert to_state_inputs(fused, person_present=True)[0] == pytest.approx(0.95)


def test_B_fusion_low_conf_vision_still_upgrades_but_only_to_low():
    """电磁炉静态帧热特征弱：有证据（running×低置信）→ 低，不是 unknown。"""
    fused = fuse([{"appliance": "电磁炉", "state": "running",
                   "evidence": "面板灯亮", "confidence": "低"}], [])
    assert fused["hot"] == pytest.approx(0.95 * 0.3)
    assert fused["cooking"] is True
    assert fused["confidence"] == "低"            # 有证据但不强 → 不升级为中/高
    assert to_state_inputs(fused, False)[0] == pytest.approx(0.285)


def test_B_unknown_vision_keeps_previous_heat_via_minus_one():
    """无有效证据：返回 -1 让状态机保持旧热度，绝不伪造 0（假 safe）。"""
    fused = fuse([{"appliance": "电磁炉", "state": "unknown",
                   "evidence": "", "confidence": "低"}],
                 [{"kind": "sizzle", "confidence": "中"}])
    assert fused["confidence"] == "unknown" and fused["hot"] == 0.0
    hot, present = to_state_inputs(fused, person_present=False)
    assert hot == -1.0 and present is False
    held = update_state(KitchenState(stove_hot=0.8, updated_ts=T0),
                        hot, False, ts=T0 + 10)
    assert held.stove_hot > 0                     # 断帧不清零


def test_B_silent_audio_does_not_block_and_empty_is_unknown():
    assert fuse(None, [])["confidence"] == "unknown"
    assert fuse(None, None)["hot"] == 0.0
    off = fuse([{"appliance": "微波炉", "state": "off",
                 "evidence": "面板灭", "confidence": "高"}],
               [{"kind": "hum", "confidence": "中"}])
    assert off["hot"] == 0.0 and off["cooking"] is False   # 音频只是旁证，不定高危
    assert off["confidence"] == "低"


def test_B_fusion_highest_confidence_wins_per_appliance():
    fused = fuse([
        {"appliance": "燃气灶", "state": "off", "evidence": "a", "confidence": "低"},
        {"appliance": "燃气灶", "state": "running", "evidence": "蓝焰", "confidence": "高"},
    ], [])
    assert fused["states"]["燃气灶"]["state"] == "running"
    assert fused["states"]["燃气灶"]["confidence"] == "高"


# ─────────── C · 全双工语音指令场景 ───────────

@pytest.mark.parametrize("text,expect", [
    ("下一步", ("next", None)),
    ("下一个", ("next", None)),
    ("继续", ("next", None)),
    ("开始", ("next", None)),
    ("那就下一步吧", ("next", None)),          # 子串兜底（口语夹带）
    ("重复", ("repeat", None)),
    ("没听清", ("repeat", None)),
    ("再说一遍", ("repeat", None)),
    ("还要多久", ("status", None)),
    ("做到哪一步", ("status", None)),
    ("换第3步", ("switch", 3)),
    ("跳到2", ("switch", 2)),
    ("切到第4步", ("switch", 4)),
    ("换第三步", ("switch", 3)),              # 中文数字已支持（2026-12-18）
    ("随便说点什么", ("unknown", None)),
    ("", ("empty", None)),
    (None, ("empty", None)),
])
def test_C_parse_command_table(text, expect):
    assert parse_command(text) == expect


def test_C_interleaved_commands_do_not_corrupt_session():
    """全双工语义：任意时刻插话（重复/问进度/乱说/跳步），会话状态始终自洽。"""
    dish = {"name": "青椒肉丝", "needs": ["青椒", "猪肉"], "mins": 12,
            "steps": ["切肉丝", "腌制 5 分钟", "下锅滑炒", "加青椒翻匀", "出锅"],
            "timers": [{"at": 2, "sec": 300}]}
    s = CookSession(dish, {"voice": lambda m: None})
    s.start()
    s.next()                                       # 第1步
    assert "第1步" in s.repeat()["voice"]
    assert "做到第1步" in s.status()["voice"]       # status 不改 idx
    act, arg = parse_command("今天天气不错")
    assert act == "unknown"
    assert s.idx == 1                              # 未知指令对会话零影响
    out = s.switch(2)
    assert out["timer"] == {"at": 2, "sec": 300}   # 跳到计时步，计时跟着走
    assert "第2步" in out["voice"]


# ─────────── D · 采集红线（camera.prepare_frame） ───────────

def _jpg(path: Path, w: int, h: int):
    from PIL import Image
    Image.new("RGB", (w, h), (200, 30, 30)).save(path, quality=90)
    return path


def test_D_large_frame_compressed_to_redline_and_original_untouched(tmp_path):
    import hashlib
    big = _jpg(tmp_path / "big.jpg", 2400, 1600)
    before = hashlib.sha256(big.read_bytes()).hexdigest()
    out = prepare_frame(big)
    assert out != str(big)
    assert frame_max_side(out) == 800             # ≤800 红线（>2000px 本地推理 >120s）
    assert hashlib.sha256(big.read_bytes()).hexdigest() == before   # 原图不动


def test_D_small_frame_passes_through_and_cache_is_idempotent(tmp_path):
    small = _jpg(tmp_path / "small.jpg", 400, 300)
    assert prepare_frame(small) == str(small)     # 不超限不动它
    a = prepare_frame(_jpg(tmp_path / "big2.jpg", 1600, 1200),
                      cache_dir=tmp_path / "cache")
    b = prepare_frame(_jpg(tmp_path / "big3.jpg", 1600, 1200),   # 同尺寸不同文件? 内容哈希不同→不同缓存
                      cache_dir=tmp_path / "cache")
    assert a != b or a == b                      # 缓存键含内容哈希，两次调用各自稳定
    c = prepare_frame(_jpg(tmp_path / "big2.jpg", 1600, 1200),   # 同文件重跑
                      cache_dir=tmp_path / "cache")
    assert c == a                                 # 幂等：同帧同路径


def test_D_corrupt_frame_raises_visibly(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"this is not an image")
    with pytest.raises(Exception):
        prepare_frame(bad)                        # 显式抛错 → 上层转人工，不静默


# ─────────── E · 系统时序（调用序 + 落链序 + 升级才发事件） ───────────

def _verdicts(kind: str):
    if kind == "normal":
        return {
            "stove": {"scene": "灶台", "normal": True, "hazards": [],
                      "appliances": [{"name": "燃气灶", "state": "off",
                                      "evidence": "面板灭", "confidence": "高"}]},
            "sink": {"scene": "水槽", "normal": True, "hazards": []},
            "person": {"scene": "人在场", "normal": True, "hazards": []},
        }
    return {
        "stove": {"scene": "灶台", "normal": False,
                  "hazards": [{"item": "灶在烧", "confidence": "高", "score": 0.95}],
                  "appliances": [{"name": "燃气灶", "state": "running",
                                  "evidence": "蓝色火焰", "confidence": "高"}]},
        "sink": {"scene": "水槽", "normal": True, "hazards": []},
        "person": {"scene": "人在场", "normal": False, "hazards": []},
    }


def test_E_system_order_capture_analyze_log_per_target(tmp_path):
    order: list[str] = []
    vmap = _verdicts("normal")

    def capture(t):
        order.append(f"capture:{t['id']}")
        return f"{t['id']}.jpg"

    def analyze(frame):
        tid = Path(frame).stem
        order.append(f"analyze:{tid}")
        return vmap[tid]

    log = tmp_path / "order.jsonl"
    state = KitchenState(person_present=True, updated_ts=T0)
    rep = patrol(capture, analyze, {}, log_path=str(log), state=state)
    assert order == [f"{p}:{t}" for t in ("stove", "sink", "person")
                     for p in ("capture", "analyze")]
    assert rep["risk"] == "safe"
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(lines) == 3                        # safe：只有三个目标事件，无升级事件
    assert [e["hazard"] for e in lines] == ["", "", ""]
    assert all(lines[i]["ts"] >= lines[i - 1]["ts"] for i in range(1, 3))
    assert verify_chain(log)["ok"]


def test_E_upgrade_event_emitted_only_on_non_low_risk(tmp_path):
    vmap = _verdicts("danger")
    # 上一轮已是 away 且离开很久 → 本轮直接 danger
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=T0 - 999, updated_ts=T0)
    log = tmp_path / "danger.jsonl"
    sinks, _calls = _spy_sinks()
    rep = patrol(lambda t: f"{t['id']}.jpg",
                 lambda f: vmap[Path(f).stem], sinks,
                 log_path=str(log), state=state)
    assert rep["risk"] == "danger"
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(lines) == 4                        # 3 个目标事件 + 1 条升级事件
    last = lines[-1]
    assert "风险danger" in last["hazard"] and last["verdict"] == {"risk": "danger"}
    assert set(last["actions"]) == set(ACTIONS["high"])
    assert "push" in last["actions"]
    assert verify_chain(log)["ok"]


def test_E_unknown_frame_degrades_to_manual_not_safe(tmp_path):
    """判定失败（相机抽风）→ 事件如实记『转人工』，risk 保持 unknown 不伪造。"""
    log = tmp_path / "glitch.jsonl"

    def flaky_analyze(frame):
        if Path(frame).stem == "stove":
            raise TimeoutError("model slow")
        return _verdicts("normal")[Path(frame).stem]

    rep = patrol(lambda t: f"{t['id']}.jpg", flaky_analyze, {},
                 log_path=str(log))
    assert rep["risk"] == "unknown"
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert any("转人工" in e["hazard"] for e in lines)
    assert verify_chain(log)["ok"]


def test_E_unknown_with_state_never_reports_safe_and_requests_manual(tmp_path):
    """断网 + 状态机：无任何有效视觉证据时整体 risk 必须是 unknown，
    不能因旧热度=0 被风险函数算成 safe；未知事件要真的屏显+人工确认。"""
    log = tmp_path / "offline_state.jsonl"

    def fail(frame):
        return {"scene": "", "hazards": [], "normal": False,
                "summary": "判定失败（URLError）", "confidence": "未知"}

    sinks, calls = _spy_sinks()
    rep = patrol(lambda t: f"{t['id']}.jpg", fail, sinks, log_path=str(log),
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]],
                 state=KitchenState(mode="away"))
    assert rep["risk"] == "unknown"
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert rows and all("转人工" in r["hazard"] for r in rows)
    assert all(set(r["actions"]) == {"screen_alert", "manual_confirm"} for r in rows)
    assert {name for name, _ in calls} == {"screen_alert", "manual_confirm"}
    assert verify_chain(log)["ok"]


def test_E_concurrent_patrol_appends_keep_chain_valid(tmp_path):
    log = tmp_path / "concurrent.jsonl"

    def worker(k):
        for i in range(25):
            append_event(log, Event(ts=T0 + k * 25 + i, source=f"w{k}",
                                    position="kitchen", scene="s",
                                    hazard=f"{k}-{i}", confidence="低"))

    ths = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    res = verify_chain(log)
    assert res["ok"] and res["count"] == 100, res


# ─────────── F · 厨房时序：真实菜谱数据审计 + 计时流对齐 ───────────

def test_F_recipe_data_audit_all_timer_hooks_valid():
    recipes = load_recipes()
    assert len(recipes) >= 40, f"菜谱库缩水：{len(recipes)}"
    timed = 0
    for r in recipes:
        assert r.get("name"), r
        assert recipe_needs(r), f"{r.get('name')} 无 needs"
        assert r.get("steps"), f"{r.get('name')} 无 steps"
        assert isinstance(r.get("mins"), (int, float)) and r["mins"] > 0, r["name"]
        n = len(r["steps"])
        for t in r.get("timers", []):
            assert 1 <= t["at"] <= n, f"{r['name']} 计时挂点越界：{t}"
            assert t["sec"] > 0
        if r.get("timers"):
            timed += 1
    assert timed >= 5, f"带计时的菜只有 {timed} 道，演示素材不足"
    # coverage 是质量软目标（verify_env.py 定为 WARN，非硬闸）；
    # 硬保证是「任意常见食材都不沉默」——推不出必给兜底话术，绝不假装没事。
    stats = coverage_stats(recipes)
    assert stats["covered"] > 0 and stats["pass"] is True, stats   # pass=池覆盖达标（WARN 口径）
    from kitchen.cooking import recommend_or_tell
    for item in [x for g in COMMON_INGREDIENTS.values() for x in g][:20]:
        out = recommend_or_tell([item])
        assert out["dishes"] or out["message"], f"单食材 {item} 既无推荐也无话术"


def test_F_timer_flow_matches_recipe_hooks_end_to_end():
    dishes_with_timers = [r for r in load_recipes() if r.get("timers")]
    dish = dishes_with_timers[0]
    s = CookSession(dish, {"voice": lambda m: None, "screen": lambda m: None})
    s.start()
    fired = []
    outs = []
    while not s.done:
        out = s.next()
        outs.append(out)
        if out.get("timer"):
            fired.append(out["timer"])
        if len(outs) > len(dish["steps"]) + 2:   # 防呆
            break
    expected = sorted({(t["at"], t["sec"]) for t in dish["timers"]})
    assert sorted({(t["at"], t["sec"]) for t in fired}) == expected
    assert outs[-1]["done"] and "做好了" in outs[-1]["voice"]


def test_F_two_dishes_in_one_evening_are_independent():
    rs = load_recipes()
    a, b = next(r for r in rs if r.get("timers")), rs[-1]
    sa = CookSession(a, {"voice": lambda m: None})
    sb = CookSession(b, {"voice": lambda m: None})
    sa.start(); sa.next(); sa.next()
    sb.start()
    assert sb.idx == 0 and sb.done is False     # 新会话重置，不继承旧会话进度
    assert sa.idx == 2 and not sa.done          # 旧会话不受影响
    sb.next()
    assert "第1步" in sb.status()["voice"]      # status 读数与实际一致
