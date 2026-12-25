#!/usr/bin/env python3
"""预筛协议单测（确定性，零依赖、无网络）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kitchen.prefilter import call_budget, should_analyze


def test_first_frame_always_analyzed():
    assert should_analyze(None, 0.5) is True


def test_static_frames_skipped_motion_analyzed():
    assert should_analyze(0.50, 0.52) is False   # 静止：跳过
    assert should_analyze(0.50, 0.75) is True    # 人进出/火点开：分析
    assert should_analyze(0.50, 0.41) is True    # 双向变化都算动静


def test_call_budget_reads_like_s1_metric():
    b = call_budget(total_frames=720, analyzed=65)
    assert b["skipped"] == 655 and b["save_pct"] == 91.0, b
    assert call_budget(0, 0)["save_pct"] == 0.0    # 除零保护


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name} OK")


def test_prefilter_state_static_reuses_unknown_always_analyzes(tmp_path):
    from PIL import Image
    from kitchen.prefilter import PrefilterState

    p1 = tmp_path / "a.jpg"
    Image.new("RGB", (64, 64), (120, 120, 120)).save(p1, "JPEG")
    p2 = tmp_path / "b.jpg"
    Image.new("RGB", (64, 64), (200, 40, 40)).save(p2, "JPEG")
    gate = PrefilterState(threshold=6.0)
    assert gate.lookup("stove", str(p1)) is None        # 首帧必分析
    gate.save("stove", {"normal": True, "hazards": [], "summary": "ok"})
    reused = gate.lookup("stove", str(p1))              # 同画面 → 复用
    assert reused and reused["_prefilter"]["reused"] is True
    assert gate.lookup("stove", str(p2)) is None        # 画面明显变化 → 重新分析
    gate.save("stove", {"normal": False, "_error": "timeout"})
    assert gate.lookup("stove", str(p2)) is None        # 上轮 unknown/error 永不缓存
    s = gate.summary()
    assert s["total"] == 4 and s["analyzed"] == 3 and s["skipped"] == 1


def test_patrol_prefilter_skips_vlm_but_state_machine_keeps_time(tmp_path, monkeypatch):
    from PIL import Image
    from kitchen.patrol import patrol
    from kitchen.prefilter import PrefilterState
    from kitchen.state import KitchenState, update_state

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (10, 120, 30)).save(img, "JPEG")
    gate = PrefilterState(threshold=6.0)
    calls = []

    def analyze(frame):
        calls.append(frame)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "appliances": [{"name": "燃气灶", "state": "开", "confidence": 0.9}],
                "person_present": False}

    targets = [{"id": "stove", "label": "灶台"}, {"id": "person", "label": "人在场"}]
    st = KitchenState(mode="away")
    r1 = patrol(lambda t: str(img), analyze, {}, targets=targets,
                state=st, mode="away", prefilter=gate)
    st2 = r1.pop("next_state")
    r2 = patrol(lambda t: str(img), analyze, {}, targets=targets,
                state=st2, mode="away", prefilter=gate)
    assert len(calls) == 1                              # 同轮同帧复用 + 第二轮静止帧跳过
    assert all(v["_prefilter"]["reused"] for v in r2["detail"])
    assert r1["prefilter"]["total"] == 2
    assert r2["prefilter"]["total"] == 4
    assert r2["prefilter"]["analyzed"] == 2 and r2["prefilter"]["skipped"] == 2
    mc = r2["model_contrib"]
    assert mc["vision"]["calls"] == 0
    assert mc["vision"]["prefilter_reused_targets"] == 2
    assert mc["local_cv"]["probe_calls"] == 0
    assert mc["audio"]["provided"] is False and mc["audio"]["events"] == 0


def test_prefilter_state_max_reuse_forces_reanalysis_after_age(tmp_path):
    """静止画面不能无限复用旧 normal：超过 max_reuse_sec 必须强制重判。"""
    from PIL import Image
    from kitchen.prefilter import PrefilterState

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (90, 90, 90)).save(img, "JPEG")
    now = [1000.0]
    gate = PrefilterState(threshold=6.0, max_reuse_sec=60.0,
                          clock=lambda: now[0])
    assert gate.lookup("stove", str(img)) is None
    gate.save("stove", {"normal": True, "hazards": [], "summary": "ok"})

    now[0] = 1030.0
    reused = gate.lookup("stove", str(img))
    assert reused and reused["_prefilter"]["reused"] is True
    assert reused["_prefilter"]["age_s"] == 30.0
    assert reused["_prefilter"]["max_reuse_sec"] == 60.0

    now[0] = 1060.0
    assert gate.lookup("stove", str(img)) is None
    assert gate.last_forced == {
        "forced_reason": "max_age", "age_s": 60.0, "max_reuse_sec": 60.0}
    gate.save("stove", {"normal": True, "hazards": [], "summary": "recheck"})
    now[0] = 1061.0
    reused2 = gate.lookup("stove", str(img))
    assert reused2 and reused2["_prefilter"]["age_s"] == 1.0
    s = gate.summary()
    assert s["max_reuse_sec"] == 60.0
    assert s["forced_max_age"] == 1


def test_patrol_reports_max_age_forced_reason(tmp_path):
    from PIL import Image
    from kitchen.patrol import patrol
    from kitchen.prefilter import PrefilterState
    from kitchen.state import KitchenState

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (10, 120, 30)).save(img, "JPEG")
    now = [2000.0]
    gate = PrefilterState(threshold=6.0, max_reuse_sec=60.0,
                          clock=lambda: now[0])
    calls = []

    def analyze(frame):
        calls.append(frame)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "ok", "confidence": "高"}

    targets = [{"id": "stove", "label": "灶台"},
               {"id": "person", "label": "人在场"}]
    st = KitchenState(mode="away")
    r1 = patrol(lambda t: str(img), analyze, {},
                targets=targets, state=st, mode="away", prefilter=gate)
    st2 = r1.pop("next_state")
    now[0] = 2061.0
    r2 = patrol(lambda t: str(img), analyze, {},
                targets=targets, state=st2, mode="away", prefilter=gate)
    assert len(calls) == 2
    assert r2["prefilter"]["forced_max_age"] == 2
    assert r2["detail"][0]["_prefilter"]["reused"] is False
    assert r2["detail"][0]["_prefilter"]["forced_reason"] == "max_age"
    assert r2["detail"][0]["_prefilter"]["age_s"] >= 60.0


def test_prefilter_unknown_backoff_reuses_same_failed_frame_until_retry(tmp_path):
    """同画面上的 JSON 损坏/unknown：冷却窗内复用（不烧 VLM），到期再探测。"""
    from PIL import Image
    from kitchen.prefilter import PrefilterState

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (90, 90, 90)).save(img, "JPEG")
    now = [1000.0]
    gate = PrefilterState(threshold=6.0, unknown_retry_sec=120.0,
                          clock=lambda: now[0])
    assert gate.lookup("stove", str(img)) is None
    assert gate.last_probe["same_frame"] is None
    gate.save("stove", {"normal": False, "summary": "JSON 损坏",
                        "confidence": "未知"})

    now[0] = 1060.0
    reused = gate.lookup("stove", str(img))
    assert reused and reused["_prefilter"]["reused"] is True
    assert reused["_prefilter"]["reused_unknown"] is True
    assert gate.last_probe["same_frame"] is True
    s = gate.summary()
    assert s["analyzed"] == 1 and s["skipped"] == 1 and s["unknown_reused"] == 1

    now[0] = 1120.0
    assert gate.lookup("stove", str(img)) is None       # 冷却到期，重新探测
    assert gate.last_probe["same_frame"] is True
    assert gate.summary()["analyzed"] == 2


def test_patrol_event_gate_suppresses_unchanged_events_and_actions(tmp_path):
    """画面与判定结论不变：不重复写事件、不重复屏显/播报，报告 no_new_events。"""
    from PIL import Image
    from kitchen.patrol import patrol
    from kitchen.prefilter import PrefilterState
    from kitchen.state import KitchenState

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (10, 120, 30)).save(img, "JPEG")
    log = tmp_path / "events.jsonl"
    gate = PrefilterState(threshold=6.0, unknown_retry_sec=120.0,
                          clock=lambda: 1000.0)
    event_gate, alert_gate = {}, {"repeat_sec": 600.0}
    calls, actions = [], []

    def analyze(frame):
        calls.append(frame)
        return {"scene": "灶台", "normal": False, "hazards": [],
                "summary": "JSON 损坏", "confidence": "未知"}

    sinks = {"screen_alert": lambda m: actions.append(m) or True,
             "manual_confirm": lambda m: actions.append(m) or True}
    targets = [{"id": "stove", "label": "灶台"},
               {"id": "person", "label": "人在场"}]
    st = KitchenState(mode="home")
    r1 = patrol(lambda t: str(img), analyze, sinks, log_path=str(log),
                targets=targets, state=st, mode="home", prefilter=gate,
                alert_gate=alert_gate, event_gate=event_gate)
    st = r1.pop("next_state")
    assert r1["new_events"] == 2 and r1["no_new_events"] is False
    lines1 = log.read_text().splitlines()
    actions1 = list(actions)

    r2 = patrol(lambda t: str(img), analyze, sinks, log_path=str(log),
                targets=targets, state=st, mode="home", prefilter=gate,
                alert_gate=alert_gate, event_gate=event_gate)
    assert r2["new_events"] == 0 and r2["no_new_events"] is True
    assert r2["suppressed_events"] == 2 and r2["frame_unchanged"] is True
    assert "无新事件" in r2["summary"]
    assert r2["vlm_calls"] == 0 and len(calls) == 1
    assert log.read_text().splitlines() == lines1
    assert actions == actions1


def test_board_ui_static_patrol_audits_only_new_events(tmp_path):
    """主循环连续两轮同画面：只落 1 条巡检审计，第二轮状态提示无新事件。"""
    from PIL import Image
    from tests.test_board_ui import _make_ui
    from kitchen import audit_log, board_ui
    from kitchen.prefilter import PrefilterState
    from kitchen.state import KitchenState

    img = tmp_path / "static.jpg"
    Image.new("RGB", (64, 64), (180, 40, 30)).save(img, "JPEG")
    ui, _fake = _make_ui(tmp_path)
    gate = PrefilterState(threshold=6.0, unknown_retry_sec=120.0)
    calls = []

    def analyze(_frame):
        calls.append(_frame)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "正常", "confidence": "高"}

    rep = board_ui.run_ui_loop(
        ui, lambda t: str(img), analyze,
        targets=[{"id": "stove", "label": "灶台"},
                 {"id": "person", "label": "人在场"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home",
        interval=0.01, rounds=2, sinks={"log_only": lambda m: None},
        live_interval=0.0, need_exit=lambda: False,
        prefilter=gate, harness_enabled=False)
    assert len(calls) == 1
    entries = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert len(entries) == 1
    assert entries[0]["kind"] == "patrol" and entries[0]["action"] == "round"
    assert rep["no_new_events"] is True and rep["frame_unchanged"] is True
    assert "无新事件" in ui.status
