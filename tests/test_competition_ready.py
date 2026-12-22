"""竞赛损失点闭环测试（2026-12-20）：F1–F6 初审硬闸 / W1–W6 终评胜负手。

对应 docs/COMPETITION-LOSS-AUDIT-2026-12-20.md 与 docs/REVIEW-PACKET.md：
  C1 黄金路径：推荐→防抖/否定/计时→离家 danger 真动作→断网 unknown→折返 safe→简报→链
  C2 口径守卫 claims_lint：现行文档 0 违规；合成夸大/缺句/旧数字必被抓住
  C3 board_preflight：解析与阈值函数；dev-host 实跑 0 FAIL（板专属项 SKIP）
  C4 review_packet：dev 硬闸 0 FAIL、PENDING 如实列出；--strict 把 PENDING 判失败
  C5 文档引用新闸门 + 评审证据包字段（F1–F6 / W1–W6）
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


golden = _load("golden_path_demo_mod", "scripts/golden_path_demo.py")
claims = _load("claims_lint_mod", "scripts/claims_lint.py")
board = _load("board_preflight_mod", "scripts/board_preflight.py")
review = _load("review_packet_mod", "scripts/review_packet.py")


# ---------- C1 黄金路径 ----------

def test_c1_golden_path_end_to_end_evidence(tmp_path):
    g1 = tmp_path / "g1.jsonl"
    r = golden.run(g1, tmp_path / "g1.json")
    assert r["chain"] == {"ok": True, "count": 9, "broken_at": None}
    c = r["cook"]
    assert c["dish"] == "西红柿炒鸡蛋"
    assert c["inventory"] == ["西红柿", "鸡蛋", "土豆"]
    assert c["servings"] == 2 and c["steps_total"] == 4 and c["completed"]
    assert c["debounce_deduped"] and c["negated_ok"]
    assert c["timers_total"] >= 1 and c["timers_fired"] == c["timers_total"]
    assert c["tick_idempotent"] and c["saving_note"]
    # 离家灶热：danger 且真实执行了 high 档动作
    assert r["away"]["risk"] == "danger"
    assert {"push", "voice_callout", "screen_alert"} <= set(r["away"]["actions"])
    assert r["away"]["push_calls"] >= 1 and r["away"]["voice_calls"] >= 1
    # 断网：unknown 转人工，不伪造 safe
    assert r["failure"]["risk"] == "unknown"
    fe = r["failure"]["event"]
    assert fe and "判定失败转人工" in fe["hazard"]
    assert fe["confidence"] == "未知"
    assert fe["actions"] == ["screen_alert", "manual_confirm"]
    # 折返：恢复 safe + 不再重复推送 + 链上有「风险解除」
    assert r["return"]["risk"] == "safe" and r["return"]["push_calls"] == 0
    assert any("风险解除" in e["hazard"] for e in r["events"])
    # 简报覆盖真实事件数
    assert r["briefing"]["total"] == 9 and r["briefing"]["high"] == 2
    assert "明火离人" in r["briefing"]["voice"]
    # 事件行带实际执行动作（F1 可回放）
    push_rows = [e for e in r["events"] if "push" in e["actions"]]
    assert push_rows, "没有任何事件记录 push 实际执行"
    # 第二次运行结构一致（日志重置，不翻倍）
    r2 = golden.run(tmp_path / "g2.jsonl")
    strip = lambda evs: [{k: v for k, v in e.items() if k != "hash8"} for e in evs]
    assert strip(r["events"]) == strip(r2["events"])


def test_c1_golden_path_cli_rc0(tmp_path):
    log, out = tmp_path / "cli.jsonl", tmp_path / "cli.json"
    p = subprocess.run([sys.executable, "scripts/golden_path_demo.py",
                        "--log", str(log), "--json", str(out)],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "GOLDEN_PATH: PASS" in p.stdout
    assert json.loads(out.read_text(encoding="utf-8"))["chain"]["ok"] is True


# ---------- C2 口径守卫 ----------

def _valid_claims_texts() -> dict:
    return {
        "README.md": "隐私口径以 docs/PITCH.md 为准；硬数字见 docs/METRICS.md。",
        "docs/PITCH.md": ("出网内容仅限：① 推理帧 ② 结构化事件；经 MAP 推理；"
                          "不靠 7×24 连续录像换安全；非连续录像。"),
        "docs/SUBMISSION-CHEATSHEET.md": "仅推理帧走 MAP；出网含结构化事件；非连续录像；数字见 docs/METRICS.md。",
        "docs/PROJECT.md": "判定本地闭环；推理帧经 MAP；出网只有结构化事件；质量数字见 docs/METRICS.md。",
        "docs/LOCAL-MODEL.md": "局域网本地 MiniCPM-V 实测 8.48s。",
        "docs/JUDGE-QUICKSTART.md": "运行 claims_lint；细节见 LOCAL-MODEL.md；数字见 docs/METRICS.md。",
        "docs/MODEL-CONTRIBUTION.md": "本地模型与 MAP 分工；本地模型贡献有证据。",
        "docs/NUTRITION-MEMORY.md": (
            "参考《中国居民膳食指南（2022）》与参考摄入；所有数值是份量粗估（±30%），"
            "非医疗建议；不做治疗、诊断、处方、精确热量承诺。"),
        "docs/HARNESS-MEMORY.md": (
            "统一 Harness 走 observe→decide→act→verify→remember；"
            "经验摘要 SHA-256 哈希链；营养份量粗估（±30%），非医疗建议。"),
        "docs/METRICS.md": "由 scripts/metrics_report.py 生成；预筛节省率；粗估；离开厨房。",
        "docs/FEEDBACK-SPEC.md": "feedback.py 统一 cue；写入 audit；补光灯脉冲。",
        "docs/CONSOLE.md": "scripts/console.py 启动；--token 校验；模拟灶灵不写真实审计。",
        "docs/BRAND-2026-12-22.md": "灶灵 ZaoLing 品牌主张。",
    }


def test_c2_claims_lint_repo_is_clean():
    res = claims.lint(ROOT)
    assert res["ok"] is True, res["violations"]
    assert len(res["checked"]) >= 9
    actual_total = len(json.loads((ROOT / "kitchen" / "recipes.json").read_text(encoding="utf-8"))["recipes"])
    assert res.get("recipe_total") == actual_total == 163


def test_c2_claims_lint_catches_banned_overclaim():
    texts = _valid_claims_texts()
    texts["docs/PITCH.md"] += "\n我们做到零误报，画面绝不出家门。"
    res = claims.lint_texts(texts)
    assert res["ok"] is False
    kinds = {v["kind"] for v in res["violations"]}
    assert kinds == {"banned"}
    assert any("零误报" in v["match"] for v in res["violations"])
    assert any("绝不出家门" in v["match"] for v in res["violations"])


def test_c2_claims_lint_requires_exact_privacy_wording():
    texts = _valid_claims_texts()
    texts["docs/PITCH.md"] = "出网内容仅限：推理帧；MAP 推理。"
    res = claims.lint_texts(texts)
    assert res["ok"] is False
    missing = {v["match"] for v in res["violations"] if v["kind"] == "missing_claim"}
    assert "非连续录像" in missing and "结构化事件" in missing


def test_c2_claims_lint_catches_stale_recipe_count():
    texts = _valid_claims_texts()
    texts["README.md"] += "\n本地菜谱库（82 道：历史数）。"
    res = claims.lint_texts(texts)
    assert res["ok"] is True                      # 纯文本 lint 不知道真实条数
    bad = claims.lint_recipe_total(texts, 158)
    assert len(bad) == 1 and bad[0]["kind"] == "stale_number"
    assert "82" in bad[0]["match"]
    # 正确数字不违规
    texts["README.md"] = "隐私口径以 docs/PITCH.md 为准；本地菜谱库（158 道：当前数）。"
    assert claims.lint_recipe_total(texts, 158) == []


def test_c2_claims_lint_accepts_negated_continuous_recording():
    texts = _valid_claims_texts()
    res = claims.lint_texts(texts)
    assert res["ok"] is True, res["violations"]
    texts["docs/PITCH.md"] += "\n我们做 7×24 连续录像。"
    assert claims.lint_texts(texts)["ok"] is False


def test_c2_claims_lint_blocks_medical_and_exact_nutrition_claims():
    texts = _valid_claims_texts()
    texts["docs/NUTRITION-MEMORY.md"] += "\n本系统可以治疗慢病并保证满足每日营养，精确热量到克。"
    res = claims.lint_texts(texts)
    assert res["ok"] is False
    matches = " ".join(v["match"] for v in res["violations"] if v["kind"] == "banned")
    assert "治疗" in matches and "保证满足" in matches and "精确热量" in matches
    # 同一句里的否定边界声明（不做…）不误报
    texts = _valid_claims_texts()
    res = claims.lint_texts(texts)
    assert res["ok"] is True, res["violations"]


# ---------- C3 board_preflight ----------

def test_c3_board_preflight_parsers_and_thresholds():
    mi = ("MemTotal:       1024000 kB\nMemFree:  100000 kB\n"
          "MemAvailable:   204800 kB\nBuffers: 1000 kB\n")
    parsed = board.parse_meminfo(mi)
    assert parsed["total_mb"] == 1000.0 and parsed["avail_mb"] == 200.0
    assert board.classify_memory(200)[0] == "PASS"
    assert board.classify_memory(120)[0] == "WARN"
    assert board.classify_memory(50)[0] == "FAIL"
    assert board.classify_memory(None)[0] == "SKIP"
    assert board.classify_disk(120)[0] == "PASS"
    assert board.classify_disk(70)[0] == "WARN"
    assert board.classify_disk(10)[0] == "FAIL"
    assert board.classify_skew(4)[0] == "PASS"
    assert board.classify_skew(20)[0] == "WARN"
    assert board.classify_skew(90)[0] == "FAIL"


def test_c3_board_preflight_devhost_runs_clean(tmp_path):
    out = tmp_path / "be.json"
    p = subprocess.run([sys.executable, "scripts/board_preflight.py",
                        "--output", str(out)],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["hostkind"] == "dev-host" and rep["ok"] is True
    assert rep["counts"]["FAIL"] == 0
    ids = {c["id"] for c in rep["checks"]}
    assert {"host", "python", "memory", "disk", "busy_lock", "clock",
            "map_auth", "runtime"} <= ids
    by_id = {c["id"]: c for c in rep["checks"]}
    # Mac 上板专属项必须如实 SKIP，不能假 PASS
    assert by_id["busy_lock"]["status"] == "SKIP"
    assert by_id["runtime"]["status"] == "SKIP"
    assert "dev-host" in by_id["host"]["detail"]


# ---------- C4 review_packet ----------

def test_c4_review_packet_dev_gate_and_strict(tmp_path):
    out = tmp_path / "RP.md"
    res = review.generate(root=ROOT, out=out, live=False, strict=False,
                          log_path=tmp_path / "g.jsonl")
    assert res["fail"] == [], res["fail"]
    assert res["ok"] is True
    assert res["tests"] and res["tests"] >= 500
    assert res["coverage"]["pass"] is True
    assert res["claims"]["ok"] is True
    pending = " ".join(res["pending"])
    # 板端证据已在松果CAM 上采集（data/board_evidence.json + data/map_latency.json），
    # 这两项不应再留在 PENDING；只剩 EVAL 待填与演示视频。
    assert "板端 preflight" not in pending
    assert "板上延迟" not in pending
    assert "演示视频" in pending
    assert "待填" not in pending      # EVAL 已把未测项改为明示原因，不再留占位
    md = out.read_text(encoding="utf-8")
    for needle in ("F1 模型判定驱动动作", "F5 必交材料清单", "W2 可复算数字",
                   "W5 隐私一处不漏", "PENDING", "复现命令"):
        assert needle in md, needle

    out2 = tmp_path / "RP-strict.md"
    res2 = review.generate(root=ROOT, out=out2, live=False, strict=True,
                           log_path=tmp_path / "g2.jsonl",
                           test_count=res["tests"])
    assert res2["ok"] is False
    assert any(x.startswith("[strict]") for x in res2["fail"])


def test_c4_review_packet_renders_live_numbers(tmp_path):
    res = review.generate(root=ROOT, out=tmp_path / "RP.md", live=False,
                          log_path=tmp_path / "g.jsonl")
    res["live"] = {
        "hostkind": "dev-host", "model": "MiniCPM-V-4.7-1B",
        "api": "https://api.modelbest.cn/v1", "success": 3, "total": 3,
        "p50_sec": 1.2, "max_sec": 2.0,
        "rows": [{"image": "ingredients1.jpg", "got": ["西红柿", "鸡蛋"],
                  "coverage": 1.0, "sec": 1.2}],
    }
    md = review.render_packet(res)
    assert "非板端" in md
    assert "| ingredients1.jpg | 西红柿、鸡蛋 | 1.0 | 1.2s |" in md


# ---------- C5 文档引用与 REQUIRED 清单 ----------

def test_c5_docs_reference_new_loss_gates():
    read = lambda rel: (ROOT / rel).read_text(encoding="utf-8")
    assert "board_preflight.py" in read("docs/DEPLOY.md")
    assert "review_packet.py" in read("docs/EVAL.md")
    assert "claims_lint.py" in read("README.md")
    assert "golden_path_demo.py" in read("README.md")
    assert "review_packet.py --live --strict" in read("docs/SUBMISSION-CHEATSHEET.md")
    assert (ROOT / "docs" / "REVIEW-PACKET.md").exists()
    assert all((ROOT / rel).exists() for rel in review.REQUIRED_FILES)