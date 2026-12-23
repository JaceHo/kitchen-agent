"""misc_service/dev.sh 统一入口测试（不加载真实模型）。

覆盖：
- dev.sh list / voice 兼容入口（scripts/voice_dev.sh 转发）；
- omni env --json/--shell 与 qa/prod 拒绝；
- omni prepare --check / start 在缺模型时诚实失败、status 未运行时 rc=1。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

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
    assert r.stdout.split() == ["voice", "omni", "vlm"]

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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_vlm_env_status_and_dev_only_guard(tmp_path):
    port = _free_port()
    env = {"KITCHEN_AI_DIR": str(tmp_path), "KITCHEN_VLM_PORT": str(port)}
    r = _run([str(DEV_SH), "vlm", "env", "--json"], extra_env=env)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["env"]["KITCHEN_ENV"] == "dev"
    assert data["env"]["KITCHEN_VLM_DIR"] == str(tmp_path / "minicpm-v-4.7")
    assert data["env"]["KITCHEN_VLM_PORT"] == str(port)
    assert data["state_file"] == str(tmp_path / "run" / "vlm-service.json")
    assert data["running"] is False

    r2 = _run([str(DEV_SH), "vlm", "env", "--shell"], extra_env=env)
    assert r2.returncode == 0
    assert "export KITCHEN_ENV=dev" in r2.stdout
    assert "export KITCHEN_VLM_MODEL=" in r2.stdout

    r3 = _run([str(DEV_SH), "vlm", "status"], extra_env=env)
    assert r3.returncode == 1
    assert json.loads(r3.stdout)["running"] is False

    for profile in ("qa", "prod"):
        r4 = _run([str(DEV_SH), "vlm", "env"],
                  extra_env={**env, "KITCHEN_ENV": profile})
        assert r4.returncode == 2
        assert "仅支持 dev" in r4.stderr


def test_vlm_prepare_and_start_fail_honestly_when_missing(tmp_path):
    port = _free_port()
    env = {"KITCHEN_AI_DIR": str(tmp_path), "KITCHEN_VLM_PORT": str(port)}
    r = _run([str(DEV_SH), "vlm", "prepare"], extra_env=env)
    assert r.returncode == 1
    assert "缺少模型文件" in r.stderr
    # 不得偷偷创建模型目录/文件
    assert not (tmp_path / "minicpm-v-4.7").exists()

    r2 = _run([str(DEV_SH), "vlm", "start"], extra_env=env)
    assert r2.returncode == 1
    assert "未就绪" in r2.stderr


def test_dev_sh_auto_commands_reject_qa_prod(tmp_path):
    env = {"KITCHEN_AI_DIR": str(tmp_path)}
    cases = [
        ["up"], ["down"], ["run", "vlm", "--", "true"],
        ["test", "-q", "--collect-only"], ["status-all"],
    ]
    for args in cases:
        r = _run([str(DEV_SH), *args],
                 extra_env={**env, "KITCHEN_ENV": "qa"})
        assert r.returncode == 2, (args, r.returncode, r.stderr)
        assert "仅支持 dev" in r.stderr

    r = _run([str(DEV_SH), "run"], extra_env=env)
    assert r.returncode == 2
    assert "--" in r.stderr


def test_dev_sh_up_fails_honestly_when_vlm_missing(tmp_path):
    port = _free_port()
    env = {"KITCHEN_AI_DIR": str(tmp_path), "KITCHEN_VLM_PORT": str(port)}
    r = _run([str(DEV_SH), "up", "vlm"], extra_env=env)
    assert r.returncode == 1
    assert "启动失败" in r.stderr or "启动失败" in r.stdout
    assert not (tmp_path / "minicpm-v-4.7").exists()


def test_lifecycle_acquire_only_starts_missing_and_stops_only_owned(monkeypatch):
    from misc_service import lifecycle

    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.delenv("KITCHEN_DEV_KEEP_SERVICES", raising=False)
    running = {"vlm": True, "voice": False, "omni": False}
    calls = []

    monkeypatch.setattr(lifecycle, "service_running", lambda n: running[n])

    def fake_start(n):
        calls.append(("start", n))
        running[n] = True
        return True

    def fake_stop(n):
        calls.append(("stop", n))
        running[n] = False
        return True

    monkeypatch.setattr(lifecycle, "start_service", fake_start)
    monkeypatch.setattr(lifecycle, "stop_service", fake_stop)

    lease = lifecycle.acquire(["vlm", "voice"])
    assert lease.started == ["voice"]          # vlm 已在运行：复用不接管
    assert calls == [("start", "voice")]
    lease.close()
    assert calls == [("start", "voice"), ("stop", "voice")]
    assert running["vlm"] is True              # 外部服务不会被误停
    lease.close()                               # 幂等
    assert calls == [("start", "voice"), ("stop", "voice")]


def test_lifecycle_acquire_dev_only_and_best_effort(monkeypatch):
    from misc_service import lifecycle

    monkeypatch.setenv("KITCHEN_ENV", "qa")
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.acquire(["vlm"])
    lease = lifecycle.acquire(["vlm"], best_effort=True)
    assert lease.started == []
    lease.close()

    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.setattr(lifecycle, "service_running", lambda n: False)
    monkeypatch.setattr(lifecycle, "start_service", lambda n: False)
    monkeypatch.setattr(lifecycle, "stop_service", lambda n: True)
    lease2 = lifecycle.acquire(["vlm", "voice"], best_effort=True)
    assert lease2.started == []
    lease2.close()
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.acquire(["vlm", "voice"])


def test_lifecycle_run_command_releases_on_success_and_failure(monkeypatch):
    from misc_service import lifecycle

    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.delenv("KITCHEN_DEV_KEEP_SERVICES", raising=False)
    monkeypatch.setattr(lifecycle, "acquire",
                        lambda *a, **k: lifecycle.Lease(["vlm"]))
    stops = []
    monkeypatch.setattr(lifecycle, "stop_service",
                        lambda n: stops.append(n) or True)

    rc = lifecycle.run_command(["vlm"], [sys.executable, "-c", "print('ok')"])
    assert rc == 0 and stops == ["vlm"]
    rc2 = lifecycle.run_command(
        ["vlm"], [sys.executable, "-c", "import sys; sys.exit(7)"])
    assert rc2 == 7 and stops == ["vlm", "vlm"]

    monkeypatch.setattr(lifecycle, "acquire",
                        lambda *a, **k: lifecycle.Lease(["vlm"], keep=True))
    rc3 = lifecycle.run_command(["vlm"], [sys.executable, "-c", "pass"], keep=True)
    assert rc3 == 0 and stops == ["vlm", "vlm"]   # keep=true 不 stop


def test_local_voice_autostart_service_gate(monkeypatch, tmp_path):
    from kitchen import local_voice as lv, settings
    from misc_service import lifecycle

    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.setattr(settings, "profile", lambda: "dev")
    monkeypatch.setattr(lv, "sensevoice_status", lambda cfg=None: (True, "ok"))
    monkeypatch.setattr(lv, "voxcpm2_status", lambda cfg=None: (True, "ok"))
    monkeypatch.setattr(lv, "_service_base", lambda cfg=None: "")
    monkeypatch.setattr(lv, "_AUTO_LEASE", None)
    for key in ("KITCHEN_VOICE_SERVICE_URL", "KITCHEN_DEV_AUTOSTART",
                "KITCHEN_VOICE_AUTOSTART", "KITCHEN_VOICE_IN_SERVICE"):
        monkeypatch.delenv(key, raising=False)

    seen = {}

    def fake_acquire(names, **kwargs):
        seen["names"] = names
        seen["kwargs"] = kwargs
        return lifecycle.Lease([])

    monkeypatch.setattr(lifecycle, "acquire", fake_acquire)
    assert lv._autostart_service_base() == ""
    assert seen["names"] == ["voice"]
    assert seen["kwargs"]["best_effort"] is True

    # 显式关闭自动拉起：不碰 lifecycle
    monkeypatch.setenv("KITCHEN_VOICE_AUTOSTART", "0")
    monkeypatch.setattr(lv, "_AUTO_LEASE", None)

    def boom(*a, **k):
        raise AssertionError("关闭自动拉起后不应调用 lifecycle.acquire")

    monkeypatch.setattr(lifecycle, "acquire", boom)
    assert lv._autostart_service_base() == ""


def test_dev_auto_lifecycle_wired_into_setup_board_and_pytest():
    setup = (ROOT / "scripts" / "dev_setup.sh").read_text(encoding="utf-8")
    assert "misc_service/dev.sh" in setup and " run " in setup
    assert "KITCHEN_DEV_LEASE_ACTIVE" in setup
    run = (ROOT / "scripts" / "board_run.py").read_text(encoding="utf-8")
    assert "lifecycle.acquire" in run and "lease.close()" in run
    assert "KITCHEN_DEV_AUTOSTART" in run
    conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "pytest_configure" in conftest and "pytest_unconfigure" in conftest
    assert "lifecycle.acquire" in conftest and "lease.close()" in conftest
