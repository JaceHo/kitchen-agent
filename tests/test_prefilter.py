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
