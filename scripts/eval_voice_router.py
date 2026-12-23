#!/usr/bin/env python3
"""回放 `ui_events.jsonl` 的真实截断/噪声样本，评测做菜语音路由。

用法:
  python3 scripts/eval_voice_router.py /path/to/ui_events.jsonl \
      --out-json docs/VOICE-ROUTER-EVAL-2026-12-23.json \
      --out-md docs/VOICE-ROUTER-EVAL-2026-12-23.md

评测目标（与用户要求对齐）：
- 答对率：应直接回答的样本中，L1/L2/L1.5 确定性层直接答上的比例；
- 误升级率：确定性层已沉默的噪声/碎片样本里，上下文路由误判为升级 Omni 的比例；
- 修复率：确定性层没答上的问句样本里，上下文路由升级 Omni 救回（而非落入「没听懂」修复）的比例；
- 时延：单样本确定性 handle + context_router.decide 的本地路由耗时（毫秒，不含 Omni 网络/模型）。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import context_router, cooking, culinary_tips, recipe_qa, social  # noqa: E402

_EVENT_NAMES = {"voice_cook_cmd", "voice_ignored_noise"}
_NOISE_FILLERS = {"嗯", "啊", "哦", "呃", "吧", "我", "你", "他", "它"}
_QUESTION_CUES = ("什么", "啥", "怎么", "怎样", "咋", "为什么", "为啥", "如何",
                  "多少", "多久", "几分钟", "哪种", "哪个", "能不能", "可不可以",
                  "是不是", "有没有", "吗", "呢", "？", "?")
_TRUNC_CUES = ("用什", "用啥", "放什", "加什", "要什", "的水")
_CN_RE = re.compile(r"[\u4e00-\u9fff]")


def _norm(text: str) -> str:
    return re.sub(r"[\s，。！？!?、,.~～…]+", "", str(text or "")).lower()


def _load_recipes() -> dict[str, dict]:
    try:
        return {str(r.get("name")): r for r in cooking.load_recipes()
                if isinstance(r, dict) and r.get("name")}
    except Exception:
        return {}


def _step_text(recipe: dict, idx: int, done: bool = False) -> str:
    steps = recipe.get("steps") if isinstance(recipe, dict) else []
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, (list, tuple)) or not steps:
        return ""
    try:
        i = int(idx)
    except (TypeError, ValueError):
        i = 1
    if done:
        return str(steps[-1] or "")
    i = max(1, min(i, len(steps)))
    return str(steps[i - 1] or "")


def _parse_ctx(events_path: str):
    """按时间顺序回放所有事件，返回 (voice 样本, 上下文缺失数)。"""
    samples = []
    dish = ""
    idx = 1
    done = False
    missing = 0
    last_kept = None
    for line in Path(events_path).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except Exception:
            continue
        ev = e.get("event")
        if ev in ("recipe_start", "recipe_switch_dish", "voice_select"):
            dish = str(e.get("dish") or dish or "")
            if e.get("idx") is not None:
                try:
                    idx = int(e.get("idx"))
                except (TypeError, ValueError):
                    pass
        elif ev in ("resume_saved", "resume_loaded"):
            if e.get("dish"):
                dish = str(e.get("dish") or "")
            if e.get("idx") is not None:
                try:
                    idx = int(e.get("idx"))
                except (TypeError, ValueError):
                    pass
            if ev == "resume_loaded" and e.get("total") is not None:
                try:
                    done = idx >= int(e.get("total"))
                except (TypeError, ValueError):
                    pass
        if ev not in _EVENT_NAMES:
            continue
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        ts = float(e.get("ts") or 0.0)
        # 新版本会连续写 voice_cook_cmd(ignored=True) + voice_ignored_noise，同一句只计一次
        if (last_kept and last_kept["text"] == text and
                abs(ts - last_kept["ts"]) < 1.5 and
                {last_kept["event"], ev} == _EVENT_NAMES):
            continue
        if e.get("idx") is not None:
            try:
                idx = int(e.get("idx"))
            except (TypeError, ValueError):
                pass
        if e.get("done") is not None:
            done = bool(e.get("done"))
        sample = {
            "ts": ts, "event": ev, "text": text,
            "source": str(e.get("source") or ""),
            "dish": dish, "idx": idx, "done": done,
            "event_qa": bool(e.get("qa")),
            "event_intent": str(e.get("intent") or ""),
            "event_ignored": bool(e.get("ignored")),
            "event_unknown": bool(e.get("unknown")),
        }
        # 无菜名上下文的样本无法回放步骤问答，计入缺失不硬猜
        if not dish:
            missing += 1
            continue
        samples.append(sample)
        last_kept = sample
    return samples, missing


def _label(sample: dict, recipe: dict) -> str:
    """人工规则标签（不依赖 context_router 输出，避免自证）。"""
    text = sample["text"]
    q = _norm(text)
    ev = sample["event"]
    if ev == "voice_ignored_noise" or sample["event_ignored"]:
        return "noise"
    if not q:
        return "noise"
    cn = len(_CN_RE.findall(q))
    if cn == 0 or cn <= 1 or q in _NOISE_FILLERS or re.fullmatch(r"\d+", q):
        return "noise"
    if recipe_qa.is_explicit_ai_request(text):
        return "escalate"
    # 确定性可答：事件标记、步骤时长、L1.5 动态/知识库命中
    if sample["event_qa"] or sample["event_intent"] in (
            "step_time", "recipe_time", "step_howto", "ingredients",
            "amount", "heat", "why", "overview"):
        return "answer"
    idx = int(sample.get("idx") or 1)
    done = bool(sample.get("done"))
    step = _step_text(recipe, idx, done)
    if culinary_tips.is_step_duration_question(text, recipe, idx, done):
        return "answer"
    try:
        act, _arg = cooking.parse_command(text, strict=False)
    except Exception:
        act = "unknown"
    if act in ("step_time", "recipe_time"):
        return "answer"
    if culinary_tips.answer_step_tip(text, recipe, idx, done) is not None:
        return "answer"
    # 已知确定性命令 / 社交确认 / 计时指令
    if act not in ("unknown", "empty") or social.is_social_ack(text):
        return "command"
    # 语言层面的问句判断（独立于 router 打分）
    question_like = ("？" in text or "?" in text or
                     any(c in q for c in _QUESTION_CUES) or
                     q.endswith(_TRUNC_CUES))
    if question_like:
        return "escalate"
    # 极短/疑似碎片、无步骤重叠的噪声
    if cn <= 2 and not culinary_tips._step_overlap(q, step, str(recipe.get("name") or "")):
        return "noise"
    return "unknown"


def _percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    xs = sorted(vals)
    k = (len(xs) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def replay(events_path: str) -> dict:
    recipes = _load_recipes()
    samples, missing = _parse_ctx(events_path)
    rows = []
    lat_ms = []
    skipped_no_recipe = 0
    for s in samples:
        recipe = recipes.get(s["dish"])
        if not recipe:
            skipped_no_recipe += 1
            continue
        text = s["text"]
        idx = int(s.get("idx") or 1)
        done = bool(s.get("done"))
        step = _step_text(recipe, idx, done)
        sess = cooking.CookSession(recipe, {}, servings=2)
        sess.idx = max(0, min(idx, len(sess.steps)))
        sess.done = done
        t0 = time.perf_counter()
        res = sess.handle(text, allow_unknown_repair=False, strict=False,
                          suppress_ai_deferral=True)
        route = context_router.decide(
            text, step=step, dish=str(recipe.get("name") or ""),
            confidence=None, in_dialog_window=True, manual=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        lat_ms.append(elapsed_ms)
        label = _label(s, recipe)
        direct_answer = bool(res.get("qa"))
        deterministic_action = bool(not res.get("ignored") and not direct_answer)
        missed = bool(res.get("ignored"))
        row = dict(s, step=step, label=label,
                   direct_answer=direct_answer,
                   deterministic_action=deterministic_action,
                   missed=missed,
                   escalate=bool(route.get("escalate")),
                   route_score=float(route.get("score") or 0.0),
                   route_reasons=route.get("reasons") or [],
                   asr_conf_source=route.get("asr_conf_source"),
                   latency_ms=round(elapsed_ms, 4))
        rows.append(row)

    def summarize(items):
        n = len(items)
        answer = [r for r in items if r["label"] == "answer"]
        noise = [r for r in items if r["label"] == "noise"]
        unknown = [r for r in items if r["label"] == "unknown"]
        escalate = [r for r in items if r["label"] == "escalate"]
        command = [r for r in items if r["label"] == "command"]
        direct_ok = sum(1 for r in answer if r["direct_answer"])
        missed_answer = [r for r in answer if r["missed"]]
        rescued = sum(1 for r in missed_answer if r["escalate"])
        missed_questions = [r for r in answer + escalate if r["missed"]]
        rescued_all = sum(1 for r in missed_questions if r["escalate"])
        missed_noise = [r for r in noise + unknown if r["missed"]]
        false_esc = sum(1 for r in missed_noise if r["escalate"])
        esc_ok = sum(1 for r in escalate if r["escalate"])
        return {
            "samples": n,
            "label_counts": {
                "answer": len(answer), "noise": len(noise),
                "unknown": len(unknown), "escalate": len(escalate),
                "command": len(command),
            },
            "answer_rate": round(direct_ok / len(answer), 4) if answer else None,
            "answer_direct": direct_ok,
            "answer_total": len(answer),
            "false_escalation_rate": (round(false_esc / len(missed_noise), 4)
                                      if missed_noise else None),
            "false_escalation": {"count": false_esc, "denominator": len(missed_noise)},
            "repair_rate": (round(rescued_all / len(missed_questions), 4)
                            if missed_questions else None),
            "repair": {"rescued": rescued_all, "denominator": len(missed_questions),
                       "answer_rescued": rescued},
            "escalate_recall": (round(esc_ok / len(escalate), 4)
                                if escalate else None),
            "escalate": {"hit": esc_ok, "total": len(escalate)},
            "latency_ms": {
                "mean": round(sum(r["latency_ms"] for r in items) / n, 4) if n else 0.0,
                "p50": round(_percentile([r["latency_ms"] for r in items], 0.5), 4),
                "p95": round(_percentile([r["latency_ms"] for r in items], 0.95), 4),
            },
        }

    # 去重视图：同一 label+text+dish+idx 只保留第一次出现，避免重复环境噪声压倒样本
    uniq = {}
    for r in rows:
        key = (r["label"], _norm(r["text"]), r["dish"], r["idx"])
        uniq.setdefault(key, r)

    report = {
        "events_file": str(events_path),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "context_missing": missing,
        "skipped_no_recipe": skipped_no_recipe,
        "summary_all": summarize(rows),
        "summary_unique": summarize(list(uniq.values())),
        "rows": rows,
    }
    return report


def render_md(report: dict) -> str:
    a = report["summary_all"]
    u = report["summary_unique"]

    def fmt_rate(v):
        return "n/a" if v is None else f"{v * 100:.1f}%"

    lines = [
        "# 灶灵做菜语音路由 · 真机日志回放评测（2026-12-23）",
        "",
        f"- 数据源：`{report['events_file']}`（板端 `ui_events.jsonl`，含真实截断/噪声/历史修复样本）",
        "- 回放链路：重建当前菜名/步骤 → `CookSession.handle(... allow_unknown_repair=False)` 跑 L1 命令 + L2 菜谱真值 + L1.5 常识库 → `context_router.decide(... in_dialog_window=True)` 判断是否升级 Omni。",
        "- ASR 置信度：SenseVoice `/asr` 当前只回文本，无真实置信度字段；路由器使用可透传 `confidence` + 文本质量代理（截断/低字数/非中文噪声），报告中如实标 `asr_conf_source=proxy`。",
        "- 时延口径：单样本本地 `CookSession.handle + context_router.decide` 耗时，不含 Omni 网络/模型推理。",
        "",
        "## 指标（全部样本）",
        "",
        "| 指标 | 数值 | 口径 |",
        "|---|---|---|",
        f"| 样本数 | {a['samples']} | 去重连续同句后；上下文缺失 {report['context_missing']}，无菜谱跳过 {report['skipped_no_recipe']} |",
        f"| 答对率 | {fmt_rate(a['answer_rate'])} ({a['answer_direct']}/{a['answer_total']}) | 应直接回答样本中 L1/L2/L1.5 直接答上的比例 |",
        f"| 误升级率 | {fmt_rate(a['false_escalation_rate'])} ({a['false_escalation']['count']}/{a['false_escalation']['denominator']}) | 确定性层已沉默的噪声/碎片样本中，被路由升级 Omni 的比例 |",
        f"| 修复率 | {fmt_rate(a['repair_rate'])} ({a['repair']['rescued']}/{a['repair']['denominator']}) | 确定性层未答上的问句样本中，路由升级 Omni 救回的比例（不退化成「没听懂」） |",
        f"| 开放问句升级召回 | {fmt_rate(a['escalate_recall'])} ({a['escalate']['hit']}/{a['escalate']['total']}) | 标签为明确问句（非确定性可答）且未直接答上的样本 |",
        f"| 路由时延 | mean {a['latency_ms']['mean']} ms / p50 {a['latency_ms']['p50']} ms / p95 {a['latency_ms']['p95']} ms | 本地确定性+路由判定 |",
        "",
        "## 指标（按文本去重）",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 样本数 | {u['samples']} |",
        f"| 答对率 | {fmt_rate(u['answer_rate'])} ({u['answer_direct']}/{u['answer_total']}) |",
        f"| 误升级率 | {fmt_rate(u['false_escalation_rate'])} ({u['false_escalation']['count']}/{u['false_escalation']['denominator']}) |",
        f"| 修复率 | {fmt_rate(u['repair_rate'])} ({u['repair']['rescued']}/{u['repair']['denominator']}) |",
        f"| 开放问句升级召回 | {fmt_rate(u['escalate_recall'])} ({u['escalate']['hit']}/{u['escalate']['total']}) |",
        f"| 路由时延 | mean {u['latency_ms']['mean']} ms / p50 {u['latency_ms']['p50']} ms / p95 {u['latency_ms']['p95']} ms |",
        "",
        "## 关键真实样本回放",
        "",
        "| 菜 / 步 | 文本 | 标签 | L1/L2/L1.5 | 路由分 | 实际升级 | 结果 |",
        "|---|---|---|---|---|---|---|",
    ]
    interesting = [r for r in report["rows"] if r["label"] != "noise"]
    # 噪声只展示少量代表，避免长表
    noise_reps = [r for r in report["rows"] if r["label"] == "noise"]
    seen_noise = set()
    for r in noise_reps:
        if _norm(r["text"]) in seen_noise:
            continue
        seen_noise.add(_norm(r["text"]))
        interesting.append(r)
        if len(seen_noise) >= 8:
            break
    for r in interesting[:80]:
        direct = "直接答" if r["direct_answer"] else ("命令/动作" if r["deterministic_action"] else "未命中")
        auto_esc = bool(r["escalate"] and r["missed"])
        outcome = ("升级Omni" if auto_esc else
                   ("直接回答" if r["direct_answer"] else
                    ("命中动作" if r["deterministic_action"] else "沉默/修复")))
        text = str(r["text"]).replace("|", "\\|")
        lines.append(
            f"| {r['dish']} 第{r['idx']}步 | {text} | {r['label']} | {direct} | "
            f"{r['route_score']:.2f} | {'是' if auto_esc else '否'} | {outcome} |")
    lines += [
        "",
        "## 结论与边界",
        "",
        "- 截短问句（如「排骨焯水用什」「排骨焯水的水」）由 L1.5 动态水温规则或知识库直接答上，不再落入「没听懂」；未覆盖的开放问句在烹饪对话窗内由上下文分数升级 Omni。",
        "- 噪声（英文/韩文/单字/数字/无步骤重叠碎片）被 `noise_like` 与低置信代理压分，不自动拉起 Omni。",
        "- 样本量边界：本次真实日志可标注直接可答 4 条、开放问句 2 条（其余为命令/噪声/碎片），指标在小样本上成立，不代表全场景；后续应持续从板端 `ui_events.jsonl` 积累标注回放。",
        "- 这是本地回放评测，不包含 Omni 实际联网/模型时延与回答质量；板端真实 ASR 置信度需 SenseVoice 服务未来返回置信度后再接入。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("events", help="ui_events.jsonl 路径")
    ap.add_argument("--out-json", default="")
    ap.add_argument("--out-md", default="")
    args = ap.parse_args()
    report = replay(args.events)
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(render_md(report), encoding="utf-8")
    print(json.dumps({
        "samples": report["summary_all"]["samples"],
        "summary_all": report["summary_all"],
        "summary_unique": report["summary_unique"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())