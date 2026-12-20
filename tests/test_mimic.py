"""Mimic 完整性回归：models / API / 软件环境（2026-12-18 第二轮刁钻探针）。

三个曾暴露的真缺口：
A. qa/prod profile 未注入端点时静默回落 dev 本地服务 → 现在拒绝冒充；
B. 采集/判定抛异常时 patrol 整轮崩 → 现在降级 unknown 转人工，不阻断；
C. >800px 帧直送模型（红线没被 mimic）→ 现在统一 prepare_frame 压缩。
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import settings  # noqa: E402
from kitchen.camera import frame_max_side, prepare_frame  # noqa: E402
from kitchen.actions import DEFAULT_SINKS  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402


def test_prepare_frame_compresses_oversize(tmp_path):
    src = ROOT / "tests/fixtures/ingredients2.jpg"      # 1200x929
    assert frame_max_side(src) > 800
    out = prepare_frame(str(src), max_side=800, cache_dir=tmp_path)
    assert frame_max_side(out) <= 800
    assert Path(out).read_bytes() != Path(src).read_bytes()


def test_prepare_frame_keeps_small_in_place(tmp_path):
    src = ROOT / "tests/fixtures/ingredients3.jpg"      # 640x376
    out = prepare_frame(str(src), max_side=800, cache_dir=tmp_path)
    assert out == str(src)


def test_prepare_frame_cache_idempotent(tmp_path):
    src = str(ROOT / "tests/fixtures/ingredients1.jpg")  # 772x1024
    a = prepare_frame(src, cache_dir=tmp_path)
    b = prepare_frame(src, cache_dir=tmp_path)
    assert a == b and Path(a).exists()


def test_qa_without_endpoint_refuses_to_masquerade():
    code = (
        "import sys; sys.path.insert(0, '.');"
        "from kitchen import settings;"
        "settings.model_endpoint('http://127.0.0.1:8081/v1')"
    )
    env = dict(os.environ, KITCHEN_ENV="qa", MAP_API_BASE="", PYTHONPATH=str(ROOT))
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert "拒绝用 dev 端点冒充" in (r.stderr + r.stdout)

    env2 = dict(env, MAP_API_BASE="http://map.internal/v1")
    r2 = subprocess.run([sys.executable, "-c",
                         code.replace("settings.model_endpoint('http://127.0.0.1:8081/v1')",
                                      "print(settings.model_endpoint('x'))")],
                        cwd=ROOT, env=env2, capture_output=True, text=True)
    assert r2.returncode == 0 and "map.internal" in r2.stdout


def test_dev_endpoint_fallback_still_works():
    code = ("import sys; sys.path.insert(0, '.');"
            "from kitchen import settings;"
            "print(settings.model_endpoint('http://127.0.0.1:8081/v1'))")
    env = dict(os.environ, KITCHEN_ENV="dev", PYTHONPATH=str(ROOT))
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and "8081" in r.stdout


def _dead(frame):
    raise ConnectionError("simulated API down")


def test_patrol_degrades_on_capture_failure(tmp_path):
    log = tmp_path / "events.jsonl"
    rep = patrol(lambda t: t["id"] + ".jpg", _dead, DEFAULT_SINKS,
                 log_path=str(log), targets=KITCHEN_TARGETS[:1])
    assert rep["points"] == 1
    assert rep["abnormal"] == ["灶台"]
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    ev = __import__("json").loads(lines[0])
    assert "判定失败转人工" in ev["hazard"]
    assert ev["confidence"] == "未知"
    assert ev["verdict"]["_error"].startswith("simulated API down")


def test_dead_endpoint_degrades_not_raises():
    """D3：端点黑洞时视觉调用必须返回「无结果」，不把网络异常穿透给调用方。"""
    from kitchen.cooking import recognize_ingredients
    from kitchen.vision import analyze_image
    img = str(ROOT / "tests/fixtures/ingredients3.jpg")
    r = recognize_ingredients(img, api="http://127.0.0.1:9/v1/chat/completions",
                              timeout=5)
    assert r["ingredients"] == [] and r["notes"] == "解析失败"
    v = analyze_image(img, api="http://127.0.0.1:9/v1/chat/completions", timeout=5)
    assert v["normal"] is False and "判定失败" in v["summary"]
    assert v.get("confidence") == "未知"


def test_summarize_hedges_on_empty_hazard_verdict():
    from kitchen.patrol import summarize
    rep = summarize([{"target_label": "灶台", "normal": False, "hazards": []}])
    assert "判定存疑" in rep


def test_patrol_half_failure_continues_other_targets(tmp_path):
    log = tmp_path / "events.jsonl"
    calls = []

    def flaky(t):
        calls.append(t["id"])
        if t["id"] == "sink":
            raise RuntimeError("camera busy")
        return str(ROOT / "tests/fixtures/ingredients3.jpg")

    rep = patrol(flaky, lambda f: {"normal": True, "hazards": []},
                 DEFAULT_SINKS, log_path=str(log),
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[1]])
    assert rep["points"] == 2
    assert rep["abnormal"] == ["水槽"]
    assert len(log.read_text().splitlines()) == 2


def test_dev_cloud_mimic_switch_via_env():
    """dev 不改仓库即可在 Mac 上切官方 MAP（与 qa 同一套 Bearer/URL 口径）。"""
    code = (
        "import sys; sys.path.insert(0, '.');"
        "from kitchen import settings;"
        "print(settings.model_endpoint('http://127.0.0.1:8081/v1'));"
        "print(settings.get('model.model'));"
        "print(settings.api_headers().get('Authorization'))"
    )
    env = dict(os.environ, KITCHEN_ENV="dev",
               DEV_MODEL_API="https://api.modelbest.cn/v1",
               DEV_MODEL="MiniCPM-V-4.7-1B", MAP_API_KEY="sk-map-test")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "https://api.modelbest.cn/v1"
    assert lines[1] == "MiniCPM-V-4.7-1B"
    assert lines[2] == "Bearer sk-map-test"


def test_prod_is_runnable_with_map_but_refuses_dev_fallback():
    code = ("import sys; sys.path.insert(0, '.');"
            "from kitchen import settings;"
            "print(settings.model_endpoint('http://127.0.0.1:8081/v1'))")
    base = dict(os.environ, KITCHEN_ENV="prod", MAP_API_BASE="", MAP_MODEL="")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=base,
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert "拒绝用 dev 端点冒充" in (r.stderr + r.stdout)

    prod_env = dict(base, MAP_API_BASE="https://api.modelbest.cn/v1",
                    MAP_MODEL="MiniCPM-V-4.7-1B", MAP_API_KEY="sk-prod-test")
    r2 = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=prod_env,
                        capture_output=True, text=True)
    assert r2.returncode == 0 and "api.modelbest.cn/v1" in r2.stdout


def test_prod_config_declares_map_model_and_redline():
    prod = settings.load("prod")
    assert prod["model"]["api_base"] == "${MAP_API_BASE}"
    assert prod["model"]["max_image_side"] <= 800
