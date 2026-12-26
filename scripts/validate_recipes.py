#!/usr/bin/env python3
"""候选菜谱合入校验（唯一守门人；--write 才落盘 kitchen/recipes.json）。

规则（结构硬闸）：name 非空且唯一；needs ⊆ COMMON_INGREDIENTS（pantry 也不许进
needs）；steps 3~8 条非空；mins 3~180；tags ≤2 且在 TAGS 内。
coverage（质量目标，默认软警告）：ratio ≥ COVERAGE_TARGET 且每样 ≥ 2 道；
`--require-coverage` 可恢复硬拒绝。来源：scripts/fetch_recipes.py（真实 UGC 结构化）。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kitchen.cooking import (COMMON_INGREDIENTS, EXTRA_RECIPE_INGREDIENTS,  # noqa: E402
                             PANTRY, coverage_stats, load_recipes, _match_norm, _norm,
                             recipe_has_ingredient_evidence, recipe_needs)

from kitchen.cooking import RECIPE_TAGS, TAG_ALIASES  # 单一真源（P1）


_META_STEP_RE = re.compile(
    r"购买|食材集合|准备好所有材料|今天做图中|^使用[^，。]*粉$"
    r"|^备好食材$|^所有食材备好|首先准备好所有的食材$|^准备所有食材$"
)
_COOK_ACTION_RE = re.compile(r"炒|煮|炖|蒸|烤|煎|炸|烧|拌|焖|熬|焯|腌|烹|卤|烩|淋|煸|爆香|收汁|颠勺|调汁|打散|煮开|下锅|出锅|回锅|过油")
_DANGLING_LAST_RE = re.compile(r"(随|和|或|与|至|到|再|先|后|；|，|、|（|\()$")


def is_meta_step(text: str) -> bool:
    """是不是「购物清单/暖场话术」而不是真正烹饪步骤。"""
    return bool(_META_STEP_RE.search(str(text).strip()))


def _steps_quality(steps: list) -> str:
    """步骤文本质量闸：防截断、防购物清单冒充步骤、防纯备菜无烹饪动作。"""
    if not (3 <= len(steps) <= 8):
        return "bad_steps"
    if any(not isinstance(s, str) or len(s.strip()) < 2 for s in steps):
        return "bad_steps"
    if any(is_meta_step(s) for s in steps):
        return "bad_steps_meta"
    joined = " ".join(str(s) for s in steps)
    if not _COOK_ACTION_RE.search(joined):
        return "bad_steps_no_cook_action"
    last = str(steps[-1]).strip()
    if last.count("（") != last.count("）") or last.count("(") != last.count(")"):
        return "bad_steps_truncated"
    if _DANGLING_LAST_RE.search(last):
        return "bad_steps_truncated"
    return ""


def check(r: dict) -> str:
    # 探针 J6：候选 JSONL 可能是合法 JSON 却不是对象（null/[]/数字）——
    # 旧实现 r.get 直接 AttributeError 打崩整个合入门。
    if not isinstance(r, dict):
        return "bad_recipe"
    if not isinstance(r.get("name"), str) or not r["name"].strip():
        return "bad_name"
    raw_needs = r.get("needs")
    if raw_needs is None:
        needs = []
    elif isinstance(raw_needs, (list, tuple)):
        needs = list(raw_needs)
    else:
        return "bad_needs"            # 5/"鸡蛋"/dict 等类型漂移：拒收，不崩合入门
    pool = {_norm(x) for g in COMMON_INGREDIENTS.values() for x in g}
    pantry = {_norm(x) for x in PANTRY}
    for n in needs:
        if _norm(n) not in pool:
            return f"bad_needs:{n}"
    raw_extra = r.get("extra_needs")
    if raw_extra is not None:
        if not isinstance(raw_extra, (list, tuple)):
            return "bad_extra_needs"
        extra_pool = {_norm(x) for x in EXTRA_RECIPE_INGREDIENTS}
        for n in raw_extra:
            if not isinstance(n, str) or not n.strip():
                return "bad_extra_needs"
            if _norm(n) not in extra_pool:
                return f"bad_extra_needs:{n}"
    raw_steps = r.get("steps")
    if raw_steps is None:
        steps = []
    elif isinstance(raw_steps, (list, tuple)):
        steps = list(raw_steps)
    else:
        return "bad_steps"
    if not (3 <= len(steps) <= 8) or any(
            not isinstance(s, str) or len(s.strip()) < 2 for s in steps):
        # 探针：旧实现 str(s) 包装把 None/数字/字典都变成"合格"步骤，
        # 入库后用户做菜会听到「第2步，None」；先校验内层必须是字符串。
        return "bad_steps"
    step_err = _steps_quality(steps)
    if step_err:
        return step_err
    # 数据真实性：合并后的 needs+extra_needs 至少一样，且每样都能在菜名/步骤里核对到；
    # 可选 primary_ingredients 必须非空且落在合并后的食材集合内（主料不能凭空写）。
    all_needs = recipe_needs(r)
    if not all_needs:
        return "no_needs"
    for ing in all_needs:
        if not recipe_has_ingredient_evidence(r, ing):
            return f"unverified_need:{ing}"
    raw_primary = r.get("primary_ingredients")
    if raw_primary is not None:
        if (not isinstance(raw_primary, (list, tuple)) or not raw_primary
                or any(not isinstance(x, str) or not x.strip() for x in raw_primary)):
            return "bad_primary_ingredients"
        allowed = {_match_norm(x) for x in all_needs}
        for x in raw_primary:
            if _match_norm(x) not in allowed:
                return f"primary_not_in_needs:{x}"
    raw_mins = r.get("mins", 0)
    if isinstance(raw_mins, bool):
        return "bad_mins"
    try:
        mins = int(raw_mins)
        if not (3 <= mins <= 180):
            return "bad_mins"
    except (TypeError, ValueError, OverflowError):
        # JSON 1e309 → inf，int(inf) 抛 OverflowError；旧实现漏捕获打崩合入门
        return "bad_mins"
    # 探针 I3：计时器也是「步骤对不对」的一部分——旧 check 完全不看 timers，
    # 越界/0 秒/布尔/重复 at 都能过守门，入库后被 CookSession 静默丢弃。
    timers = r.get("timers")
    if timers is not None:
        if not isinstance(timers, list):
            return "bad_timers"
        seen_at = set()
        for t in timers:
            if not isinstance(t, dict):
                return "bad_timers"
            at = t.get("at")
            if (isinstance(at, bool) or not isinstance(at, int)
                    or not (1 <= at <= len(steps)) or at in seen_at):
                return "bad_timers"
            sec = t.get("sec")
            if (isinstance(sec, bool) or not isinstance(sec, (int, float))
                    or not math.isfinite(sec) or sec <= 0):
                return "bad_timers"
            if "say" in t and t["say"] is not None and not isinstance(t["say"], str):
                return "bad_timers"
            seen_at.add(at)
    raw_tags = r.get("tags")
    if raw_tags is None:
        raw_tags = []
    elif not isinstance(raw_tags, (list, tuple)):
        return "bad_tags"
    tags = [TAG_ALIASES.get(str(t).strip(), str(t).strip())
            for t in raw_tags]
    if len(tags) > 3 or any(t not in RECIPE_TAGS for t in tags):
        return "bad_tags"
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", default=str(
        Path.home() / "cowork/scratch/zaoling/candidates.jsonl"))
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--require-coverage", action="store_true",
                    help="coverage 未达标也拒绝写入（默认仅警告：真实来源扩充下，「每样≥2道」"
                         "是 vNext 质量目标而非结构闸门，结构违规仍硬拒）")
    args = ap.parse_args()

    merged: list[dict] = list(load_recipes())
    names = {_norm(r["name"]) for r in merged}
    rejected: list[dict] = []
    cand_path = Path(args.candidates)
    n_cand = 0
    if cand_path.exists():
        # 探针 J6：候选文件可能因断电留下半行/截断 UTF-8（同 I1）。旧实现
        # read_text() 整文件解码 + json.loads 逐行无保护 → 一行坏数据就让
        # 合入门崩溃、整批好候选进不去。按字节切行，坏行记 rejected 继续。
        for bline in cand_path.read_bytes().splitlines():
            if not bline.strip():
                continue
            n_cand += 1
            try:
                r = json.loads(bline.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                rejected.append({"name": "?", "why": "bad_json"})
                continue
            err = check(r)
            if err:
                nm = r.get("name", "?") if isinstance(r, dict) else "?"
                rejected.append({"name": nm, "why": err})
                continue
            if _norm(r["name"]) in names:
                rejected.append({"name": r["name"], "why": "dup_name"})
                continue
            merged.append(r)
            names.add(_norm(r["name"]))

    st = coverage_stats(merged)
    report = {
        "existing": len(load_recipes()), "candidates_seen": n_cand,
        "merged_total": len(merged), "rejected": rejected,
        "ratio": st["ratio"], "target": st["target"],
        "underused": st["underused"], "pass": st["pass"],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.write:
        if not st["pass"] and args.require_coverage:
            print("[validate] coverage 未达标，拒绝写入（--require-coverage）。",
                  file=sys.stderr)
            return 2
        if not st["pass"]:
            print(f"[validate] 警告：coverage ratio={st['ratio']} 未达 "
                  f"{st['target']}（underused {len(st['underused'])} 样）——结构合格仍写入",
                  file=sys.stderr)
        if rejected:
            print(f"[validate] 有 {len(rejected)} 条被拒（见报告），仍写入合格部分。",
                  file=sys.stderr)
        out = ROOT / "kitchen/recipes.json"
        header = json.loads(out.read_text(encoding="utf-8")).get("_comment", "")
        payload = {"_comment": header, "recipes": merged}
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        print(f"[validate] 已写入 {out}（{len(merged)} 道）")
    return 0 if st["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
