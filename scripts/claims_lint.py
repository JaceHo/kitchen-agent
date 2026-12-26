#!/usr/bin/env python3
"""口径守卫：公开表述里的隐私/效果 claim 必须与实际链路一致（W5 / F6）。

背景（docs/COMPETITION-LOSS-AUDIT-2026-12-20.md）：
- 旧 PITCH 第一版写「画面绝不出家门」，但板上推理帧走官方 MAP API；
- 对外材料里的绝对值（「零误报」「100% 准确」）会被评委按证据反打。
本脚本扫描对外口径面（README + 指定 docs），做两件事：
1. 禁词扫描：夸大/与 MAP 链路矛盾的说法一律 FAIL；
2. 必含句子扫描：PITCH/SUBMISSION-CHEATSHEET/PROJECT/README 必须写出精确版口径。
竞争推演/审计类文档（COMPETITION*.md、*-AUDIT*.md、REVIEW-PACKET.md）不扫，
它们允许引用旧说法作为「已修正」的历史记录。

用法：python3 scripts/claims_lint.py [--json]
退出码：0 全部通过；1 有违规。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 对外口径面（历史审计/竞争推演文档不在内）
CLAIM_FILES = [
    "README.md",
    "docs/PITCH.md",
    "docs/PROJECT.md",
    "docs/SUBMISSION.md",
    "docs/SUBMISSION-CHEATSHEET.md",
    "docs/DEMO-SCRIPT.md",
    "docs/STRATEGY-DISTRIBUTION.md",
    "docs/EVAL.md",
    "docs/DEPLOY.md",
    "docs/LOCAL-MODEL.md",
    "docs/JUDGE-QUICKSTART.md",
    "docs/MODEL-CONTRIBUTION.md",
    "docs/NUTRITION-MEMORY.md",
    "docs/HARNESS-MEMORY.md",
    "docs/METRICS.md",
    "docs/FEEDBACK-SPEC.md",
    "docs/CONSOLE.md",
    "docs/BRAND-2026-12-22.md",
    "docs/USE-CASE-MATRIX.md",
]

# 禁词：与链路事实矛盾，或无法复算的绝对化承诺
BANNED = [
    (r"绝不出家门|永不出户|画面永不?出", "隐私过度承诺：推理帧在判定时刻会经 MAP API 上传"),
    (r"完全离线|纯离线|零云端|绝不上传", "隐私过度承诺：板上视觉语义理解走 MAP，出网含推理帧与结构化事件"),
    (r"100\s*%\s*(?:准确|识别率|成功率)|零误报|绝不误报", "效果绝对化：样本量小，按 EVAL 口径必须给可复算数字"),
    # 仅当不是「不靠/不做 7×24 连续录像」这类否定语境时才违规
    (r"7\s*[×x]\s*24\s*连续录像", "与「非连续录像」口径矛盾（仅在判定时刻抓单帧）", True),
    (r"49/82", "旧菜谱覆盖口径已过时：用 scripts/coverage_report.py 现数，不引用历史数字"),
    # 旧测试数/旧规划口径（2026-12-21 扩展：防止文档滞后于实数）
    (r"\b813\b", "旧测试数 813 已过时：以 pytest --collect-only -q 实数为准"),
    (r"500\+", "旧的宽泛测试数口径已过时：写精确收集数或“全量 pytest”"),
    (r"26\s*项单测|37\s*项", "旧测试数量口径已过时：写全量 pytest 实数"),
    (r"待填", "禁用「待填」占位：未测项写「未测」+原因，或给出实测数字"),
    # 旧全量测试收集数（2026-12-22 口径清账）：统一引用 docs/METRICS.md / data/metrics.json
    (r"\b(?:1560|1595|1639|1650|1685|1744|1768|1769|1770|1780|1803)\b",
     "旧测试收集/通过数已过时：硬数字统一由 scripts/metrics_report.py 生成到 docs/METRICS.md"),
    # 对外语义口径：不写「离家」，统一「离开厨房/无人值守」（旧口令兼容只在代码/输入层提及）
    (r"离家", "对外语义口径用「离开厨房/无人值守」，不写「离家」", True),
    (r"手机上点[「“]我在这里[」”]|手机一键我在这里",
     "把规划中的手机远程确认写成已实现：当前仅设备旁语音/触屏确认，手机确认必须标规划中"),
    # 营养/饮食记忆边界（NUTRITION-MEMORY）：只做粗估与日常参考，不做医疗/精确承诺
    (r"治疗|治愈|根治|疗效", "营养记忆不做疾病治疗/疗效承诺（非医疗建议，特殊人群遵医嘱）", True),
    (r"诊断", "营养记忆不做营养缺乏/疾病诊断（非医疗建议）", True),
    (r"处方", "营养记忆不开营养/减重处方（非医疗建议）", True),
    (r"保证.{0,6}(?:满足|达到|达标|均衡)|保证满足每日营养",
     "营养估算无克重/检测，不得承诺保证满足每日营养", True),
    (r"精确(?:热量|营养|克数|到克)|精准(?:热量|营养)",
     "营养数值是份量粗估（±30%），不得写成精确/精准承诺", True),
    (r"替代(?:医生|药物)|代替(?:医生|药物)|停药",
     "营养记忆不能替代医生/药物或建议停药", True),
    # 2026-12-23 口径收口：仓库已公开；声纹旁证/真声学打断不得写成已落地
    (r"当前 private|投稿提交完成后再设为 public",
     "GitHub 仓库已于 2026-12-23 设为 public：更新为公开发布口径"),
    (r"麦克风声纹旁证|声纹旁证（滋滋",
     "板端音频分类器尚未接入生产巡检：声纹只能写「接口/单测已备，roadmap」"),
    (r"全双工可打断|真声学全双工", "真机声学打断未通过：只能写近端输入路径支持随时打断；内置麦声学路径复测中", True),
    (r"可随时打断", "内置麦声学路径复测中：统一写「近端输入路径支持随时打断；内置麦声学路径复测中」，不写无条件「可随时打断」", False),
    (r"当前 App 未接入|生成中打断当前未接入",
     "barge-in 已接入产品代码（QA USB 路径通过）：更新为当前实现/边界口径"),
]

# 「菜谱规模」数字句：必须等于 kitchen/recipes.json 的真实条数（W2 可复算）
RECIPE_TOTAL_PATTERNS = [
    r"菜谱库[（(]\s*(\d+)\s*道",
    r"菜谱库\s*(\d+)\s*道",
    r"recipes\.json[（(]\s*(\d+)\s*道",
    r"\*\*(\d+)\s*道真实菜谱\*\*",
    r"菜谱模板库[^\n]*?——\s*(\d+)\s*道菜单",
    r"(\d+)\s*道菜单",
    r"\|\s*`kitchen/recipes\.json`\s*\|\s*(\d+)\s*道",
]

# 必含句子：隐私精确口径的骨架（措辞可变，但关键词必须在）
REQUIRED = {
    "docs/PITCH.md": ["出网内容仅限", "非连续录像", "MAP", "结构化事件", "近端输入路径支持随时打断", "内置麦声学路径复测中"],
    "docs/EVAL.md": ["近端输入路径支持随时打断", "内置麦声学路径复测中"],
    "docs/SUBMISSION-CHEATSHEET.md": ["非连续录像", "MAP", "结构化事件"],
    "docs/PROJECT.md": ["MAP", "结构化事件"],
    "README.md": ["PITCH.md", "隐私", "近端输入路径支持随时打断", "内置麦声学路径复测中"],
    "docs/LOCAL-MODEL.md": ["MiniCPM-V", "8.48s", "局域网"],
    "docs/JUDGE-QUICKSTART.md": ["claims_lint", "LOCAL-MODEL.md"],
    "docs/MODEL-CONTRIBUTION.md": ["本地模型", "MAP"],
    "docs/NUTRITION-MEMORY.md": ["粗估", "非医疗", "中国居民膳食指南", "参考摄入"],
    "docs/HARNESS-MEMORY.md": ["粗估", "非医疗", "SHA-256", "observe"],
    "docs/METRICS.md": ["metrics_report.py", "预筛", "粗估", "离开厨房"],
    "docs/FEEDBACK-SPEC.md": ["feedback.py", "audit", "补光灯", "cue"],
    "docs/CONSOLE.md": ["scripts/console.py", "--token", "模拟灶灵"],
}
# 硬数字入口：这几份对外材料必须把测试/实测数字指向 docs/METRICS.md，不手写散落计数
METRICS_REF_FILES = [
    "README.md",
    "docs/SUBMISSION-CHEATSHEET.md",
    "docs/JUDGE-QUICKSTART.md",
    "docs/PROJECT.md",
]


def lint_texts(texts: dict[str, str]) -> dict:
    """纯函数：{相对路径: 文本} -> {ok, violations, checked}。"""
    violations = []
    for rel, text in texts.items():
        for rule in BANNED:
            pattern, why = rule[0], rule[1]
            negatable = len(rule) > 2 and rule[2]
            for m in re.finditer(pattern, text):
                if negatable:
                    # 同一句（到上一个句末/换行）里出现否定词即视为否定语境，
                    # 避免把「不做：…治疗、…诊断、…精确热量」这样的边界声明误报。
                    cut = max(text.rfind(ch, 0, m.start())
                              for ch in ("\n", "。", "！", "？", "；", ";"))
                    prefix = text[cut + 1:m.start()]
                    if any(ch in prefix for ch in ("不", "非", "无", "禁", "勿")):
                        continue
                line = text.count("\n", 0, m.start()) + 1
                violations.append({"file": rel, "line": line,
                                   "kind": "banned", "match": m.group(0),
                                   "why": why})
    for rel in METRICS_REF_FILES:
        text = texts.get(rel)
        if text is not None and "METRICS.md" not in text:
            violations.append({"file": rel, "line": 0, "kind": "missing_claim",
                               "match": "METRICS.md",
                               "why": "对外硬数字需指向 docs/METRICS.md（scripts/metrics_report.py 真源）"})
    for rel, needles in REQUIRED.items():
        text = texts.get(rel)
        if text is None:
            violations.append({"file": rel, "line": 0, "kind": "missing_file",
                               "match": "", "why": "必查口径文件不存在"})
            continue
        for needle in needles:
            if needle not in text:
                violations.append({"file": rel, "line": 0,
                                   "kind": "missing_claim", "match": needle,
                                   "why": f"缺少精确口径关键词「{needle}」"})
    return {"ok": not violations, "violations": violations,
            "checked": sorted(texts)}


def lint_recipe_total(texts: dict[str, str], total: int) -> list[dict]:
    """核对材料里写出的菜谱条数是否等于真实条数。"""
    out = []
    for rel, text in texts.items():
        for i, line in enumerate(text.splitlines(), 1):
            for pattern in RECIPE_TOTAL_PATTERNS:
                for m in re.finditer(pattern, line):
                    if int(m.group(1)) != total:
                        out.append({"file": rel, "line": i, "kind": "stale_number",
                                    "match": m.group(0),
                                    "why": f"菜谱条数写成 {m.group(1)}，实际 {total}"})
    return out


def lint_test_counts(texts: dict[str, str], collected: int) -> list[dict]:
    """对外材料里若写「全量/收集 N 例（或 N passed）」，必须等于 data/metrics.json 的收集数。"""
    out = []
    pats = [
        r"(?:全量|收集)[^\n]{0,14}?(\d{3,6})\s*(?:例|passed)",
        r"(\d{3,6})\s*(?:例|passed)[^\n]{0,12}?(?:全量|收集)",
    ]
    for rel, text in texts.items():
        for i, line in enumerate(text.splitlines(), 1):
            for pat in pats:
                for m in re.finditer(pat, line):
                    try:
                        n = int(m.group(1))
                    except ValueError:
                        continue
                    if n >= 500 and n != collected:
                        out.append({"file": rel, "line": i, "kind": "stale_number",
                                    "match": m.group(0),
                                    "why": f"测试数写成 {n}，metrics.json 收集数为 {collected}；统一引用 docs/METRICS.md"})
    return out


def lint(root: Path | str = ROOT, recipe_total: int | None = None) -> dict:
    root = Path(root)
    texts = {}
    for rel in CLAIM_FILES:
        p = root / rel
        if p.exists():
            texts[rel] = p.read_text(encoding="utf-8")
    res = lint_texts(texts)
    if recipe_total is None:
        rp = root / "kitchen" / "recipes.json"
        if rp.exists():
            try:
                data = json.loads(rp.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data = data.get("recipes")
                recipe_total = len(data) if isinstance(data, list) else None
            except Exception:              # noqa: BLE001
                recipe_total = None
    if recipe_total:
        res["violations"].extend(lint_recipe_total(texts, recipe_total))
        res["recipe_total"] = recipe_total
    mp = root / "data" / "metrics.json"
    if mp.exists():
        try:
            metrics = json.loads(mp.read_text(encoding="utf-8"))
            collected = ((metrics.get("tests") or {}).get("collected")
                         if isinstance(metrics, dict) else None)
            if isinstance(collected, int) and collected > 0:
                res["violations"].extend(lint_test_counts(texts, collected))
                res["tests_collected"] = collected
        except Exception:                  # noqa: BLE001
            pass
    res["ok"] = not res["violations"]
    return res


def main() -> int:
    res = lint(ROOT)
    if "--json" in sys.argv:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"claims_lint: {'PASS' if res['ok'] else 'FAIL'} "
              f"({len(res['checked'])} files, {len(res['violations'])} violations)")
        for v in res["violations"]:
            print(f"  [{v['kind']}] {v['file']}:{v['line']} "
                  f"「{v['match']}」 — {v['why']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())