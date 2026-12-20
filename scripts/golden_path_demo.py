#!/usr/bin/env python3
"""dev 黄金路径演练 + 失败路径 + 证据链摘要（F1 / F3 / W2 / W5 的机器可查证据）。

一条故事线走完「判定 → 动作 → 事件上链 → 恢复闭环」：
  1. 拍台面盘点 → 推荐（菜谱库检索，不让模型自由发挥）
  2. 语音做菜：ASR 防抖去重、否定不前进、计时到点播报、走完收尾
  3. 离家 + 灶热 → danger：high 分级动作（屏幕/语音/推送）真实执行并上链
  4. 断网/模型端点异常 → unknown 转人工（不伪造 safe）
  5. 折返人在灶边 → safe + 「风险解除」恢复事件上链
  6. 每日简报（语音/屏幕）
  7. SHA-256 证据链复核

无网络依赖、确定性（菜谱/判定/时钟可注入），每次运行重置日志。
用法：python3 scripts/golden_path_demo.py [--log PATH] [--json PATH]
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.briefing import daily_summary, render_briefing   # noqa: E402
from kitchen.cooking import (CookSession, inventory_from_photos,  # noqa: E402
                             recommend_or_tell)
from kitchen.events import read_events, verify_chain          # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol            # noqa: E402
from kitchen.state import KitchenState                        # noqa: E402

DEFAULT_LOG = ROOT / "data" / "golden_path.dev.jsonl"
DEFAULT_JSON = ROOT / "data" / "golden_path.dev.json"
ACTION_NAMES = ("screen_alert", "voice_callout", "push",
                "manual_confirm", "log_only")


def _recording_sinks():
    calls: dict[str, list[str]] = {}

    def make(name):
        def _sink(msg):
            calls.setdefault(name, []).append(msg)
        return _sink

    return {k: make(k) for k in ACTION_NAMES}, calls


def _cook_stage() -> dict:
    calls: list[dict] = []
    sinks = {"voice": lambda m: calls.append({"sink": "voice", "msg": m}),
             "screen": lambda m: calls.append({"sink": "screen", "msg": m})}
    inv = inventory_from_photos(
        ["fixtures/ingredients1.jpg", "fixtures/ingredients2.jpg"],
        recognize=lambda p, **k: {"ingredients": ["西红柿", "鸡蛋", "土豆"]})
    rec = recommend_or_tell(inv["ingredients"])
    dish = rec["dishes"][0]
    sess = CookSession(dish, sinks, servings=2)
    T = 1_800_000_000.0                       # 注入厨师时钟：不依赖真实时间
    sess.start(now=T)
    first = sess.handle("下一步", now=T + 0.1)
    dedup = sess.handle("下一步", now=T + 0.5)       # 1.2s 内同指令：ASR 复读去重
    neg = sess.handle("先别下一步", now=T + 2.0)     # 否定前缀：不前进
    idx_after_neg = sess.idx
    fired = []
    timers = dish.get("timers") or []
    if timers:
        t0 = timers[0]
        fired += sess.tick(now=T + 0.1 + float(t0["sec"]) + 0.5)
    now = T + 10.0
    guard = 0
    while not sess.done and guard < 30:
        guard += 1
        now += 10.0
        sess.handle("下一步", now=now)
    fired += sess.tick(now=now + 1000.0)
    # 去重 tick：同一过点时刻再调一次不应重复播报
    repeated_tick = sess.tick(now=now + 2000.0)
    return {
        "inventory": inv["ingredients"],
        "inventory_failed": inv["failed"],
        "dish": dish["name"],
        "servings": sess.servings,
        "steps_total": len(sess.steps),
        "completed": sess.done,
        "first_step": first.get("step"),
        "debounce_deduped": bool(dedup.get("deduped")),
        "negated_ok": ("先不" in str(neg.get("voice", ""))
                       and idx_after_neg == 1),
        "timers_total": len(timers),
        "timers_fired": len(fired),
        "tick_idempotent": repeated_tick == [],
        "voice_calls": len([c for c in calls if c["sink"] == "voice"]),
        "saving_note": "省" in str(sess.sinks and calls[0]["msg"])
        or "省" in " ".join(c["msg"] for c in calls[:2]),
    }


def _away_verdicts():
    return {
        "stove": {"scene": "kitchen", "normal": False,
                  "appliances": [{"name": "燃气灶", "state": "running",
                                  "confidence": "高", "evidence": "蓝色火焰"}],
                  "hazards": [{"item": "明火离人", "confidence": "高",
                               "score": 0.92}],
                  "summary": "燃气灶明火未关"},
        "sink": {"scene": "kitchen", "normal": True, "hazards": []},
        "person": {"scene": "kitchen", "normal": True, "hazards": [],
                   "person_present": False},
    }


def run(log_path: str | Path | None = None, json_path: str | Path | None = None) -> dict:
    log_path = Path(log_path or os.environ.get("KITCHEN_GOLDEN_LOG") or DEFAULT_LOG)
    json_path = Path(json_path) if json_path else None
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")

    cook = _cook_stage()

    # ---- 3. 离家 + 灶热：danger 分级动作真实执行并上链 ----
    import time as _t
    now = _t.time()
    away_state = KitchenState(mode="away", stove_hot=0.9,
                              person_present=False,
                              person_absent_since=now - 600,
                              away_since=now - 600,
                              updated_ts=now, last_risk="warn")
    verdicts = _away_verdicts()
    away_sinks, away_calls = _recording_sinks()
    r_away = patrol(lambda t: t["id"], lambda frame: verdicts.get(frame),
                    away_sinks, log_path=str(log_path),
                    state=away_state, mode="away")

    # ---- 4. 判定失败（断网/端点不可达）：unknown 转人工，不伪造 safe ----
    fail_sinks, _ = _recording_sinks()

    def boom(frame):
        raise RuntimeError("模拟断网：模型端点不可达")

    r_fail = patrol(lambda t: t["id"], boom, fail_sinks,
                    log_path=str(log_path), targets=[KITCHEN_TARGETS[0]])

    # ---- 5. 折返：人在灶台边 → safe + 恢复事件 ----
    return_sinks, return_calls = _recording_sinks()
    back_verdicts = {
        "stove": {"scene": "kitchen", "normal": True, "hazards": [],
                  "appliances": [], "summary": "人在灶边看火"},
        "sink": {"scene": "kitchen", "normal": True, "hazards": []},
        "person": {"scene": "kitchen", "normal": True, "hazards": [],
                   "person_present": True},
    }
    r_back = patrol(lambda t: t["id"], lambda frame: back_verdicts.get(frame),
                    return_sinks, log_path=str(log_path),
                    state=r_away["next_state"])

    # ---- 6. 简报 ----
    summ = daily_summary(str(log_path), since_ts=0)
    voice, screen = render_briefing(summ, risk=r_back["risk"])

    # ---- 7. 证据链复核 ----
    events = read_events(log_path)
    chain = verify_chain(log_path)
    rows = [{"i": i,
             "hazard": str(e.get("hazard", "")),
             "confidence": str(e.get("confidence", "")),
             "actions": list(e.get("actions") or []),
             "hash8": str(e.get("hash", ""))[:8]}
            for i, e in enumerate(events, 1) if isinstance(e, dict)]

    result = {
        "schema": 1,
        "log": str(log_path),
        "cook": cook,
        "away": {"risk": r_away["risk"],
                 "actions": sorted(away_calls.keys()),
                 "push_calls": len(away_calls.get("push", [])),
                 "voice_calls": len(away_calls.get("voice_callout", []))},
        "failure": {"risk": r_fail["risk"],
                    "event": next((x for x in rows
                                   if "判定失败" in x["hazard"]), None)},
        "return": {"risk": r_back["risk"],
                   "push_calls": len(return_calls.get("push", []))},
        "briefing": {"total": summ.get("total"),
                     "high": summ.get("high"), "voice": voice,
                     "screen": screen},
        "chain": chain,
        "events": rows,
    }
    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    return result


def main() -> int:
    out_json = DEFAULT_JSON
    log = DEFAULT_LOG
    argv = sys.argv[1:]
    if "--log" in argv:
        log = Path(argv[argv.index("--log") + 1])
    if "--json" in argv:
        out_json = Path(argv[argv.index("--json") + 1])
    r = run(log, out_json)
    c = r["cook"]
    print(f"黄金路径 · {c['dish']}（{c['servings']}人份/{c['steps_total']}步）")
    print(f"  盘点 {c['inventory']}；防抖去重={c['debounce_deduped']} "
          f"否定不前进={c['negated_ok']} 计时 {c['timers_fired']}/{c['timers_total']}")
    print(f"  离家风险={r['away']['risk']} 动作={r['away']['actions']} "
          f"push×{r['away']['push_calls']}")
    fe = r["failure"]["event"] or {}
    print(f"  断网降级 risk={r['failure']['risk']} "
          f"事件=「{fe.get('hazard', '')}」({fe.get('confidence', '')}) "
          f"动作={fe.get('actions')}")
    print(f"  折返恢复 risk={r['return']['risk']}；链校验={r['chain']}")
    print(f"  简报：{r['briefing']['voice']}")
    print(f"-> {out_json}")
    ok = (r["chain"].get("ok") and r["away"]["risk"] == "danger"
          and "push" in r["away"]["actions"]
          and r["failure"]["risk"] == "unknown"
          and r["return"]["risk"] == "safe")
    print("GOLDEN_PATH:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())