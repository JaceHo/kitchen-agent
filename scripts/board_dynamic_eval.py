#!/usr/bin/env python3
"""灶灵 ZaoLing · 真实板端历史审计/动态帧评测（W2 可复算证据）。

在板端读取现有 `/maixapp/zaoling/data/audit.jsonl` 与相邻巡检照片，输出**只含聚合数字**的
JSON（不搬运/不公开个人照片），用于回答评审最关心的 W2 问题：
1. 板端长期运行的真实 unknown 率与失败原因（不是只报 happy path）；
2. 帧差预筛在真实板端画面序列中的静态/动态分布与节省率；
3. 按 app 会话还原预筛累计口径（`PrefilterState.summary()` 是累计数，进程重启会归零）。

边界（诚实）：
- 本脚本默认分析历史审计归档；若当前板子摆在办公桌而非厨房，输出会如实记录
  `scene_hints`，不会把办公桌画面冒充真实厨房动态评测；
- 真实厨房 6 场景（空灶/沸腾蒸汽/明火离人/人进出/弱光逆光/水槽线缆干扰）的
  标签化评测仍需按 `docs/EVAL.md` 的协议在厨房现场采帧；本脚本提供可复算的
  审计统计与帧差统计，不伪造场景标签。

用法（板端）：
  python3 scripts/board_dynamic_eval.py \
      --audit /maixapp/zaoling/data/audit.jsonl \
      --photos-dir /maixapp/zaoling/data \
      --out /tmp/board_dynamic_eval.json
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import math
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _parse_lines(path: Path) -> tuple[list[dict], int]:
    rows: list[dict] = []
    bad = 0
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
                else:
                    bad += 1
            except Exception:  # noqa: BLE001
                bad += 1
    except FileNotFoundError:
        pass
    return rows, bad


def _is_unknown_detail(d: dict) -> bool:
    if not isinstance(d, dict):
        return True
    if d.get("_error"):
        return True
    if d.get("confidence") == "未知":
        return True
    if d.get("normal") is None:
        return True
    sm = str(d.get("summary", "") or "")
    return (sm.startswith(("判定失败", "解析失败", "JSON 损坏", "采集/判定失败"))
            or "转人工确认" in sm and ("失败" in sm or "未知" in sm))


def _unknown_reason(d: dict) -> str:
    sm = str(d.get("summary", "") or "").strip()
    if sm:
        return sm[:80]
    if d.get("_error"):
        return str(d["_error"])[:80]
    return "unknown"


def _session_prefilter(patrol: list[dict]) -> dict:
    """按累计值回退点识别 app 会话，汇总每会话最终 prefilter 读数。

    板上 PrefilterState.summary() 每个进程从 0 累计；进程重启后 total 会变小。
    这里只取每个会话最后一条读数，避免重复累加同一累计值。
    """
    sessions: list[dict] = []
    cur: dict | None = None
    prev_total: int | None = None
    policy_has_cap = False
    for r in patrol:
        pf = (r.get("meta") or {}).get("prefilter")
        if not isinstance(pf, dict) or not pf.get("enabled", True):
            continue
        total = int(pf.get("total") or 0)
        if "max_reuse_sec" in pf:
            policy_has_cap = True
        if cur is None or (prev_total is not None and total < prev_total):
            if cur is not None:
                sessions.append(cur)
            cur = {"first_ts": r.get("ts"), "last_ts": r.get("ts"), "rounds": 1,
                   "total": 0, "analyzed": 0, "skipped": 0, "save_pct": 0.0,
                   "forced_max_age": int(pf.get("forced_max_age") or 0),
                   "has_cap": "max_reuse_sec" in pf}
        if cur is not None:
            cur["last_ts"] = r.get("ts")
            cur["rounds"] += 1
            cur["total"] = total
            cur["analyzed"] = int(pf.get("analyzed") or 0)
            cur["skipped"] = int(pf.get("skipped") or 0)
            cur["save_pct"] = float(pf.get("save_pct") or 0.0)
            cur["forced_max_age"] = int(pf.get("forced_max_age") or cur["forced_max_age"])
            cur["has_cap"] = cur["has_cap"] or ("max_reuse_sec" in pf)
        prev_total = total
    if cur is not None:
        sessions.append(cur)
    # 只用每会话最终值求总；单会话内不会把累计值重复相加。
    totals = {
        "sessions": len(sessions),
        "total": sum(s["total"] for s in sessions),
        "analyzed": sum(s["analyzed"] for s in sessions),
        "skipped": sum(s["skipped"] for s in sessions),
    }
    if totals["total"] > 0:
        totals["save_pct"] = round(100.0 * totals["skipped"] / totals["total"], 1)
    else:
        totals["save_pct"] = 0.0
    totals["forced_max_age"] = sum(s.get("forced_max_age", 0) for s in sessions)
    totals["max_reuse_cap_seen"] = policy_has_cap
    totals["per_session"] = [
        {k: s[k] for k in ("first_ts", "last_ts", "rounds", "total", "analyzed",
                           "skipped", "save_pct", "forced_max_age", "has_cap")}
        for s in sessions[-8:]
    ]
    return totals


def _frame_diff_between(a: Path, b: Path, size: int = 16, threshold: float = 6.0) -> float | None:
    try:
        from PIL import Image
        from kitchen.prefilter import frame_signature, signature_diff  # type: ignore
        sa = frame_signature(a, size=size)
        sb = frame_signature(b, size=size)
        return float(signature_diff(sa, sb))
    except Exception:  # noqa: BLE001
        try:
            from PIL import Image
        except Exception:
            return None
        try:
            with Image.open(a) as ia:
                va = list(ia.convert("L").resize((size, size), Image.BILINEAR).tobytes())
            with Image.open(b) as ib:
                vb = list(ib.convert("L").resize((size, size), Image.BILINEAR).tobytes())
            return sum(abs(x - y) for x, y in zip(va, vb)) / float(len(va))
        except Exception:  # noqa: BLE001
            return None


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    xs = sorted(vals)
    if len(xs) == 1:
        return round(xs[0], 3)
    pos = (len(xs) - 1) * q
    lo = int(math.floor(pos))
    hi = min(len(xs) - 1, lo + 1)
    frac = pos - lo
    return round(xs[lo] * (1 - frac) + xs[hi] * frac, 3)


def evaluate(audit_path: Path, photos_root: Path | None = None,
             threshold: float = 6.0, max_images: int = 0) -> dict:
    rows, bad_lines = _parse_lines(audit_path)
    patrol = [r for r in rows if r.get("kind") == "patrol"]
    ts_list = [float(r.get("ts")) for r in patrol if isinstance(r.get("ts"), (int, float))]
    start = min(ts_list) if ts_list else None
    end = max(ts_list) if ts_list else None
    gap_max = None
    if len(ts_list) >= 2:
        sts = sorted(ts_list)
        gap_max = round(max(b - a for a, b in zip(sts, sts[1:])), 3)

    risk_counts = collections.Counter(
        str((r.get("meta") or {}).get("risk") or "unknown") for r in patrol)
    target_total = 0
    target_unknown = 0
    unknown_reasons: collections.Counter = collections.Counter()
    vlm_calls = 0
    vocab_hits: collections.Counter = collections.Counter()
    detail_summaries: collections.Counter = collections.Counter()
    for r in patrol:
        meta = r.get("meta") or {}
        try:
            vlm_calls += int(meta.get("vlm_calls") or 0)
        except Exception:  # noqa: BLE001
            pass
        for d in meta.get("detail") or []:
            target_total += 1
            if _is_unknown_detail(d):
                target_unknown += 1
                unknown_reasons[_unknown_reason(d)] += 1
            sm = str(d.get("summary", "") or "")
            if sm:
                detail_summaries[sm[:60]] += 1
            for kw in ("办公", "桌面", "灶", "锅", "水槽", "厨房", "线缆", "明火", "蒸汽"):
                if kw in sm:
                    vocab_hits[kw] += 1

    pf = _session_prefilter(patrol)
    result: dict = {
        "schema": 1,
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "audit_file": str(audit_path),
        "records_total": len(rows),
        "bad_lines": bad_lines,
        "patrol": {
            "rounds": len(patrol),
            "first_ts": start,
            "last_ts": end,
            "span_hours": round((end - start) / 3600.0, 2) if start and end else None,
            "max_gap_sec": gap_max,
            "risk_counts": dict(risk_counts),
            "unknown_round_rate": round(len([1 for r in patrol
                                            if str((r.get("meta") or {}).get("risk") or "") == "unknown"])
                                       / len(patrol), 4) if patrol else None,
            "target_verdicts": target_total,
            "target_unknown": target_unknown,
            "target_unknown_rate": round(target_unknown / target_total, 4) if target_total else None,
            "unknown_reasons": [{"reason": k, "count": v}
                                for k, v in unknown_reasons.most_common(10)],
            "vlm_calls_sum": vlm_calls,
            "scene_hints": dict(vocab_hits),
            "top_summaries": [{"summary": k, "count": v}
                              for k, v in detail_summaries.most_common(10)],
        },
        "prefilter": pf,
    }

    # 相邻巡检帧差分布（只读照片，输出聚合值，不携带图片）
    diff_info: dict = {"enabled": bool(photos_root), "threshold": threshold}
    if photos_root is not None:
        pairs: list[float] = []
        prev_path: Path | None = None
        prev_key: str | None = None
        compared = 0
        missing = 0
        for r in patrol:
            rel = r.get("photo")
            if not rel:
                continue
            p = photos_root / str(rel)
            if not p.exists():
                missing += 1
                continue
            if prev_path is not None and str(p) != prev_key:
                d = _frame_diff_between(prev_path, p, threshold=threshold)
                if d is not None:
                    pairs.append(d)
                    compared += 1
                    if max_images and compared >= max_images:
                        break
            prev_path = p
            prev_key = str(p)
        dynamic = [x for x in pairs if x >= threshold]
        static = [x for x in pairs if x < threshold]
        diff_info.update({
            "pairs_compared": len(pairs),
            "missing_photos": missing,
            "static_lt_threshold": len(static),
            "dynamic_ge_threshold": len(dynamic),
            "dynamic_share_pct": round(100.0 * len(dynamic) / len(pairs), 1) if pairs else 0.0,
            "diff_p50": _pct(pairs, 0.50),
            "diff_p95": _pct(pairs, 0.95),
            "diff_max": round(max(pairs), 3) if pairs else None,
            "diff_mean": round(statistics.mean(pairs), 3) if pairs else None,
            "note": ("帧差来自历史巡检照片相邻帧（16×16 灰度、阈值 %.1f）；"
                     "若画面静止为主，dynamic_share 会偏低，不等同于厨房明火/蒸汽动态评测"
                     % threshold),
        })
    result["frame_diff_archive"] = diff_info
    result["notes"] = [
        "只输出聚合统计，不包含个人照片内容；照片仅从板端 data/ 本地只读。",
        "历史板端运行可能包含办公桌/非厨房画面；scene_hints 如实显示，不能冒充真实厨房场景。",
        "unknown 率来自 audit.jsonl 的 patrol detail；old board code may lack max_reuse_sec cap/model_contrib.",
    ]
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="灶灵真实板端历史审计/帧差评测")
    ap.add_argument("--audit", default=str(ROOT / "data" / "audit.jsonl"))
    ap.add_argument("--photos-dir", default="",
                    help="照片根目录（audit 里 photo 字段相对此目录）；默认与 audit 同目录")
    ap.add_argument("--out", default=str(ROOT / "data" / "board_dynamic_eval.json"))
    ap.add_argument("--threshold", type=float, default=6.0)
    ap.add_argument("--max-images", type=int, default=0, help="0=全部相邻帧")
    ap.add_argument("--no-images", action="store_true")
    args = ap.parse_args(argv)
    audit = Path(args.audit)
    photos = None if args.no_images else (
        Path(args.photos_dir) if args.photos_dir else audit.parent)
    res = evaluate(audit, photos, threshold=args.threshold, max_images=args.max_images)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    p = res["patrol"]
    print(json.dumps({
        "out": str(out), "patrol_rounds": p["rounds"],
        "span_hours": p["span_hours"], "unknown_rate": p["target_unknown_rate"],
        "prefilter_sessions": res["prefilter"].get("sessions"),
        "prefilter_save_pct": res["prefilter"].get("save_pct"),
        "pairs_compared": res["frame_diff_archive"].get("pairs_compared"),
        "dynamic_share_pct": res["frame_diff_archive"].get("dynamic_share_pct"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())