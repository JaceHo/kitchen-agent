#!/usr/bin/env python3
"""用户旅程演示（dev mimic，无模型依赖）：一条完整故事线走完全链路。

  下班回家 → 拍台面盘点 → 推荐 → 开始做菜 → 口语推进+计时到点播报
  → 中途离家（danger 上链）→ 折返（safe + 恢复事件）→ 每日简报

证据链落 data/journey.dev.jsonl（dev 隔离；每次运行重置，故事自洽不被上次
运行残留污染；KITCHEN_JOURNEY_LOG 可覆盖路径），末尾打印链复核结果。
用法：python3 scripts/journey_demo.py [--real]   # --real 用本地真模型跑巡检帧
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import DEFAULT_SINKS                      # noqa: E402
from kitchen.briefing import daily_summary, render_briefing    # noqa: E402
from kitchen.cooking import (CookSession, console_sinks,       # noqa: E402
                             recommend_or_tell)
from kitchen.events import append_event, verify_chain          # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol             # noqa: E402
from kitchen.state import KitchenState                         # noqa: E402

LOG = Path(os.environ.get("KITCHEN_JOURNEY_LOG")
           or (ROOT / "data/journey.dev.jsonl"))   # 旅程专用日志（可 env 覆盖）


def scripted_analyze(fixture_verdicts):
    """按目标 id 出判定：journey 的确定性替身（--real 时换真模型）。"""
    def _a(frame):
        return dict(fixture_verdicts.get(frame, {"normal": True, "hazards": []}))
    return _a


def main():
    # 探针 M6：旧实现只 append 不重置，重跑一次事件翻倍、日报数字失真；
    # 每次运行从空链开始，单次运行的 8 条事件即完整故事。
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text("", encoding="utf-8")
    use_real = "--real" in sys.argv
    sinks = console_sinks()

    print("== 1. 回家，拍台面盘点 ==")
    rec = recommend_or_tell(["西红柿", "鸡蛋", "土豆"])
    dish = rec["dishes"][0]
    print(f"  推荐: {dish['name']}（{len(dish['steps'])}步/{dish['mins']}分钟）")

    print("== 2. 开始做菜（全双工语音驱动） ==")
    sess = CookSession(dish, sinks)
    sess.start()
    sess.handle("下一步")
    sess.tick(now=time.time() + dish["timers"][0]["sec"] + 1
              if dish.get("timers") else time.time())     # 模拟调度循环到点

    print("== 3. 中途离家：灶还热着 ==")
    away_state = KitchenState(mode="away", stove_hot=0.9,
                              person_present=False, away_since=time.time() - 60,
                              updated_ts=time.time(), last_risk="warn")
    verdicts = {
        "stove": {"scene": "kitchen", "normal": False,
                  "appliances": [{"name": "燃气灶", "state": "running",
                                  "confidence": "高", "evidence": "蓝色火焰"}],
                  "hazards": [{"item": "明火离人", "confidence": "高"}]},
        "sink": {"scene": "kitchen", "normal": True, "hazards": []},
        "person": {"scene": "kitchen", "normal": False, "hazards": []},
    }
    an = scripted_analyze(verdicts)
    r1 = patrol(lambda t: t["id"], an, DEFAULT_SINKS, log_path=str(LOG),
                state=away_state, mode="away")
    print(f"  风险={r1['risk']} 事件已上链")

    print("== 4. 折返：人在灶台边 ==")
    r2 = patrol(lambda t: t["id"],
                scripted_analyze({**verdicts,
                                  "person": {"normal": True, "hazards": []}}),
                DEFAULT_SINKS, log_path=str(LOG), state=r1["next_state"])
    print(f"  风险={r2['risk']} 恢复事件已上链")

    print("== 5. 每日简报 ==")
    summ = daily_summary(str(LOG), since_ts=time.time() - 24 * 3600)
    voice, screen = render_briefing(summ, risk=r2["risk"])
    print(f"  【语音】{voice}")
    print(f"  【屏幕】{screen.replace(chr(10), ' | ')}")
    print("== 证据链复核 ==", verify_chain(LOG))
    if use_real:
        from kitchen.vision import analyze_image
        v = analyze_image(str(ROOT / "tests/fixtures/ingredients3.jpg"))
        print("== --real 真模型单帧 ==", v.get("summary"))


if __name__ == "__main__":
    main()
