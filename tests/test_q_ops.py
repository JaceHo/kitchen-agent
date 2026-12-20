"""第十一轮·运维与配置层（2026-12-18）：把「脚本与 profile」也纳入回归，dev mode。

此前所有用例都在 Python API 层；本轮打 CLI 出口、env profile 矩阵与冒烟脚本：
Q1 replay CLI 表格模式：判定→动作对照 + 链状态行
Q2 replay --json 机器出口：纯 JSON、字段齐、planned==executed；断链报 BROKEN@
Q3 env profile 内容矩阵：三环境必填键、prod 锁与 actions 常量一致、引用文件在位
Q4 smoke_local 真链路冒烟（live：:8081 不可达则 SKIP）
Q5 eval_ingredients 模块契约：可导入、main 可调用结构稳定（不真跑模型评测）
Q6 settings.require fail-fast：缺失即 SystemExit 并点名 profile 与 key
"""
import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import HIGH, MID  # noqa: E402
from kitchen.events import Event, append_event  # noqa: E402


def _llama_live() -> bool:
    s = socket.socket()
    s.settimeout(1.0)
    try:
        return s.connect_ex(("127.0.0.1", 8081)) == 0
    except OSError:
        return False
    finally:
        s.close()


LIVE = pytest.mark.skipif(not _llama_live(), reason="本地 llama.cpp :8081 不可达")


@pytest.fixture
def sample_log(tmp_path):
    log = tmp_path / "events.jsonl"
    for i, (score, conf) in enumerate([(0.9, "高"), (0.5, "中"), (0.1, "低")]):
        append_event(log, Event(ts=1700000000.0 + i, source="vision",
                                position="kitchen", scene="k",
                                hazard=f"h{i}", confidence=conf, score=score))
    return log


# ---------- Q1 replay CLI ----------

def test_q1_replay_cli_table(sample_log):
    r = subprocess.run([sys.executable, "-m", "kitchen.replay", str(sample_log)],
                       cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "计划" in out and "实际" in out               # 判定→动作对照
    assert "哈希链 ok" in out and "共 3 条" in out
    assert "[high]" not in out                           # tier 是小写


# ---------- Q2 replay --json ----------

def test_q2_replay_json_machine_contract(sample_log):
    r = subprocess.run([sys.executable, "-m", "kitchen.replay",
                        str(sample_log), "--json"],
                       cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)                          # stdout 保纯 JSON
    assert len(rows) == 3
    assert all({"ts", "source", "position", "hazard", "score", "tier",
                "planned", "executed", "hash"} <= set(row) for row in rows)
    assert all(row["planned"] == row["executed"] for row in rows)
    assert [row["tier"] for row in rows] == ["high", "mid", "low"]


def test_q2_replay_reports_broken_chain(tmp_path):
    log = tmp_path / "broken.jsonl"
    append_event(log, Event(ts=1.0, source="s", position="k", scene="x",
                            hazard="a", confidence="高", score=0.9))
    append_event(log, Event(ts=2.0, source="s", position="k", scene="x",
                            hazard="b", confidence="高", score=0.8))
    # 篡改第 2 条正文（不动 hash）→ 链断在第 2 行
    lines = log.read_text().splitlines()
    d = json.loads(lines[1])
    d["hazard"] = "被改过"
    lines[1] = json.dumps(d, ensure_ascii=False)
    log.write_text("\n".join(lines) + "\n")
    r = subprocess.run([sys.executable, "-m", "kitchen.replay", str(log)],
                       cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert "BROKEN@2" in r.stdout                        # 诚实报断点，不伪造 ok


# ---------- Q3 env profile 矩阵 ----------

def test_q3_profiles_carry_required_keys():
    from kitchen import settings
    dev = settings.load("dev")
    assert dev["profile"] == "dev"
    assert dev["camera"]["frames_dir"] and dev["model"]["model"]
    qa = settings.load("qa")
    assert qa["profile"] == "qa" and qa["device"]["ssh"]
    assert qa["deploy_script"].endswith(".sh") and qa["preflight_doc"].endswith(".md")
    prod = settings.load("prod")
    assert prod["profile"] == "prod"


def test_q3_prod_lock_matches_actions_and_files_exist():
    from kitchen import settings
    prod = settings.load("prod")
    th = prod["lock"]["thresholds"]
    assert th["high"] == HIGH and th["mid"] == MID       # 阈值锁不漂移
    assert prod.get("ota") == "disabled"
    for rel in (prod["demo"]["script"], prod["lock"]["privacy_claims"]):
        assert (ROOT / rel).exists(), rel


# ---------- Q4 smoke_local live ----------

@LIVE
def test_q4_smoke_local_runs_against_live_model():
    img = ROOT / "tests/fixtures/ingredients3.jpg"
    r = subprocess.run([sys.executable, "tests/smoke_local.py", str(img)],
                       cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-500:]
    assert '"scene"' in r.stdout                          # 真模型出结构化判定


# ---------- Q5 eval 模块契约 ----------

def test_q5_eval_module_importable():
    spec = importlib.util.spec_from_file_location(
        "ev", ROOT / "tests/eval_ingredients.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert callable(m.main)                              # main() 是唯一入口，无 argparse
    src = (ROOT / "tests/eval_ingredients.py").read_text()
    assert "docs/EVAL.md" in src or "EVAL.md" in src     # 产物落点不变


# ---------- Q6 require fail-fast ----------

def test_q6_require_missing_raises_with_context(monkeypatch):
    from kitchen import settings
    monkeypatch.delenv("MAP_API_BASE", raising=False)
    with pytest.raises(SystemExit) as ei:
        settings.require("model.api_base", profile_name="qa")
    assert "缺少必填配置" in str(ei.value) and "qa" in str(ei.value)


def test_q6_require_returns_when_present(monkeypatch):
    from kitchen import settings
    monkeypatch.setenv("MAP_MODEL", "m1")
    # dev profile 的 model.model 是字面量，不受环境影响
    v = settings.require("model.model", profile_name="dev")
    assert isinstance(v, str) and v
