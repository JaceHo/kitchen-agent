#!/usr/bin/env python3
"""Dev-mode 六角度全面演示：把 user use case 拆成 6 个可复算的角度，逐角讲故事 + 断言。

  角度1 场景/数据真相   覆盖率、忌口、撞车去重、「换一批」真的能换
  角度2 用户旅程       冷启动→拍台面→补拍→口头补报→推荐→走菜→计时→收尾
  角度3 用户时序       插话不动锚点、迟到指令、ASR 防抖、跳步/回头重做
  角度4 系统时序       多进程并发写事件链仍完整（SHA-256 复核）、ts 非降
  角度5 厨房时序       真实菜谱计时流对齐 + 离家宽限边界（warn/danger）
  角度6 边界诚实       无证据不改旧值、极端约束不编菜、快照如实恢复

确定性：不连模型、不依赖 :8081；任一角度断言失败即非零退出。
用法：python3 scripts/demo_dev_angles.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.cooking import (COMMON_INGREDIENTS, CookSession,           # noqa: E402
                             coverage_stats, inventory_from_photos,
                             inventory_questions, load_recipes, merge_inventory,
                             recommend, recommend_or_tell)
from kitchen.events import Event, append_event, verify_chain            # noqa: E402
from kitchen.perception import fuse, to_state_inputs                    # noqa: E402
from kitchen.state import (AWAY_RETURN_GRACE_SEC, PERSON_GRACE_SEC,     # noqa: E402
                           KitchenState, risk_level, update_state)

SILENT = {"voice": lambda m: None, "screen": lambda m: None}
RESULTS: list[tuple[str, bool, str]] = []


def angle(no: int, title: str):
    print(f"\n── 角度{no} · {title} " + "─" * max(0, 42 - len(title)))


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")


def recognize(photo, **_kw):
    table = {"table.jpg": ["西红柿", "鸡蛋"], "fridge.jpg": ["豆腐"]}
    return {"ingredients": table.get(Path(photo).name, []), "notes": ""}


# ── 角度1：场景 / 数据真相 ────────────────────────────────────────────
def angle1():
    angle(1, "场景/数据真相（推荐系统的底座）")
    s = coverage_stats()
    check("常见食材池全覆盖", s["pass"] and s["ratio"] >= 0.95,
          f"{s['covered']}/{s['pool']} ratio={s['ratio']} underused={len(s['underused'])}")

    pool = [x for g in COMMON_INGREDIENTS.values() for x in g]
    rs = load_recipes()
    thin = [i for i in pool if sum(1 for r in rs if i in r["needs"]) < 2]
    check("每个常见食材 ≥2 道菜（任意食材都不沉默）", not thin, f"thin={thin[:3]}")

    hot = recommend(["猪肉", "土豆", "青椒"], avoid_tags=("辣",), top_k=2)
    check("忌口过滤生效（avoid_tags=辣）",
          all("辣" not in d["tags"] for d in hot), f"{[d['name'] for d in hot]}")

    two = recommend(["西红柿", "鸡蛋"], top_k=2)
    check("同一盘菜不重复占位（撞车去重）",
          len(two) == 2 and two[0]["name"] != two[1]["name"],
          f"{[d['name'] for d in two]}")

    more = recommend(["五花肉", "土豆", "青椒", "洋葱"], top_k=4)
    first = recommend(["五花肉", "土豆", "青椒", "洋葱"], top_k=2)
    check("「换一批」确实多出候选", len(more) > len(first),
          f"top2={[d['name'] for d in first]} → top4={[d['name'] for d in more]}")


# ── 角度2：用户旅程（冷启动到收尾） ──────────────────────────────────
def angle2():
    angle(2, "用户旅程（第一次用，一条链路走到底）")
    out0 = recommend_or_tell([])
    check("空库存诚实引导先盘点", out0["dishes"] == [] and "先拍" in out0["message"])

    inv = inventory_from_photos(["table.jpg", "fridge.jpg"], recognize=recognize,
                                api="http://unused/v1", model="m")
    check("拍台面+补拍冰箱合并去重",
          inv["ingredients"] == ["西红柿", "鸡蛋", "豆腐"] and inv["failed"] == 0,
          str(inv["ingredients"]))

    qs = inventory_questions(["西红柿"])
    check("盲区只问最少充分集（≤2 问）", 0 < len(qs) <= 2, "；".join(qs))

    merged = merge_inventory(inv["ingredients"], ["牛腩"])
    rec = recommend_or_tell(merged)
    names = {r["name"] for r in load_recipes()}
    check("视觉+口头补报后有推荐且全部出自本地库",
          bool(rec["dishes"]) and all(d["name"] in names for d in rec["dishes"]),
          f"{[d['name'] for d in rec['dishes']]}")

    dish = next(r for r in load_recipes() if r["name"] == rec["dishes"][0]["name"])
    sess = CookSession(dish, SILENT)
    boot = sess.start(now=1000.0)
    check("开场口播带省钱账", "省 15～25 元" in boot["voice"])

    seen, timers, finished = [], [], ""
    while not sess.done:
        o = sess.next()
        if o["step"]:
            seen.append(o["step"])
        if o.get("timer"):
            timers.append(o["timer"]["at"])
        if o["done"]:
            finished = o["voice"]
    check("分步走完 + 计时挂点与菜谱一致",
          seen == dish["steps"] and timers == [t["at"] for t in dish.get("timers", [])])
    check("收尾不丢口播、完成态自洽",
          "做好了" in finished and sess.status(now=1050.0)["done"] is True)


# ── 角度3：用户时序（插话/迟到/防抖/复活） ───────────────────────────
def angle3():
    angle(3, "用户时序（口语是乱序到达的）")
    d = {"name": "插话菜", "steps": ["一", "二"], "mins": 5,
         "timers": [{"at": 1, "sec": 10}]}
    s = CookSession(d, SILENT)
    s.start(now=1000.0)
    s.next()
    s.handle("还要多久", now=1002.0)
    s.handle("重复", now=1003.0)
    check("插话不移动计时锚点（到点仍响）", s.tick(now=1010.0) != []
          and s.tick(now=1011.0) == [])

    d2 = {"name": "迟到菜", "steps": ["一", "二", "三"], "mins": 5,
          "timers": [{"at": 1, "sec": 2}]}
    s2 = CookSession(d2, SILENT)
    s2.start(now=1000.0)
    s2.next()
    s2.tick(now=1003.0)                       # 计时已过点
    o = s2.handle("下一步", now=1004.0)
    check("计时响后才喊下一步：进度正常、不重播",
          o["step"] == "二" and s2.idx == 2 and s2.tick(now=1005.0) == [])

    a = s2.handle("下一步", now=2000.0)
    b = s2.handle("下一步", now=2000.5)       # ASR 重复识别
    c = s2.handle("下一步", now=2003.0)       # 过窗：真指令（收尾）
    check("ASR 防抖：1.2s 内同指令去重，过窗才算数",
          "第3步" in a["voice"] and b.get("deduped") is True
          and c["done"] is True and "做好了" in c["voice"], f"idx={s2.idx}")

    d3 = {"name": "回锅菜", "steps": ["一", "二"], "mins": 2}
    s3 = CookSession(d3, SILENT)
    s3.start(now=1000.0)
    s3.next(); s3.next(); s3.next()
    end = s3.handle("下一步", now=1001.0)
    back = s3.switch(1)
    check("做完后幂等收尾 + 「换第几步」回头重做",
          end["done"] is True and "做好了" in end["voice"]
          and back["step"] == "一" and back["done"] is False)


# ── 角度4：系统时序（多进程并发落链） ────────────────────────────────
def _writer(path: str, base: float, wid: int) -> int:
    for i in range(25):
        append_event(path, Event(ts=base + i * 0.01, source=f"proc{wid}",
                                 position="kitchen", scene=f"s{i}",
                                 hazard=None, confidence="高"))
    return 0


def angle4():
    angle(4, "系统时序（板上多进程同时写事件）")
    with tempfile.TemporaryDirectory() as td:
        log = Path(td) / "concurrent.jsonl"
        base = time.time()
        # 用独立子进程而不是 multiprocessing.Pool：macOS spawn 在 dev 租约/多服务环境里
        # 曾出现 SemLock 死锁，导致 `dev_setup.sh --full` 卡在角度4；独立进程既真实
        # 并发写同一文件，也不依赖 spawn 的锁/文件描述符继承。
        procs = [
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()),
                 "--writer", str(log), repr(base), str(wid)],
                cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True)
            for wid in range(4)
        ]
        errs = []
        for proc in procs:
            try:
                _, err = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate()
                errs.append("timeout")
            if proc.returncode != 0:
                errs.append(f"rc={proc.returncode}:{(err or '').strip()[:120]}")
        if errs:
            print("  [writer errors] " + " | ".join(errs))
        lines = [json.loads(x) for x in log.read_text().splitlines()]
        check("4 进程 × 25 条并发追加全入链", len(lines) == 100, f"n={len(lines)}")
        check("SHA-256 哈希链复核通过", verify_chain(str(log)).get("ok") is True)
        per_writer_ok = all(
            [e["ts"] for e in lines if e["source"] == f"proc{w}"]
            == sorted(e["ts"] for e in lines if e["source"] == f"proc{w}")
            for w in range(4))
        check("每个写入者的 ts 子序列非降（多写者全局序不可保证）", per_writer_ok)


# ── 角度5：厨房时序（真实计时流 + 风险升级） ─────────────────────────
def angle5():
    angle(5, "厨房时序（灶台上的时间承诺）")
    dish = next(r for r in load_recipes() if len(r.get("timers", [])) >= 2)
    s = CookSession(dish, SILENT)
    s.start(now=1000.0)
    armed = []
    while not s.done:
        o = s.next()
        if o.get("timer"):
            armed.append(o["timer"]["at"])
            fired = s.tick(now=s._t0 + o["timer"]["sec"] + 1)
            assert any(f["at"] == o["timer"]["at"] for f in fired)
    check("真实菜谱计时流：触发集合==挂点集合，不重不漏",
          armed == [t["at"] for t in dish["timers"]], f"{dish['name']} {armed}")

    bad = [(r["name"], t) for r in load_recipes() for t in r.get("timers", [])
           if not (1 <= t.get("at", 0) <= len(r["steps"])) or t.get("sec", 0) <= 0]
    check("硬闸：所有计时挂点在步骤范围内且 sec>0", not bad, f"bad={bad[:2]}")

    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000.0, updated_ts=1000.0)
    w = risk_level(st, ts=1000.0 + AWAY_RETURN_GRACE_SEC - 1)
    g = risk_level(st, ts=1000.0 + AWAY_RETURN_GRACE_SEC + 1)
    check("离家宽限边界：29s=warn / 31s=danger", w == "warn" and g == "danger",
          f"{w}→{g}")

    home = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                        person_absent_since=1000.0, updated_ts=1000.0)
    check("在家短暂离开同样有宽限（人不是永在画面里）",
          risk_level(home, ts=1000.0 + PERSON_GRACE_SEC - 1) == "warn")


# ── 角度6：边界诚实（不确定不说谎） ──────────────────────────────────
def angle6():
    angle(6, "边界诚实（没证据时不伪造结论）")
    hot, _ = to_state_inputs(fuse([], []), person_present=False)
    st = KitchenState(stove_hot=0.9, updated_ts=1000.0)
    kept = update_state(st, hot, False, ts=1000.0)
    low = update_state(kept, 0.2, False, ts=1000.0)
    check("画面 unknown + 静音：不改写旧热度、不伪造 safe",
          hot == -1.0 and kept.stove_hot == 0.9 and low.stove_hot == 0.9
          and risk_level(low, ts=1000.0) != "safe")

    names = {r["name"] for r in load_recipes()}
    got = recommend(["只在库外说的怪食材"], top_k=4)
    check("只剩库外食材：推不出就空，不编新菜", got == [])

    d = next(x for x in load_recipes() if len(x["steps"]) >= 4)
    s = CookSession(d, SILENT)
    s.start(now=1000.0)
    s.next(); s.next()
    snap = s.to_dict()
    s2 = CookSession.restore(snap, load_recipes(), SILENT)
    check("续做快照如实恢复进度", snap["idx"] == 2 and s2.idx == 2
          and s2.next()["step"] == d["steps"][2])
    while not s2.done:
        s2.next()
    s3 = CookSession.restore(s2.to_dict(), load_recipes(), SILENT)
    check("已完成的会话恢复后仍是完成态", s3.done is True)


def main() -> int:
    print("Dev-mode 六角度全面测试 · kitchen-agent")
    for fn in (angle1, angle2, angle3, angle4, angle5, angle6):
        fn()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 60)
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"  FAIL {name} — {detail}")
    print(f"结果：{passed}/{total} PASS")
    return 0 if passed == total else 1


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--writer":
        sys.exit(_writer(sys.argv[2], float(sys.argv[3]), int(sys.argv[4])))
    sys.exit(main())
