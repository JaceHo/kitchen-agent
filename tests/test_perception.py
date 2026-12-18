#!/usr/bin/env python3
"""多模态感知融合的单测（确定性，无网络）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kitchen.perception import fuse, to_state_inputs
from kitchen.vision import parse_verdict


def test_gas_flame_high():
    r = fuse([{"appliance": "燃气灶", "state": "running",
               "evidence": "蓝色火焰", "confidence": "高"}])
    assert r["hot"] == 0.95 and r["confidence"] == "高" and r["cooking"]


def test_induction_boiling_medium():
    r = fuse([{"appliance": "电磁炉", "state": "running",
               "evidence": "锅内沸腾", "confidence": "中"}])
    assert abs(r["hot"] - 0.57) < 1e-6 and r["confidence"] == "中"


def test_all_off_low():
    r = fuse([{"appliance": "微波炉", "state": "off",
               "evidence": "无指示灯", "confidence": "高"}])
    assert r["hot"] == 0.0 and r["confidence"] == "低"


def test_unknown_stays_unknown():
    r = fuse([{"appliance": "电炉盘", "state": "unknown", "confidence": "低"}])
    assert r["confidence"] == "unknown"
    hot, present = to_state_inputs(r, person_present=False)
    assert hot == -1.0                      # 调用方保持旧值，不伪造


def test_empty_is_unknown():
    r = fuse([], [])
    assert r["confidence"] == "unknown"


def test_audio_is_circumstantial_only():
    r = fuse([], [{"kind": "sizzle", "confidence": "高"}])
    assert r["hot"] == 0.0                  # 单独声音不升级高危
    assert r["cooking"]                     # 但记「在烹饪」


def test_audio_never_marks_running():
    r = fuse([], [{"kind": "hum", "confidence": "高"}])
    assert all(s["state"] != "running" for s in r["states"].values())


def test_parse_verdict_scores_appliances():
    v = parse_verdict('{"normal":true,"appliances":[{"name":"燃气灶",'
                      '"state":"running","confidence":"高"}]}')
    assert v["appliances"][0]["score"] == 0.9


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"{name} OK")
