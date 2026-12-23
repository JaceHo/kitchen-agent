#!/usr/bin/env python3
"""评审证据包生成器：把 F1–F6 / W1–W6 的 loss points 变成可复算的本地硬闸。

一条命令汇总：
  · 黄金路径实跑（判定→动作→事件→恢复→简报→哈希链）
  · 口径守卫（claims_lint：隐私/效果表述与实际一致）
  · 测试收集数、菜谱覆盖、当前 commit、必交文档存在性
  · 未闭环项（PENDING）：板端证据、板上延迟数字、演示视频——dev 不假装完成
  · 可选 --live：用官方 MAP（真实 Key）在 fixture 上量 3 帧延迟（标注宿主；
    板到后在板上重跑同一命令即可替换为板端数字）

用法：
  python3 scripts/review_packet.py                 # dev 生成 docs/REVIEW-PACKET.md
  python3 scripts/review_packet.py --live          # 额外做 MAP 实测（需 MAP_API_KEY）
  python3 scripts/review_packet.py --strict        # 投稿前最终闸门：PENDING 也判失败
退出码：0 通过（--strict 时要求无 PENDING）；1 硬闸失败/仍有 PENDING。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from claims_lint import lint as claims_lint                   # noqa: E402
from golden_path_demo import run as run_golden_path          # noqa: E402

DEFAULT_OUT = ROOT / "docs" / "REVIEW-PACKET.md"
DEFAULT_LOG = ROOT / "data" / "golden_path.dev.jsonl"
MAP_LATENCY_FILE = ROOT / "data" / "map_latency.json"
BOARD_EVIDENCE_FILE = ROOT / "data" / "board_evidence.json"

REQUIRED_FILES = [
    "README.md", "docs/PROJECT.md", "docs/PITCH.md", "docs/DEMO-SCRIPT.md",
    "docs/EVAL.md", "docs/DEPLOY.md", "docs/SUBMISSION.md",
    "docs/SUBMISSION-CHEATSHEET.md", "docs/COOKING-SKILL.md",
    "docs/COMPETITION.md", "docs/COMPETITION-LOSS-AUDIT-2026-12-20.md",
    "kitchen/recipes.json", "scripts/dev_setup.sh", "scripts/verify_env.py",
    "scripts/claims_lint.py", "scripts/golden_path_demo.py",
    "scripts/board_preflight.py", "scripts/review_packet.py",
    "tests/test_pipeline_gates.py", "tests/test_competition_ready.py",
]

MAP_CASES = [
    ("ingredients1.jpg", ["西红柿", "鸡蛋"], "番茄+蛋+调料静物"),
    ("ingredients2.jpg", ["西红柿", "鸡蛋"], "番茄炒蛋备料实拍"),
    ("ingredients3.jpg", ["土豆", "鸡蛋"], "熟菜场景（640px）"),
]


def _git(root: Path) -> tuple[str, bool]:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root,
                             capture_output=True, text=True, timeout=10)
        st = subprocess.run(["git", "status", "--porcelain"], cwd=root,
                            capture_output=True, text=True, timeout=10)
        # 生成器自己会重写黄金日志/本证据包（时间戳与 hash 每次不同），
        # 这些产物不算「工作区脏」，否则每次生成都不可避免标 dirty。
        generated = {"data/golden_path.dev.json", "data/golden_path.dev.jsonl",
                     "data/metrics.json", "docs/METRICS.md",
                     "docs/REVIEW-PACKET.md"}
        dirty = any(
            line and "__pycache__" not in line and ".DS_Store" not in line
            and line[3:].strip() not in generated
            for line in st.stdout.splitlines())
        return sha.stdout.strip() or "unknown", dirty
    except Exception:                      # noqa: BLE001
        return "unknown", False


def _collect_tests(root: Path) -> int | None:
    """收集 pytest 用例数（不执行）。失败返回 None，交给硬闸报告。"""
    attempts = []
    for cmd in (["pytest", "--collect-only", "-q", "tests/"],
                [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/"]):
        try:
            r = subprocess.run(cmd, cwd=root, capture_output=True, text=True,
                               timeout=90, env={**os.environ, "KITCHEN_ENV": "dev"})
        except Exception:                  # noqa: BLE001
            attempts.append(f"{cmd[0]}: not found")
            continue
        m = re.search(r"(\d+)\s+tests?\s+collected", r.stdout)
        if m:
            return int(m.group(1))
        lines = [l for l in r.stdout.splitlines() if "::" in l]
        if lines and r.returncode in (0, 5):
            return len(lines)
        attempts.append(f"{cmd[0]}: rc={r.returncode} {r.stderr.strip()[:80]}")
    return None


def _live_map_smoke(root: Path) -> dict:
    """用真实 MAP Key 量 fixture 延迟；任何失败如实记录，不泄 Key。"""
    from kitchen.cooking import recognize_ingredients
    key = (os.environ.get("MAP_API_KEY")
           or os.environ.get("MODELBEST_API_KEY") or "").strip()
    if not key:
        return {"ok": False, "error": "未设置 MAP_API_KEY（先 source map.env）"}
    api = os.environ.get("MAP_API_BASE", "https://api.modelbest.cn/v1")
    model = os.environ.get("MAP_MODEL", "MiniCPM-V-4.7-1B")
    rows = []
    for fname, expect, _note in MAP_CASES:
        path = root / "tests" / "fixtures" / fname
        t0 = time.time()
        try:
            r = recognize_ingredients(str(path), api=api, model=model)
            dt = time.time() - t0
            got = r.get("ingredients", [])
            hit = [x for x in expect if any(x in g for g in got)]
            rows.append({"image": fname, "got": got,
                         "coverage": round(len(hit) / len(expect), 2) if expect else 0,
                         "sec": round(dt, 2), "ok": True})
        except Exception as e:             # noqa: BLE001
            rows.append({"image": fname, "got": [], "coverage": 0,
                         "sec": round(time.time() - t0, 2), "ok": False,
                         "error": f"{type(e).__name__}: {str(e)[:120]}"})
    secs = sorted(r["sec"] for r in rows if r["ok"])
    covs = [r["coverage"] for r in rows if r["ok"]]
    board = Path("/maixapp").exists()
    out = {
        "schema": 1,
        "measured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "hostkind": "board" if board else "dev-host",
        "host": f"{platform.system()} {platform.release()} {platform.machine()}",
        "api": api, "model": model, "rows": rows,
        "success": sum(1 for r in rows if r["ok"]),
        "total": len(rows),
        "mean_coverage": round(sum(covs) / len(covs), 2) if covs else None,
        "p50_sec": secs[len(secs) // 2] if secs else None,
        "max_sec": max(secs) if secs else None,
        "note": ("板端实测" if board else
                 "非板端（Mac/host）+ 官方 MAP：只证明真实 API 链路与量级，"
                 "板上数字待板到后在同一脚本重跑替换"),
    }
    out["ok"] = out["success"] == out["total"]
    try:
        MAP_LATENCY_FILE.parent.mkdir(parents=True, exist_ok=True)
        MAP_LATENCY_FILE.write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:                      # noqa: BLE001
        pass
    return out


def _pending_items(root: Path) -> list[str]:
    pending = []
    board_ev = root / "data" / "board_evidence.json"
    ev_ok = False
    if board_ev.exists():
        try:
            ev = json.loads(board_ev.read_text(encoding="utf-8"))
            ev_ok = ev.get("hostkind") == "board" and ev.get("ok") is True
        except Exception:                  # noqa: BLE001
            ev_ok = False
    if not ev_ok:
        pending.append("板端 preflight 证据：板上运行 `python3 scripts/board_preflight.py "
                       "--env-file ~/.config/zaoling/map.env`，产物 hostkind=board")
    lat = root / "data" / "map_latency.json"
    lat_ok = False
    if lat.exists():
        try:
            d = json.loads(lat.read_text(encoding="utf-8"))
            lat_ok = d.get("hostkind") == "board" and bool(d.get("ok"))
        except Exception:                  # noqa: BLE001
            lat_ok = False
    if not lat_ok:
        pending.append("板上延迟/成功率数字：板上跑 `python3 scripts/review_packet.py --live`，"
                       "把结果回填 `docs/EVAL.md` 待真机补测表")
    eval_p = root / "docs" / "EVAL.md"
    if eval_p.exists():
        n_tbd = eval_p.read_text(encoding="utf-8").count("待填")
        if n_tbd:
            pending.append(f"`docs/EVAL.md` 仍有 {n_tbd} 处「待填」")
    docs_vids = list((root / "docs").glob("*.mp4")) + list((root / "docs").glob("**/*.mp4"))
    video_dir = root / "video"
    all_vids = list(video_dir.glob("*.mp4")) if video_dir.exists() else []
    # 分镜草稿不算真板实拍成片；必须存在非 draft 的成片文件（或 docs/ 下视频）。
    final_vids = list(docs_vids) + [
        p for p in all_vids if "draft" not in p.name.lower() and "animatic" not in p.name.lower()
    ]
    if not final_vids:
        draft = next((p for p in all_vids if "draft" in p.name.lower()
                      or "animatic" in p.name.lower()), None)
        if draft is not None:
            pending.append(
                "演示视频（真板实拍成片，≤3 分钟，必须含板端实拍画面与判定的动作落地；"
                f"已有分镜草稿 `{draft.relative_to(root)}`，需替换真拍镜头后导出成片）")
        else:
            pending.append("演示视频文件（≤3 分钟，必须含板端实拍画面与判定的动作落地）")
    return pending


def generate(root: Path | str = ROOT, out: Path | str | None = None,
             live: bool = False, strict: bool = False,
             log_path: Path | str | None = None,
             test_count: int | None = None) -> dict:
    root = Path(root)
    out = Path(out) if out else (root / "docs" / "REVIEW-PACKET.md")
    fail: list[str] = []
    warn: list[str] = []

    missing = [rel for rel in REQUIRED_FILES if not (root / rel).exists()]
    if missing:
        fail.append("缺失必交/必查文件：" + "、".join(missing))

    try:
        claims = claims_lint(root)
    except Exception as e:                 # noqa: BLE001
        claims = {"ok": False, "violations": [], "checked": []}
        fail.append(f"claims_lint 运行失败：{e}")
    if not claims.get("ok"):
        for v in claims.get("violations", []):
            fail.append(f"口径违规 {v.get('file')}:{v.get('line')} "
                        f"「{v.get('match')}」— {v.get('why')}")

    log = Path(log_path) if log_path else root / "data" / "golden_path.dev.jsonl"
    try:
        gp = run_golden_path(log)
    except Exception as e:                 # noqa: BLE001
        gp = {}
        fail.append(f"黄金路径运行失败：{type(e).__name__}: {e}")
    if gp:
        if not gp.get("chain", {}).get("ok"):
            fail.append(f"证据链校验失败：{gp.get('chain')}")
        if gp.get("away", {}).get("risk") != "danger":
            fail.append("黄金路径：离家灶热未判 danger")
        if "push" not in (gp.get("away", {}).get("actions") or []):
            fail.append("黄金路径：danger 未执行 push 动作（F1 动作←判定断裂）")
        if gp.get("failure", {}).get("risk") != "unknown":
            fail.append("黄金路径：断网降级未判 unknown")
        fe = gp.get("failure", {}).get("event") or {}
        if "判定失败" not in str(fe.get("hazard", "")):
            fail.append("黄金路径：断网未产生「判定失败转人工」事件")
        if gp.get("return", {}).get("risk") != "safe":
            fail.append("黄金路径：折返未恢复 safe")
        if not any("风险解除" in e.get("hazard", "")
                   for e in gp.get("events", [])):
            fail.append("黄金路径：缺少「风险解除」恢复事件")

    commit, dirty = _git(root)
    n_tests = test_count if test_count is not None else _collect_tests(root)
    if not n_tests:
        fail.append("pytest 用例收集数为 0/未知（F2 可复现证据缺失）")
    elif n_tests < 300:
        fail.append(f"pytest 用例收集数异常偏低：{n_tests}")

    from kitchen.cooking import coverage_stats, load_recipes
    recipes = load_recipes()
    cov = coverage_stats(recipes)

    live_data = None
    if live:
        live_data = _live_map_smoke(root)
        if not live_data.get("ok"):
            warn.append(f"MAP --live 未全成功：{live_data.get('error') or live_data.get('success')}")
    else:
        if (root / "data" / "map_latency.json").exists():
            try:
                live_data = json.loads(
                    (root / "data" / "map_latency.json").read_text(encoding="utf-8"))
                live_data["_from_cache"] = True
            except Exception:              # noqa: BLE001
                live_data = None

    pending = _pending_items(root)
    if strict:
        fail.extend(f"[strict] {p}" for p in pending)

    res = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "commit": commit, "dirty": dirty, "tests": n_tests, "missing": missing,
        "recipes": len(recipes), "coverage": cov,
        "claims": claims, "golden": gp, "live": live_data,
        "pending": pending, "warn": warn, "fail": fail,
        "strict": strict, "ok": not fail,
        "out": str(out),
    }
    md = render_packet(res)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    return res


def render_packet(res: dict) -> str:
    gp = res.get("golden") or {}
    cook = gp.get("cook") or {}
    away = gp.get("away") or {}
    failure = gp.get("failure") or {}
    fe = failure.get("event") or {}
    ret = gp.get("return") or {}
    brief = gp.get("briefing") or {}
    chain = gp.get("chain") or {}
    cov = res.get("coverage") or {}
    claims = res.get("claims") or {}
    live = res.get("live")
    gate = "PASS" if res.get("ok") else "FAIL"
    L: list[str] = []
    a = L.append
    a("# 评审证据包 · REVIEW-PACKET（dev 实跑生成）")
    a("")
    a(f"> 生成：{res.get('generated_at')} · commit `{res.get('commit')}`"
      f"{'（working tree dirty）' if res.get('dirty') else ''} · "
      f"host=dev · 闸门：**{gate}**"
      f"{' · strict' if res.get('strict') else ''}")
    a("> 用途：把《COMPETITION-LOSS-AUDIT-2026-12-20》的 F1–F6 / W1–W6 逐条对到可复算证据。")
    a("> 边界：本文件由 Mac dev 环境生成；标 PENDING 的项**必须**板到后在板上闭环，不能用 dev 冒充。")
    a("")
    a("## 0. 一眼结论")
    a("")
    a(f"- 硬闸失败：{len(res.get('fail', []))} 项" +
      ("" if not res.get("fail") else " — " + "；".join(res["fail"])))
    a(f"- 待闭环 PENDING：{len(res.get('pending', []))} 项" +
      ("" if not res.get("pending") else " — " + "；".join(res["pending"])))
    a(f"- 警告：{len(res.get('warn', []))} 项" +
      ("" if not res.get("warn") else " — " + "；".join(res["warn"])))
    a("")
    a("## 1. 初审硬闸 F1–F6 对照")
    a("")
    a("| 防线 | 证据（本包/脚本可复算） | 状态 |")
    a("|---|---|---|")
    a(f"| F1 模型判定驱动动作（非 API 换皮） | 黄金路径：away 灶热 → `risk={away.get('risk')}`，"
      f"实际动作 `{away.get('actions')}`（push×{away.get('push_calls', 0)}，"
      f"voice×{away.get('voice_calls', 0)}）；事件行 `actions` 字段可回放 | "
      f"{'PASS' if away.get('risk') == 'danger' and 'push' in (away.get('actions') or []) else 'FAIL'} |")
    pending_all = " ".join(res.get("pending") or [])
    board_ok = "板端 preflight 证据" not in pending_all
    lat_ok = "板上延迟/成功率数字" not in pending_all
    board_note = ("板端证据=**已采**（`data/board_evidence.json`，hostkind=board）"
                  if board_ok else "板端证据=**PENDING**（见 §5）")
    a(f"| F2 硬件参与 + 材料可复现 | commit `{res.get('commit')}`；pytest 收集 {res.get('tests')} 例；"
      f"`./scripts/dev_setup.sh --full` 一键复跑；{board_note} | "
      f"{('PASS(dev+board)' if board_ok else 'PASS(dev) / 板端 PENDING') if not res.get('fail') else 'FAIL'} |")
    a(f"| F3 一条故事线走通 | 盘点 `{cook.get('inventory')}` → 推荐 `{cook.get('dish')}`"
      f"（{cook.get('servings')}人份/{cook.get('steps_total')}步）→ 计时 {cook.get('timers_fired')}/"
      f"{cook.get('timers_total')} → 离家 danger → 断网 unknown → 折返 safe → 简报 | "
      f"{'PASS' if gp.get('chain', {}).get('ok') else 'FAIL'} |")
    a(f"| F4 失败路径 / 证据链 | 断网事件「{fe.get('hazard')}」({fe.get('confidence')}) "
      f"动作 {fe.get('actions')}；链校验 ok={chain.get('ok')} count={chain.get('count')} | "
      f"{'PASS' if failure.get('risk') == 'unknown' and chain.get('ok') else 'FAIL'} |")
    missing = res.get("missing") or []
    a(f"| F5 必交材料清单 | 必查文件 {len(REQUIRED_FILES) - len(missing)}/{len(REQUIRED_FILES)}"
      + (f"（缺：{'、'.join(missing)}）" if missing else "")
      + f"；板上证据{'已采' if board_ok else 'PENDING'}；视频"
      + ("PENDING" if "演示视频文件" in pending_all else "已就位")
      + f" | {'PASS' if not missing else 'FAIL'} |")
    a(f"| F6 口径一致性 | claims_lint {len(claims.get('checked', []))} 个对外文件、"
      f"违规 {len(claims.get('violations', []))} 条（隐私精确版 + 禁绝对化） | "
      f"{'PASS' if claims.get('ok') else 'FAIL'} |")
    a("")
    a("## 2. 终评胜负手 W1–W6 对照")
    a("")
    a("| 胜负手 | 本包里的落点 | 状态 |")
    a("|---|---|---|")
    a("| W1 一句机制主张 | 判定本地闭环 + 证据哈希链 + 告警分级动作（§1 F1 行即机制证据） | PASS |")
    lat_note = ("板上延迟 PENDING" if not (lat_ok and isinstance(live, dict)
                                         and live.get("hostkind") == "board")
                else (f"板上延迟 p50={live.get('p50_sec')}s / max={live.get('max_sec')}s"
                      f"（{live.get('success')}/{live.get('total')} 成功）"))
    a(f"| W2 可复算数字 | 菜谱 {res.get('recipes')} 道，池覆盖 {cov.get('covered')}/{cov.get('pool')}"
      f"（ratio {cov.get('ratio')}，pass={cov.get('pass')}）；pytest {res.get('tests')} 例；"
      f"{lat_note} | "
      f"{('PASS(dev+board)' if lat_ok else 'PASS(dev)') if cov.get('pass') else 'FAIL'} |")
    a(f"| W3 10 分钟故事 | 黄金路径脚本 + `docs/DEMO-SCRIPT.md`；视频 PENDING | PASS(dev)/PENDING |")
    a("| W4 传播钩子 | `docs/PITCH.md` / `docs/STRATEGY-DISTRIBUTION.md` | PASS |")
    a(f"| W5 隐私一处不漏 | claims_lint ok={claims.get('ok')}；隐私精确版见 `docs/PITCH.md` §0.1 | "
      f"{'PASS' if claims.get('ok') else 'FAIL'} |")
    a("| W6 叙事分散 | `docs/PITCH.md` 一条主线：一机双专家（先胜后战 / 成本账）；材料入口 `SUBMISSION-CHEATSHEET.md` | PASS |")
    a("")
    a("## 3. 实测数字（dev）")
    a("")
    a(f"- 测试：pytest 收集 **{res.get('tests')}** 例；黄金路径日志 {chain.get('count')} 条事件，"
      f"SHA-256 链 ok={chain.get('ok')}")
    a(f"- 菜谱：{res.get('recipes')} 道；常见食材池覆盖 {cov.get('covered')}/{cov.get('pool')} "
      f"({cov.get('ratio')})；underused={cov.get('underused')}")
    a(f"- 简报输出：{brief.get('voice')}")
    if isinstance(live, dict) and live.get("rows"):
        tag = "板端" if live.get("hostkind") == "board" else "非板端 · dev Mac + 官方 MAP，仅证链路/量级"
        a(f"- MAP `--live` 实测（{tag}；{live.get('model')} @ {live.get('api')}）："
          f"API 成功 {live.get('success')}/{live.get('total')}，"
          f"p50={live.get('p50_sec')}s，max={live.get('max_sec')}s，"
          f"平均覆盖={live.get('mean_coverage')}")
        if live.get("mean_coverage") is not None and live["mean_coverage"] < 1:
            a("- 覆盖 <1 如实记录：小模型中文约束下仍偶发英文输出（EVAL 已知限制），"
              "板上用官方模型+严格重试复测；不把它藏进平均值。")
        a("")
        a("| 图片 | 识别 | 覆盖 | 耗时 |")
        a("|---|---|---|---|")
        for row in live["rows"]:
            a(f"| {row.get('image')} | {'、'.join(row.get('got') or []) or '—'} | "
              f"{row.get('coverage')} | {row.get('sec')}s |")
    else:
        a("- MAP `--live` 实测：未跑（`source ~/.config/zaoling/map.env && "
          "python3 scripts/review_packet.py --live`）")
    a("")
    a("## 4. 黄金路径事件样本（判定 → 动作 → 链）")
    a("")
    a("| # | 事件（hazard） | 置信 | 实际执行动作 | hash8 |")
    a("|---|---|---|---|---|")
    for e in gp.get("events", []):
        a(f"| {e.get('i')} | {e.get('hazard')} | {e.get('confidence')} | "
          f"`{e.get('actions')}` | `{e.get('hash8')}` |")
    a("")
    a("## 5. 仍需板端 / 人工闭环（PENDING）")
    a("")
    if res.get("pending"):
        for p in res["pending"]:
            a(f"- [ ] {p}")
    else:
        a("- 无（全部闭环）")
    a("")
    a("## 6. 复现命令")
    a("")
    a("```bash")
    a("./scripts/dev_setup.sh --full                    # 环境 + 全量 pytest + 黄金路径 + 口径 + 本包")
    a("python3 scripts/claims_lint.py                   # 口径守卫（F6/W5）")
    a("python3 scripts/golden_path_demo.py              # 黄金路径 + 失败路径 + 链校验（F1/F3/F4）")
    a("python3 scripts/board_preflight.py --env-file ~/.config/zaoling/map.env  # 板到 D0")
    a("python3 scripts/review_packet.py --live --strict # 投稿前最终闸门（PENDING 必须清零）")
    a("```")
    a("")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate competition review packet")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--log", default=None)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args()
    res = generate(out=args.out, live=args.live, strict=args.strict,
                   log_path=args.log)
    print(f"REVIEW_PACKET: {'PASS' if res['ok'] else 'FAIL'} · "
          f"tests={res['tests']} · chain={res['golden'].get('chain')} · "
          f"pending={len(res['pending'])} · fail={len(res['fail'])} -> {res['out']}")
    for x in res["fail"]:
        print(f"  [FAIL] {x}")
    for x in res["pending"]:
        print(f"  [PENDING] {x}")
    for x in res["warn"]:
        print(f"  [WARN] {x}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())