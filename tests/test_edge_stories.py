"""边界故事集 X1-X6（2026-12-18 第六轮）：专挑前五轮没碰的缝。

X1 断电续做   ：restore 后计时不谎报（无锚点不猜）、进度续走、快照往返幂等
X2 在场抖动   ：away_since 随「回画面—又离开」重计时不沿用旧值
X3 防篡改     ：证据链改一行/删一行/伪造行都精确 broken_at
X4 坏行容忍   ：半行 JSON 残留时复核报断点而非抛异常（真缺口，本轮修）
X5 音频误报边界：高噪低能样本不乱判、beep 只旁证不抬风险
X6 极端输入兜底：pantry-only / 空指令 / None / 大小写混排
"""
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.audio import detect_from_spectrum  # noqa: E402
from kitchen.cooking import CookSession, recommend_or_tell  # noqa: E402
from kitchen.events import append_event, verify_chain, Event  # noqa: E402
from kitchen.perception import fuse  # noqa: E402
from kitchen.state import KitchenState, risk_level, update_state  # noqa: E402


# ---------- X1 断电续做 ----------

def test_x1_restore_does_not_invent_timer_progress():
    d = {"name": "炖菜", "steps": ["焯水", "下锅", "收汁"], "mins": 40,
         "timers": [{"at": 2, "sec": 5}]}
    s = CookSession(d, {"voice": lambda m: None, "screen": lambda m: None})
    s.start(now=1000.0)
    s.next()                                   # 第1步
    snap = s.to_dict()
    r = CookSession.restore(snap, [d], {"voice": lambda m: None, "screen": lambda m: None})
    assert r.idx == 1 and r.tick(now=99999.0) == []      # 无 _t0：不猜、不谎报
    out = r.status(now=99999.0)
    assert "做到第1步" in out["voice"] and "计时已过点" not in out["voice"]
    n = r.handle("下一步", now=100000.0)                  # 恢复后序列续走
    assert "第2步" in n["voice"]
    assert CookSession.restore(snap, [d], {}) .to_dict() == snap   # 往返幂等


def test_x1_restore_unknown_dish_raises_honest_error():
    import pytest
    with pytest.raises(ValueError, match="找不到菜谱"):
        CookSession.restore({"name": "不存在", "idx": 0}, [], {})


# ---------- X2 在场抖动 ----------

def test_x2_away_timer_restarts_after_people_comes_and_goes():
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000.0, updated_ts=1000.0)
    assert risk_level(st, ts=1031.0) == "danger"
    back = update_state(st, 0.9, True, ts=1040.0)        # 回画面拿东西
    assert back.away_since is None
    gone = update_state(back, 0.9, False, ts=1050.0)     # 又出门
    assert gone.away_since == 1050.0                     # 重计时，不沿用 1000
    assert risk_level(gone, ts=1079.0) == "warn"         # 距新起点 29s
    assert risk_level(gone, ts=1081.0) == "danger"


def test_x2_person_absent_since_restarts_on_return():
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      person_absent_since=1000.0, updated_ts=1000.0)
    r = update_state(st, 0.9, True, ts=1100.0)
    assert r.person_absent_since is None
    g = update_state(r, 0.9, False, ts=1105.0)
    assert g.person_absent_since == 1105.0
    assert risk_level(g, ts=1160.0) == "warn"
    assert risk_level(g, ts=1166.0) == "danger"


# ---------- X3 防篡改 ----------

def _chain(path, n=3):
    for i in range(n):
        append_event(path, Event(ts=1000.0 + i, source="p", position="kitchen",
                                 scene=f"s{i}", hazard=f"h{i}", confidence="低"))
    return path


def test_x3_single_line_edit_breaks_chain(tmp_path):
    log = _chain(tmp_path / "c.jsonl")
    lines = log.read_text().splitlines()
    e = json.loads(lines[1]); e["hazard"] = "被改了"
    lines[1] = json.dumps(e, ensure_ascii=False)
    log.write_text("\n".join(lines))
    res = verify_chain(log)
    assert res["ok"] is False and res["broken_at"] == 2


def test_x3_deleted_middle_line_breaks_chain(tmp_path):
    log = _chain(tmp_path / "c.jsonl")
    lines = log.read_text().splitlines()
    del lines[1]
    log.write_text("\n".join(lines))
    res = verify_chain(log)
    assert res["ok"] is False and res["broken_at"] == 2   # 后继行的 prev_hash 对不上


def test_x3_forged_append_with_empty_prev_breaks(tmp_path):
    log = _chain(tmp_path / "c.jsonl")
    fake = Event(ts=2000.0, source="p", position="kitchen",
                 scene="x", hazard="伪造", confidence="高")   # prev/hash 均空
    log.open("a").write(fake.to_json() + "\n")
    res = verify_chain(log)
    assert res["ok"] is False and res["broken_at"] == 4


# ---------- X4 坏行容忍（复核工具自身的健壮性） ----------

def test_x4_half_line_crash_residue_reports_break_not_raise(tmp_path):
    log = _chain(tmp_path / "c.jsonl")
    log.open("a").write('{"ts": 123, "source": "p", "haz')   # 半行崩溃残留
    res = verify_chain(log)
    assert res["ok"] is False and res["broken_at"] == 4


def test_x4_blank_lines_are_ignored(tmp_path):
    log = _chain(tmp_path / "c.jsonl")
    log.open("a").write("\n\n")
    assert verify_chain(log)["ok"] is True


# ---------- X5 音频误报边界 ----------

def test_x5_loud_white_noise_not_hum():
    sr = 16000
    noisy = [0.4 * math.sin(2 * math.pi * (300 + (i % 5) * 90) * i / sr) for i in range(sr)]
    out = detect_from_spectrum(noisy, sr)
    kinds = {x["kind"] for x in out}
    assert "hum" not in kinds                       # 高过零率不判低频嗡鸣


def test_x5_beep_only_never_raises_risk_alone():
    fused = fuse([{"appliance": "微波炉", "state": "off", "confidence": "高"}],
                 [{"kind": "beep", "confidence": "高"}])
    assert any(h["kind"] == "beep" for h in fused["heard"])
    assert fused["hot"] < 0.5 and fused["cooking"] is False   # 单独声音不升级


# ---------- X6 极端输入兜底 ----------

def test_x6_pantry_only_never_silent():
    out = recommend_or_tell(["盐", "糖", "生抽"])
    assert out["dishes"] == [] and "凑不出" in out["message"]


def test_x6_hostile_text_inputs_do_not_crash():
    sinks = {"voice": lambda m: None, "screen": lambda m: None}
    d = {"name": "菜", "steps": ["一"], "mins": 3}
    s = CookSession(d, sinks)
    s.start(now=1.0)
    for bad in (None, "", "？？", "x" * 5000):
        out = s.handle(bad, now=2.0)
        assert "voice" in out                        # 任何输入都有回应
    assert s.idx in (0, 1)                           # 且推进状态可控


def test_x6_mixed_case_english_alias_normalizes():
    out = recommend_or_tell(["Tomatoes", "EGGS"])
    names = [r["name"] for r in out["dishes"]]
    assert "西红柿炒鸡蛋" in names
