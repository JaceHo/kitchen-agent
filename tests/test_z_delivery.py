"""第十一轮·交付层 Z1-Z6（2026-12-18）：用例已 300+，本轮测「配置/脚本/文档/真管线」。

Z1 env profile 硬矩阵：state 四键三环境逐字一致、prod 阈值锁=actions 常量、dev 不推送
Z2 deploy_qa.sh dry-run：rc=0、打印 rsync 计划与排除项，绝不真传
Z3 replay CLI：--json 可解析、行数=事件数、断链文件不抛
Z4 smoke_local 真模型冒烟（LIVE：:8081 可达才跑）——dev 端到端最终证据
Z5 fetch_recipes --limit 1 真管线（LIVE）：产出的候选过 validate.check
Z6 README 声明的关键文件真实在位（声明-实现漂移闸）
"""
import importlib.util
import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _llama_live():
    s = socket.socket()
    s.settimeout(1.0)
    try:
        return s.connect_ex(("127.0.0.1", 8081)) == 0
    except OSError:
        return False
    finally:
        s.close()


LIVE = pytest.mark.skipif(not _llama_live(), reason="本地 llama.cpp :8081 不可达")


# ---------- Z1 env profile 硬矩阵 ----------

@pytest.fixture(scope="module")
def profiles():
    return {p: yaml.safe_load((ROOT / "env" / f"{p}.yaml").read_text())
            for p in ("dev", "qa", "prod")}


def test_z1_state_params_identical_across_profiles(profiles):
    keys = {"stove_hot_threshold", "person_grace_sec",
            "away_return_grace_sec", "ack_sec"}
    dev_qa = []
    for p in ("dev", "qa"):
        st = {k: v for k, v in profiles[p]["state"].items() if k in keys}
        dev_qa.append(st)
    prod_lock = {k: v for k, v in profiles["prod"]["lock"]["state"].items()
                 if k in keys}      # prod 的 state 锁在 lock.state 下
    assert dev_qa[0] == dev_qa[1] == prod_lock


def test_z1_prod_thresholds_match_actions(profiles):
    from kitchen import actions
    th = profiles["prod"]["lock"]["thresholds"]
    assert th["high"] == actions.HIGH and th["mid"] == actions.MID


def test_z1_channel_and_isolation(profiles):
    assert profiles["dev"]["notify"]["channel"] == "none"
    assert profiles["dev"]["log"] != profiles["qa"]["log"]     # 证据链隔离
    assert profiles["prod"]["ota"] == "disabled"
    assert profiles["qa"]["device"]["ntp_required"] is True
    assert profiles["qa"]["model"]["api_base"] == "${MAP_API_BASE}"  # 密钥不入库


def test_z1_redline_max_image_side_on_inference_profiles(profiles):
    # prod 不推理（冻结配置），红线管 dev/qa 两个真跑推理的环境
    for p in ("dev", "qa"):
        assert profiles[p]["model"]["max_image_side"] <= 800


# ---------- Z2 deploy_qa.sh dry-run ----------

@pytest.mark.skipif(shutil.which("rsync") is None, reason="无 rsync")
def test_z2_deploy_dry_run_plan_only():
    r = subprocess.run(["bash", "scripts/deploy_qa.sh"], cwd=ROOT,
                       capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "[dry-run]" in out
    assert "rsync -az --delete" in out
    assert "--exclude data" in out and "kitchen-agent" in out
    assert "(APPLY)" not in out                                  # 没带 --apply 就不许真传


# ---------- Z3 replay CLI ----------

def test_z3_replay_cli_json(tmp_path):
    from kitchen.events import Event, append_event
    log = tmp_path / "r.jsonl"
    for i in range(3):
        append_event(log, Event(ts=1000.0 + i, source="vision",
                                position="kitchen", scene="s", hazard=f"h{i}",
                                confidence="高" if i == 0 else "低",
                                score=0.9 if i == 0 else 0.1))
    r = subprocess.run([sys.executable, "-m", "kitchen.replay", str(log),
                        "--json"], cwd=ROOT, capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert len(rows) == 3 and rows[0]["tier"] == "high"
    assert all("planned" in x and "executed" in x for x in rows)


def test_z3_replay_broken_chain_does_not_raise(tmp_path):
    from kitchen.events import Event, append_event
    log = tmp_path / "broken.jsonl"
    for i in range(2):
        append_event(log, Event(ts=1000.0 + i, source="v", position="k",
                                scene="s", hazard=f"h{i}", confidence="低",
                                score=0.1))
    lines = log.read_text().splitlines()
    tampered = json.loads(lines[0])
    tampered["hash"] = "0" * 64                          # 结构合法、链已断
    lines[0] = json.dumps(tampered)
    log.write_text("\n".join(lines) + "\n")
    r = subprocess.run([sys.executable, "-m", "kitchen.replay", str(log),
                        "--json"], cwd=ROOT, capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0                               # 断链照跑不抛
    assert len(json.loads(r.stdout)) == 2                 # 每行都重放


# ---------- Z4 smoke_local 真模型冒烟（LIVE） ----------

@LIVE
def test_z4_smoke_local_real_model():
    img = ROOT / "tests/fixtures/ingredients3.jpg"
    r = subprocess.run([sys.executable, "tests/smoke_local.py", str(img)],
                       cwd=ROOT, capture_output=True, text=True, timeout=180,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                            "KITCHEN_ENV": "dev"})
    assert r.returncode == 0, r.stderr[-500:]
    assert '"scene"' in r.stdout and '"hazards"' in r.stdout


# ---------- Z5 fetch 管线真跑一条（LIVE） ----------

@LIVE
def test_z5_fetch_pipeline_limit1(tmp_path):
    fr = _load("fetch_recipes")
    vr = _load("validate_recipes")
    csv = Path.home() / "cowork/scratch/kitchen-agent/cookery1.csv"
    if not csv.exists():
        pytest.skip("UGC 源 csv 不在本机")
    out = tmp_path / "cand.jsonl"
    r = subprocess.run([sys.executable, "scripts/fetch_recipes.py",
                        "--limit", "1", "--out", str(out)],
                       cwd=ROOT, capture_output=True, text=True, timeout=300,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                            "KITCHEN_ENV": "dev"})
    assert r.returncode == 0, r.stderr[-800:]
    lines = [json.loads(x) for x in out.read_text().splitlines() if x.strip()]
    assert len(lines) >= 1
    for d in lines:
        assert vr.check(d) == "", (d["name"], vr.check(d))
        assert d["needs"]                                # needs 零幻觉非空


# ---------- Z6 README 声明一致性 ----------

def test_z6_readme_declared_paths_exist():
    readme = (ROOT / "README.md").read_text()
    declared = ["kitchen/patrol.py", "kitchen/state.py", "kitchen/events.py",
                "kitchen/briefing.py", "kitchen/camera.py",
                "docs/DEMO-SCRIPT.md", "docs/EVAL.md", "docs/PITCH.md",
                "scripts/fetch_recipes.py"]
    missing = [d for d in declared if d not in readme or not (ROOT / d).exists()]
    assert missing == [], missing
    # 未写进 README 的守门脚本也必须在位（存在性闸）
    for s in ("scripts/validate_recipes.py", "scripts/verify_env.py",
              "scripts/deploy_qa.sh"):
        assert (ROOT / s).exists(), s
