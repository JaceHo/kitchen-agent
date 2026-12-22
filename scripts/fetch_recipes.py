#!/usr/bin/env python3
"""真实菜谱来源化（2026-12-18 立，替代「模型随机生成」路径）。

问题背景：gen_recipes.py 让模型凭空编菜、步骤用模板骨架合成——步骤不可信，
用户明确否决（「random 菜谱 no do not」「steps correct or wrong??」）。

本脚本改为**下载真实 UGC 菜谱文本 → 本地模型只做结构化抽取**（不发明菜色、
不编步骤）：
- 源：HuggingFace `wh1223/Chinese_Recipe_small`（cookery1.csv：菜名 + 一段式做法，
  2501 行 / 51 道唯一菜，同一菜约 50 条 UGC 变体）。经 hf-mirror 镜像下载。
  ⚠ license 未标注：仅作开发/演示用途，来源与取用日期记录在 docs/COOKING-SKILL.md。
- 选本：同一道菜的多条文本里，选「信号最强」的一条（数字/量词多、长度居中），
  确定性规则，可复算。
- 抽取：本地 llama.cpp 文本补全，提示压到 ~300 字；输出截断时用「逐 '}' 回切」
  兜底解析（实测 reasoning 会吃满 token）。
- 合入：产物交 validate_recipes.py 同一套规则（needs⊆食材池、steps 3~8、
  coverage≥95% 且每样≥2 道），--write 才落盘。

用法：
    python3 scripts/fetch_recipes.py --limit 5        # 试跑前 N 道，看质量
    python3 scripts/fetch_recipes.py                  # 全量 51 道
    python3 scripts/validate_recipes.py --candidates ~/cowork/scratch/kitchen-agent/candidates.real.jsonl --write
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kitchen.cooking import (COMMON_INGREDIENTS, EXTRA_RECIPE_INGREDIENTS,  # noqa: E402
                             _norm)

POOL = [x for g in COMMON_INGREDIENTS.values() for x in g] + list(EXTRA_RECIPE_INGREDIENTS)

# 别名归一（显式、可审计）：文本里的叫法 → 池内标准名
ALIAS = {"白苦瓜": "苦瓜", "凤爪": "鸡爪", "尖椒": "青椒",
         "鸡脯肉": "鸡胸肉", "花蛤": "蛤蜊", "梅花肉": "前腿肉",
         "卷心菜": "包菜"}
POOL_NORM = {_norm(x) for x in POOL}

API = "http://127.0.0.1:8081/v1/chat/completions"
MODEL = "MiniCPM-V-4_6-Q4_K_M.gguf"
SRC_URL = ("https://hf-mirror.com/datasets/wh1223/Chinese_Recipe_small"
           "/resolve/main/cookery1.csv")
CSV_PATH = Path.home() / "cowork/scratch/kitchen-agent/cookery1.csv"
OUT = Path.home() / "cowork/scratch/kitchen-agent/candidates.real.jsonl"
from kitchen.cooking import RECIPE_TAGS as TAGS_OK  # 单一真源（P1）

# needs 不走模型：实测小模型会虚构食材（「清蒸多宝鱼」抽出五花肉/猪肝）。
# 改为本地关键词命中（文本∪菜名 ∩ 常见食材池），零幻觉、可复算；
# 模型只负责它擅长的文本改写：拆步骤 + 估时 + 打标签。
PROMPT = (
    "把下面的菜谱步骤文本结构化为 JSON："
    '{{"name":"菜名","steps":["分步操作"],"mins":总耗时,"tags":["标签"]}}\n'
    "规则：steps 按操作顺序拆成 3~8 步，每步一句话，**不得新增文本没有的操作**；"
    "必须从处理食材写到出锅/完成，至少 4 步，必须包含真正的烹饪动作（炖/煮/炒/蒸/烤/煎/炸等），"
    "不要只写前几步备菜；最后一步是完成/出锅；"
    "mins 估总耗时 5~60 整数；"
    f"tags 只能从 {('、'.join(TAGS_OK))} 选，≤2 个。只输出 JSON。\n\n"
    "菜名：{name}\n步骤文本：{text}")


def ask(prompt: str, max_tokens: int, temperature: float) -> str:
    # enable_thinking=False：实测关思考后单次 1-2s（开者 8-9s 且常被 reasoning 吃满 token）
    body = {"model": MODEL, "temperature": temperature, "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(API, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.load(resp)["choices"][0]["message"].get("content") or ""


def salvage(text: str) -> dict | None:
    """从可能被 token 截断的输出里切出完整 JSON 对象。"""
    if not isinstance(text, str):
        return None
    s = text.strip()
    for fence in ("```json", "```"):
        if s.startswith(fence):
            s = s[len(fence):].strip()
    if s.endswith("```"):
        s = s[:-3].strip()
    start = s.find("{")
    if start < 0:
        return None
    try:
        return json.loads(s[start:])
    except json.JSONDecodeError:
        pass
    for cut in reversed([m.start() for m in re.finditer(r"}", s)]):
        try:
            return json.loads(s[start:cut + 1])
        except json.JSONDecodeError:
            continue
    return None


def pick_texts(rows: list[list[str]]) -> dict[str, str]:
    """同一菜名的多条 UGC 文本里确定性选一条：信号分（数字+量词命中）高、长度居中。"""
    by_name: dict[str, list[str]] = {}
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 2:
            continue
        if not isinstance(r[0], str) or not isinstance(r[1], str):
            continue
        if not r[0].strip() or not r[1].strip():
            continue
        name = r[0].strip()
        if name.lower().startswith("column"):
            continue  # CSV 表头
        by_name.setdefault(name, []).append(r[1].strip())
    picked = {}
    for name, texts in by_name.items():
        def signal(t: str) -> tuple:
            sig = len(re.findall(r"\d|[克勺毫升分钟根片个]", t))
            med = sorted(len(x) for x in texts)[len(texts) // 2]
            return (-sig, abs(len(t) - med))
        picked[name] = sorted(texts, key=signal)[0]
    return picked


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set()


def _dice(a: str, b: str) -> float:
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return 2 * len(A & B) / (len(A) + len(B))


_SOURCE_META_RE = re.compile(r"准备好所有材料|今天做图中|食材集合|需要购买|购买食材")


def _strip_source_meta(text: str) -> str:
    """丢掉 UGC 文本开头的暖场/购物清单话术，别把「准备好所有材料」当成第一步。"""
    parts = re.split(r"(?<=[。！？!?~～])", text)
    kept = [p for p in parts if p.strip() and not _SOURCE_META_RE.search(p)]
    return "".join(kept).strip() or text


def _validate_candidate(out: dict) -> str:
    """与合入门共用同一套真值闸：不合格的候选绝不落盘。"""
    from scripts.validate_recipes import check
    return check(out)


def _deterministic_steps(text: str) -> list[str] | None:
    """从原文确定性拆 3~8 步（仅作为模型只写备菜/截断时的兜底，不编造内容）。"""
    clean = _strip_source_meta(text)
    parts = [x.strip(" ，,；;~～") for x in re.split(r"[。！？!?\n]+", clean)]
    parts = [x for x in parts if len(x) >= 2 and not _SOURCE_META_RE.search(x)]
    if len(parts) < 3:
        extra = []
        for x in parts:
            extra.extend([p.strip() for p in re.split(r"[，,；;]", x) if len(p.strip()) >= 2])
        parts = extra
    while len(parts) > 8:
        i = min(range(len(parts) - 1), key=lambda j: len(parts[j]) + len(parts[j + 1]))
        parts[i:i + 2] = [parts[i] + "，" + parts[i + 1]]
    parts = [re.sub(r"[。！？!?~～]+$", "", x).strip() for x in parts]
    parts = [x for x in parts if len(x) >= 2][:8]
    return parts if 3 <= len(parts) <= 8 else None


def structure(name: str, text: str) -> dict | None:
    if not isinstance(name, str) or not isinstance(text, str):
        return None
    text = _strip_source_meta(text)
    # ① needs：本地关键词命中，绝不让模型经手（防虚构食材）
    blob = name + text
    # 先抠掉易误命中的调味/加工词（玉米油≠玉米、牛肉粉≠牛肉、爆香干辣椒≠香干）
    scan = re.sub(r"(玉米油|玉米面|玉米淀粉|牛肉粉|花生油|番茄酱|水淀粉|"
                  r"爆香干辣椒|小粉)", " ", blob)
    needs, seen = [], set()
    from kitchen.cooking import SINGLE_CHAR_DISHES
    tmp = scan
    for p in sorted(POOL, key=len, reverse=True):          # 长名优先，防「鸡」类短串误中
        if _norm(p) in seen:
            continue
        hit = (p in tmp or any(alias in tmp for alias, std in ALIAS.items()
                               if std == p))
        if hit and len(p) == 1:
            if p == "虾":
                ok = any(d in name for d in SINGLE_CHAR_DISHES.get(p, ()))
            elif p == "鱼":
                ok = ("鱼" in name and "鱼香" not in name)
            else:
                ok = False
            if not ok:
                continue                                   # 单字名需真实搭配（探针 P5）
        if hit:
            seen.add(_norm(p))
            needs.append(p)
            tmp = tmp.replace(p, " ")                      # 消费长名，防「鸡胸肉→鸡肉」
    if not needs:
        return None                                            # 池外菜：拒收（宁缺勿编）
    # 子串去重：「胡萝卜」命中后「萝卜」不再算（防短名误中长名）
    needs = [a for a in needs if not any(a != b and a in b for b in needs)]
    # 菜名里的主料优先保留，再补步骤里的配料；needs 只放 COMMON 池（保持
    # 82 样覆盖率与营养估算口径），池外真实主料进 extra_needs（2026-12-22）。
    needs.sort(key=lambda a: (0 if a in name else 1, -len(a)))
    common_norm = {_norm(x) for g in COMMON_INGREDIENTS.values() for x in g}
    extra_norm = {_norm(x) for x in EXTRA_RECIPE_INGREDIENTS}
    pool_needs = [x for x in needs
                  if _norm(x) in common_norm or _norm(x) not in extra_norm][:6]
    extra_needs = [x for x in needs if _norm(x) in extra_norm
                   and _norm(x) not in common_norm][:3]
    if not pool_needs and not extra_needs:
        return None

    # ② steps/mins/tags：模型只做文本改写
    prompt = PROMPT.format(name=name, text=text)
    for temp, mt in ((0.1, 900), (0.0, 1400), (0.3, 1800)):
        d = salvage(ask(prompt, max_tokens=mt, temperature=temp))
        if not isinstance(d, dict):
            continue
        raw_name = d.get("name")
        raw_steps = d.get("steps")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        if not isinstance(raw_steps, (list, tuple)):
            continue                     # 模型把 steps 写成整段字符串/数字：拒收重试，不逐字拆
        if not all(isinstance(s, str) for s in raw_steps):
            continue                     # 混入 null/数字/对象：不能变成 "None" 步骤
        try:
            from scripts.validate_recipes import is_meta_step
        except Exception:
            is_meta_step = lambda x: False  # noqa: E731
        steps = [s.strip() for s in raw_steps
                 if s.strip() and not is_meta_step(s)][:8]
        if not (3 <= len(steps) <= 8):
            continue
        # 步骤漂移防线：拆步是改写、不是创作；与原文大字节重合度过低 = 串行，拒收
        if _dice("".join(steps), text) < 0.20:
            continue
        raw_mins = d.get("mins", 15)
        if isinstance(raw_mins, bool):
            mins = 15
        else:
            try:
                mins = int(raw_mins)
            except (TypeError, ValueError, OverflowError):
                mins = 15                # inf/NaN 等模型脏值回落默认，不崩抓取循环
        raw_tags = d.get("tags")
        if isinstance(raw_tags, str):
            raw_tags = [raw_tags]
        elif not isinstance(raw_tags, (list, tuple)):
            raw_tags = []
        tags = [t.strip() for t in raw_tags
                if isinstance(t, str) and t.strip() in TAGS_OK][:2] or ["家常"]
        timers = []
        for i, s in enumerate(steps, 1):
            m = re.search(r"(\d+)\s*分钟", s)
            if m:
                timers.append({"at": i, "sec": int(m.group(1)) * 60})
        out = {"name": raw_name.strip(), "needs": pool_needs,
               "steps": steps, "mins": min(max(mins, 3), 180),
               "tags": tags, "timers": timers,
               "_src": "cookery1.csv"}
        if extra_needs:
            out["extra_needs"] = extra_needs
        if _validate_candidate(out) == "":
            return out
        # 小模型常只写前 3 步备菜就收尾（如「冰糖雪梨」只给切块/去皮/对半切）；
        # 只要步骤仍忠实于原文（上面的 Dice 已过），用原文句子确定性兜底拆步，
        # 不新增任何原文没有的操作，再送同一套真值闸。
        fb_steps = _deterministic_steps(text)
        if fb_steps:
            fb = dict(out)
            fb["steps"] = fb_steps
            fb_timers = []
            for i, st in enumerate(fb_steps, 1):
                m = re.search(r"(\d+)\s*分钟", st)
                if m:
                    fb_timers.append({"at": i, "sec": int(m.group(1)) * 60})
            fb["timers"] = fb_timers
            if _validate_candidate(fb) == "":
                return fb
        continue
    return None


def _load_done_names(out_path: Path) -> set[str]:
    """续跑读取已有候选（探针 I1）：断电可能截在 JSON 半行/汉字 UTF-8 中间；
    逐字节行解码，坏行跳过并告警，不能让一次断电永久卡死续抓。"""
    p = Path(out_path)
    if not p.exists():
        return set()
    done: set[str] = set()
    skipped = 0
    for bline in p.read_bytes().splitlines():
        if not bline.strip():
            continue
        try:
            row = json.loads(bline.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            skipped += 1
            continue
        name = row.get("name") if isinstance(row, dict) else None
        if isinstance(name, str) and name.strip():
            done.add(_norm(name))
        else:
            skipped += 1
    if skipped:
        print(f"[fetch] 已有候选 {p} 有 {skipped} 行损坏/无效，已跳过续跑",
              file=sys.stderr)
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 道（试跑）")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    if not CSV_PATH.exists():
        print(f"[fetch] 下载源数据 → {CSV_PATH}", flush=True)
        CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(SRC_URL, CSV_PATH)

    rows = list(csv.reader(io.open(CSV_PATH, encoding="utf-8-sig")))
    picked = pick_texts(rows)
    names = sorted(picked)
    if args.limit:
        names = names[:args.limit]
    print(f"[fetch] 源 {len(rows)} 行 / 唯一菜 {len(picked)} 道，本次处理 {len(names)}",
          flush=True)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = _load_done_names(out_path)
    if out_path.exists():
        print(f"[fetch] 已有候选 {len(done)} 道，跳过", flush=True)
        # 截断尾行没有换行符：先补换行，否则新候选会黏在坏尾行后面一起丢（探针 I1）
        raw = out_path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            with out_path.open("ab") as fh:
                fh.write(b"\n")

    ok = fail = 0
    with out_path.open("a", encoding="utf-8") as fh:
        for i, name in enumerate(names, 1):
            if _norm(name) in done:
                continue
            d = structure(name, picked[name])
            if d is None:
                fail += 1
                print(f"[fetch] {i}/{len(names)} {name} ✗（解析失败）", flush=True)
                continue
            fh.write(json.dumps(d, ensure_ascii=False) + "\n")
            ok += 1
            print(f"[fetch] {i}/{len(names)} {name} ✓ needs={d['needs']}",
                  flush=True)
    print(f"[fetch] 结束：成功 {ok}，失败 {fail} → {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
