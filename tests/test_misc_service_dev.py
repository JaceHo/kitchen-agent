"""misc_service/dev.sh 统一入口测试（不加载真实模型）。

覆盖：
- dev.sh list / voice 兼容入口（scripts/voice_dev.sh 转发）；
- omni env --json/--shell 与 qa/prod 拒绝；
- omni prepare --check / start 在缺模型时诚实失败、status 未运行时 rc=1。
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEV_SH = ROOT / "misc_service" / "dev.sh"
VOICE_SH = ROOT / "scripts" / "voice_dev.sh"


def _run(args: list[str], *, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["KITCHEN_ENV"] = "dev"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        args, cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=30)


def test_dev_sh_list_and_voice_compat(tmp_path):
    r = _run([str(DEV_SH), "list"])
    assert r.returncode == 0
    assert r.stdout.split() == ["voice", "omni"]

    env = {"KITCHEN_AI_DIR": str(tmp_path)}
    r1 = _run([str(DEV_SH), "voice", "env", "--json"], extra_env=env)
    assert r1.returncode == 0, r1.stderr
    data = json.loads(r1.stdout)
    assert data["env"]["KITCHEN_ENV"] == "dev"
    assert data["state_file"] == str(tmp_path / "run" / "voice-service.json")

    r2 = _run([str(VOICE_SH), "env", "--json"], extra_env=env)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout)["env"] == data["env"]

    r3 = _run([str(VOICE_SH), "env"], extra_env={**env, "KITCHEN_ENV": "qa"})
    assert r3.returncode == 2
    assert "仅支持 dev" in r3.stderr


def test_omni_env_and_dev_only_guard(tmp_path):
    env = {"KITCHEN_AI_DIR": str(tmp_path)}
    r = _run([str(DEV_SH), "omni", "env", "--json"], extra_env=env)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["env"]["KITCHEN_ENV"] == "dev"
    assert data["env"]["KITCHEN_OMNI_DIR"] == str(tmp_path / "minicpm-o-4.5")
    assert data["env"]["KITCHEN_LLAMA_OMNI_DIR"] == str(tmp_path / "llama.cpp-omni")
    assert data["env"]["KITCHEN_OMNI_SERVICE_URL"].startswith("http://127.0.0.1:")
    assert data["state_file"] == str(tmp_path / "run" / "omni-service.json")
    assert data["running"] is False

    r2 = _run([str(DEV_SH), "omni", "env", "--shell"], extra_env=env)
    assert r2.returncode == 0
    assert "export KITCHEN_ENV=dev" in r2.stdout
    assert "export KITCHEN_OMNI_SERVICE_URL=http://127.0.0.1:" in r2.stdout

    for profile in ("qa", "prod"):
        r3 = _run([str(DEV_SH), "omni", "env"],
                  extra_env={**env, "KITCHEN_ENV": profile})
        assert r3.returncode == 2
        assert "仅支持 dev" in r3.stderr


def test_omni_prepare_check_and_start_fail_honestly_when_missing(tmp_path):
    env = {"KITCHEN_AI_DIR": str(tmp_path)}
    r = _run([str(DEV_SH), "omni", "prepare", "--check"], extra_env=env)
    assert r.returncode == 1
    assert "缺少" in r.stderr
    # --check 不得偷偷创建模型文件
    assert not (tmp_path / "minicpm-o-4.5").exists()

    r2 = _run([str(DEV_SH), "omni", "start"], extra_env=env)
    assert r2.returncode == 1
    assert "模型未就绪" in r2.stderr


def test_omni_status_stopped_is_json_rc1(tmp_path):
    r = _run([str(DEV_SH), "omni", "status"],
             extra_env={"KITCHEN_AI_DIR": str(tmp_path)})
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["service"] == "minicpm-o-dev"
    assert data["running"] is False
    assert data["state_file"] == str(tmp_path / "run" / "omni-service.json")