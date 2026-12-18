#!/usr/bin/env python3
"""⚠ 已弃用（2026-12-18，用户裁决「random 菜谱 no do not」）：
本脚本让模型凭空编菜、步骤用模板骨架合成（synth_steps），步骤可信度不足；
真实菜谱来源化请改用 scripts/fetch_recipes.py（下载真实 UGC 文本 → 只做结构化抽取）。
保留本文件仅作 coverage 覆盖算法的参考实现，不要再向 recipes.json 合入其产物。

（原说明）批量生成菜谱候选，走本地 llama.cpp :8081 文本 completion。
策略：目标食材驱动——每批让模型优先补「当前覆盖最弱」的池内食材。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kitchen.cooking import (COMMON_INGREDIENTS, load_recipes,  # noqa: E402
                             parse_json_loose, coverage_stats, _norm)

API = "http://127.0.0.1:8081/v1/chat/completions"
MODEL = "MiniCPM-V-4_6-Q4_K_M.gguf"
OUT = Path.home() / "cowork/scratch/kitchen-agent/candidates.jsonl"
TAGS = ["家常", "快", "下饭", "素", "辣", "甜酸", "汤", "炖菜", "蒸", "早餐"]
TARGET_TOTAL = 100
BATCH = 8


def ask(prompt: str, max_tokens: int = 1500, temperature: float = 0.35) -> str:
    body = {"model": MODEL, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(API, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.load(resp)["choices"][0]["message"].get("content") or ""


def _extract_recipes(text: str) -> list[dict]:
    """容错提取：优先 {"recipes":[...]} 对象，其次裸数组 [...]。

    实测（2026-12-18）：小模型会输出 markdown 围栏/解释尾随/漏括号，
    纯 json.loads 全灭——所以三层兜底。
    """
    s = text.strip()
    for fence in ("```json", "```"):
        if s.startswith(fence):
            s = s[len(fence):].strip()
    if s.endswith("```"):
        s = s[:-3].strip()
    d = parse_json_loose(s)                     # ① 对象（parse_json_loose 修引号/尾逗号）
    if isinstance(d, dict):
        for k in ("recipes", "dishes", "items"):
            if isinstance(d.get(k), list):
                return [x for x in d[k] if isinstance(x, dict)]
        return [d]
    i, j = s.find("["), s.rfind("]")            # ② 裸数组
    if 0 <= i < j:
        try:
            arr = json.loads(s[i:j + 1])
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except json.JSONDecodeError:
            pass
    return []                                   # ③ 放弃本批


# 步骤合成模板：模型只写 name/needs/mins/tags（实测小模型写步骤必然漂移，
# 会往 steps 里塞无关食材）；steps 由本地按类别骨架合成，保证零漂移。
_STEP_TEMPLATES = {
    "汤": ["{main}洗净切好备用", "锅中加水或高汤烧开", "下{main}煮到熟透入味",
            "加盐、几滴香油调味出锅"],
    "蒸": ["{main}处理好装盘", "水开后上锅大火蒸8分钟", "取出倒掉盘中汁水",
            "淋生抽和热油即可"],
    "炖": ["{main}切块焯水去腥", "热油爆香姜葱，下{main}煸炒",
            "加热水没过食材，小火炖40分钟", "加盐调味收汁出锅"],
    "素": ["{main}洗净切好备用", "热锅少油爆香蒜末",
            "下{main}大火快炒至断生", "加盐翻匀出锅"],
    "荤": ["{main}切片或切块，加生抽淀粉腌5分钟", "热锅凉油把{main}炒至变色盛出",
            "爆香配料后回锅，大火翻匀", "加盐和少许糖调味出锅"],
}


def synth_steps(name: str, needs: list[str], tags: list[str]) -> list[str]:
    meat = any(k in ", ".join(needs) for k in
               ("肉", "鸡", "鱼", "虾", "排", "牛", "蛋"))
    if "汤" in tags:
        tpl = _STEP_TEMPLATES["汤"]
    elif "蒸" in tags:
        tpl = _STEP_TEMPLATES["蒸"]
    elif "炖" in tags:
        tpl = _STEP_TEMPLATES["炖"]
    elif "素" in tags or not meat:
        tpl = _STEP_TEMPLATES["素"]
    else:
        tpl = _STEP_TEMPLATES["荤"]
    return [t.format(main=needs[0]) for t in tpl]


# 保底搭配：即使目标食材再偏，也能靠这几样高频主材/配菜凑出菜
_STAPLES = ["五花肉", "鸡蛋", "豆腐", "土豆", "西红柿", "青椒"]


def gen_batch(targets: list[str], existing: set[str],
              whitelist: list[str]) -> list[dict]:
    """短提示两段姿态（实测，2026-12-18）：
    MiniCPM-V 在 ~650 字中文提示（尤其带 50+ 个已有菜名列表）下会陷入
    长推理、content 为空且 finish=length；把提示压到 ~300 字并去掉菜名列表
    （去重交回本地做）后即稳定出数。重试=更低温+更小 token。
    """
    prompt = (
        "你是菜谱编辑。生成 %d 道家常菜，直接输出 JSON 对象"
        '{"recipes":[{"name":"菜名","needs":["..."],"mins":15,"tags":["家常"]}]}\n'
        "约束：needs 只能选这些：%s；至少一半菜要含目标食材：%s；"
        "needs 2~5 样；mins 5~60；不要与常见菜同名。%s" % (
            BATCH, "、".join(whitelist), "、".join(targets),
            "不输出思考过程。"))
    seq = []
    for temp, mt in ((0.3, 1200), (0.0, 700)):
        raw = ask(prompt, max_tokens=mt, temperature=temp)
        seq = _extract_recipes(raw)
        if seq:
            break
    out = []
    for d in seq:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        needs = [str(x) for x in (d.get("needs") or [])][:6]
        tags = [str(t) for t in (d.get("tags") or ["家常"])][:2]
        try:
            mins = int(d.get("mins", 15))
        except (TypeError, ValueError):
            mins = 15
        r = {"name": str(d["name"]).strip(),
             "needs": needs,
             "steps": synth_steps(str(d["name"]), needs, tags),
             "mins": mins, "tags": tags}
        out.append(r)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=TARGET_TOTAL)
    ap.add_argument("--batch", type=int, default=BATCH)
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    merged: list[dict] = list(load_recipes())
    names = {_norm(r["name"]) for r in merged}
    if out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if _norm(r["name"]) not in names:
                    merged.append(r)
                    names.add(_norm(r["name"]))
    print(f"[gen] 起点 {len(merged)} 道", flush=True)

    blacklisted: set[str] = set()   # 本跑中连续产不出候选的食材，跳过换下一批
    while len(merged) < args.target:
        stats = coverage_stats(merged)
        if stats["pass"]:
            print("[gen] coverage 已 pass，提前收工", flush=True)
            break
        counts: dict[str, int] = {}
        for r in merged:
            for n in {_norm(x) for x in r["needs"]}:
                counts[n] = counts.get(n, 0) + 1
        pool = [x for g in COMMON_INGREDIENTS.values() for x in g]
        weakest = [p for p in sorted(pool, key=lambda p: counts.get(_norm(p), 0))
                   if _norm(p) not in blacklisted]
        if not weakest:
            print("[gen] 可尝试食材全部拉黑仍不 pass，停止", flush=True)
            break
        targets = weakest[:8]
        whitelist = targets + [p for p in weakest[8:20]] + _STAPLES
        seen_wl = set()
        whitelist = [x for x in whitelist if not (x in seen_wl or seen_wl.add(x))]
        print(f"[gen] {len(merged)}/{args.target} 目标={targets}", flush=True)
        new = gen_batch(targets, set(names), whitelist)
        added = 0
        with out_path.open("a", encoding="utf-8") as fh:
            for r in new:
                if _norm(r["name"]) in names or not r["needs"] or not r["steps"]:
                    continue
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                merged.append(r)
                names.add(_norm(r["name"]))
                added += 1
        print(f"[gen] 本批 +{added}（解析到 {len(new)}）", flush=True)
        if added == 0:
            blacklisted.update(_norm(t) for t in targets)
            print(f"[gen] 空批次：{targets} 本轮拉黑，换下一批最弱", flush=True)
    st = coverage_stats(merged)
    print(f"[gen] 结束 total={len(merged)} ratio={st['ratio']} underused={len(st['underused'])}",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
