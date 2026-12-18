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
