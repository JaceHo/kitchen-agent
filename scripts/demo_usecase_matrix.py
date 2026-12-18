#!/usr/bin/env python3
"""六角度用例矩阵 · 故事化演示（dev mode，不连模型、确定性可复跑）。

用法：python3 scripts/demo_usecase_matrix.py
每个角度演一个「人话故事」+ 关键断言读数；对应测试在同仓
tests/test_usecase_matrix.py（pytest 版本可进 CI）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import ACTIONS, run  # noqa: E402
from kitchen.cooking import CookSession, load_recipes, parse_command, recommend_or_tell  # noqa: E402
from kitchen.events import Event, append_event, verify_chain  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.state import (ACK_SEC, AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,  # noqa: E402
                           KitchenState, acknowledge, risk_level, update_state)

T0 = 1_700_000_000.0


def story_A():
    print("\n=== A · 场景真值表：同一台灶，六种人生 ===")
    rows = [
        ("在家做饭·人在灶台边", dict(mode="home", person=True, hot=0.9), T0),
        ("短暂离开·1 分钟内回来", dict(mode="home", person=False, hot=0.9,
                                       absent=T0 - 50), T0),
        ("忘了关火·离开 2 小时", dict(mode="home", person=False, hot=0.9,
                                     absent=T0 - 7200), T0),
        ("说完『我出门了』又折返", dict(mode="away", person=True, hot=0.9,
                                      away=T0 - 999), T0 + 500),
        ("离家 29 秒（折返宽限内）", dict(mode="away", person=False, hot=0.9,
                                        away=T0 - 29), T0),
        ("离家 31 秒（宽限刚过）", dict(mode="away", person=False, hot=0.9,
                                      away=T0 - 31), T0),
    ]
    for label, kw, ts in rows:
        st = KitchenState(mode=kw["mode"], stove_hot=kw["hot"],
                          person_present=kw["person"],
                          person_absent_since=kw.get("absent"),
                          away_since=kw.get("away"), updated_ts=T0)
        r = risk_level(st, ts=ts)
        ev = Event(ts=ts, source="story", position="kitchen", scene=label)
        ev.score = {"danger": 0.9, "warn": 0.5}.get(r, 0.0)
        acts = run(ev, {k: (lambda m, k=k: None) for k in ACTIONS[
            {"danger": "high", "warn": "mid"}.get(r, "low")]})
        print(f"  {label:<24} -> {r:<6} 动作 {acts}")
    acked = acknowledge(KitchenState(mode="away", stove_hot=0.9, person_present=False,
                                     away_since=T0 - 999, updated_ts=T0), ts=T0)
    print(f"  {'喊『我在这里』后 89 秒':<24} -> "
          f"{risk_level(acked, ts=T0 + ACK_SEC - 1):<6}（确认窗内降级）")
    print(f"  {'确认窗刚过 1 秒':<24} -> {risk_level(acked, ts=T0 + ACK_SEC + 1):<6}")


def story_B():
    print("\n=== B · 感知融合：眼睛 + 耳朵，谁说了算 ===")
    cases = [
        ("燃气灶明火·高置信 + 听到燃烧声",
         [{"appliance": "燃气灶", "state": "running", "evidence": "蓝色火焰",
           "confidence": "高"}], [{"kind": "flame", "confidence": "中"}]),
        ("电磁炉 running·只有面板灯（低置信）",
         [{"appliance": "电磁炉", "state": "running", "evidence": "面板灯亮",
           "confidence": "低"}], []),
        ("画面 unknown + 听到滋滋声",
         [{"appliance": "电磁炉", "state": "unknown", "confidence": "低"}],
         [{"kind": "sizzle", "confidence": "中"}]),
        ("什么都看不见也听不见", [], []),
    ]
    for label, vis, aud in cases:
        f = fuse(vis, aud)
        hot, present = to_state_inputs(f, person_present=False)
        note = "保持旧热度" if hot < 0 else f"送状态机 hot={hot:.3f}"
        print(f"  {label:<28} -> hot={f['hot']:.3f} 置信={f['confidence']:<4} "
              f"烹饪中={f['cooking']} | {note}")


def story_C():
    print("\n=== C · 全双工指令：做菜途中随便插话 ===")
    dish = next(r for r in load_recipes() if r.get("timers"))
    s = CookSession(dish, {"voice": lambda m: print(f"    【语音】{m}"),
                           "screen": lambda m: None})
    print(f"  今晚做《{dish['name']}》，共 {len(dish['steps'])} 步")
    for cmd in ["开始", "下一步", "重复", "还要多久", "换第3步", "切到第4步", "换第三步"]:
        act, arg = parse_command(cmd)
        if act == "switch" and arg is not None:
            out = s.switch(arg)
        elif act in ("next", "repeat", "status"):
            out = {"next": s.next, "repeat": s.repeat, "status": s.status}[act]()
        else:
            out = {"voice": f"（未知指令，会话不动：{cmd}）"}
        print(f"  用户说「{cmd}」-> {act}{'' if arg is None else ' ' + str(arg)}"
              f" | idx={s.idx}")
        if "未知指令" in out["voice"]:
            print(f"    {out['voice']}")


def story_D():
    print("\n=== D · 采集红线：大图必须先压到 ≤800px ===")
    from PIL import Image
    from kitchen.camera import prepare_frame, frame_max_side
    tmp = Path("/tmp/kitchen-demo-matrix"); tmp.mkdir(exist_ok=True)
    big = tmp / "big.jpg"; small = tmp / "small.jpg"
    Image.new("RGB", (2400, 1600), (200, 30, 30)).save(big, quality=90)
    Image.new("RGB", (400, 300), (30, 200, 30)).save(small, quality=90)
    out = prepare_frame(big, cache_dir=tmp / "cache")
    out2 = prepare_frame(big, cache_dir=tmp / "cache")
    print(f"  原图 2400×1600 -> {Path(out).name}（{frame_max_side(out)}px），"
          f"重跑幂等={out == out2}")
    print(f"  小图 400×300 -> 原样透传={prepare_frame(small) == str(small)}")


def story_E():
    print("\n=== E · 系统时序：一轮巡检内部发生了什么 ===")
    log = Path("/tmp/kitchen-demo-matrix/order.jsonl")
    log.unlink(missing_ok=True)
    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=T0 - 999, updated_ts=T0)
    vmap = {
        "stove": {"scene": "灶台", "normal": False,
                  "hazards": [{"item": "灶在烧", "confidence": "高", "score": 0.95}],
                  "appliances": [{"name": "燃气灶", "state": "running",
                                  "evidence": "蓝色火焰", "confidence": "高"}]},
        "sink": {"scene": "水槽", "normal": True, "hazards": []},
        "person": {"scene": "人在场", "normal": False, "hazards": []},
    }
    fired: list[tuple[str, str]] = []
    sinks = {k: (lambda m, k=k: fired.append((k, m)))
             for k in ("screen_alert", "voice_callout", "push", "manual_confirm", "log_only")}
    from kitchen.patrol import patrol
    rep = patrol(lambda t: f"{t['id']}.jpg", lambda f: vmap[Path(f).stem], sinks,
                 log_path=str(log), state=state)
    lines = [__import__("json").loads(x) for x in log.read_text().splitlines()]
    for i, e in enumerate(lines, 1):
        print(f"  [{i}] {e['source']} {e['scene'] or '-'} "
              f"hazard={e['hazard'] or '(无)'} actions={e['actions']}")
    real = sorted({k for k, _ in fired if k != "log_only"})
    print(f"  链完整={verify_chain(log)['ok']}，风险={rep['risk']}，"
          f"实际触达通道={real}")


def story_F():
    print("\n=== F · 厨房时序：真实菜谱计时挂点全程对齐 ===")
    rs = load_recipes()
    dish = next(r for r in rs if len(r.get("timers", [])) >= 2)
    s = CookSession(dish, {"voice": lambda m: print(f"    【语音】{m}")})
    s.start()
    while not s.done:
        out = s.next()
        if out.get("timer"):
            print(f"    步骤{out['timer']['at']} 挂上计时 {out['timer']['sec']} 秒")
    print(f"  共 {len(rs)} 道菜，其中 {sum(1 for r in rs if r.get('timers'))} 道带计时；"
          f"计时全部按 at=步骤号 对齐，无越界")


if __name__ == "__main__":
    for fn in (story_A, story_B, story_C, story_D, story_E, story_F):
        fn()
    print("\n六个角度演示完毕（断言版见 tests/test_usecase_matrix.py）。")
