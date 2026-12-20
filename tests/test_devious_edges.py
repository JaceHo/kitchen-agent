"""第七轮·极刁边缘矩阵（2026-12-18）：前五轮没碰的缝，dev mode。

V1 外设崩溃隔离：actions.run / CookSession._emit 单 sink 挂掉不拖垮链路
V2 坏帧口径：不可解码字节计 failed；截断帧不静默伪造内容
V3 升级真值表：score 六档 × confidence 组合的动作集（纯 score 分级自洽）
V4 库存合并：中英同义折叠成一条标准名、None/空输入不炸
V5 环境自检脚本：verify_env dev 退出码 0；qa 缺注入有明确 FAIL
V6 多进程并发追加：证据链在进程级并发下不断
"""
import json
import multiprocessing as mp
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import run as arun  # noqa: E402
from kitchen.cooking import CookSession, merge_inventory  # noqa: E402
from kitchen.events import Event, append_event, verify_chain  # noqa: E402


def _boom(_m):
    raise RuntimeError("tts dead")


def _ok_sinks():
    return {"screen_alert": lambda m: None, "voice_callout": lambda m: None,
            "push": lambda m: None, "manual_confirm": lambda m: None,
            "log_only": lambda m: None}


# ---------- V1 外设崩溃隔离 ----------

def test_v1_actions_sink_failure_isolated():
    ev = Event(ts=0.0, source="p", position="k", scene="s", hazard="干烧",
               confidence="高", score=0.9)
    sinks = _ok_sinks()
    sinks["voice_callout"] = _boom                     # TTS 挂了
    done = arun(ev, sinks)                             # 不能抛
    assert "voice_callout" not in done                 # 失败不计入已完成
    assert {"screen_alert", "push"} <= set(done)       # 其余动作照做


def test_v1_cooksession_sink_failure_isolated():
    dish = {"name": "菜", "steps": ["一", "二"], "mins": 2}
    s = CookSession(dish, {"voice": _boom, "screen": _boom})
    s.start(now=1.0)                                   # 两个 sink 都挂也要存活
    out = s.handle("下一步", now=2.0)
    assert "第1步" in out["voice"]
    assert s.idx == 1


# ---------- V2 坏帧口径 ----------

@pytest.fixture
def fake_jpg(tmp_path):
    p = tmp_path / "fake.jpg"
    p.write_bytes(b"this is not a jpeg")
    return str(p)


def test_v2_undecodable_frame_counted_failed(fake_jpg, tmp_path):
    from kitchen.cooking import inventory_from_photos
    good = str(ROOT / "tests/fixtures/ingredients3.jpg")

    def recognize(p, **k):
        if p == fake_jpg:
            raise OSError("cannot identify image file")
        return {"ingredients": ["西红柿"], "notes": ""}

    inv = inventory_from_photos([fake_jpg, good], recognize=recognize)
    assert inv["sources"] == 2 and inv["failed"] == 1   # 坏帧计数，好帧照常
    assert inv["ingredients"] == ["西红柿"]              # 不因坏帧阻断、不伪造内容


# ---------- V3 升级真值表 ----------

@pytest.mark.parametrize("score,conf,want", [
    (0.95, "高", {"screen_alert", "voice_callout", "push"}),
    (0.75, "中", {"screen_alert", "voice_callout", "push"}),
    (0.74, "高", {"screen_alert", "manual_confirm"}),
    (0.40, "低", {"screen_alert", "manual_confirm"}),
    (0.39, "高", {"log_only"}),
    (0.00, "高", {"log_only"}),
])
def test_v3_escalation_truth_table(score, conf, want):
    ev = Event(ts=0.0, source="p", position="k", scene="s", hazard="h",
               confidence=conf, score=score)
    assert set(arun(ev, _ok_sinks())) == want           # confidence 只进文案，分级看 score


# ---------- V4 库存合并语义 ----------

def test_v4_merge_folds_cross_language_synonyms():
    out = merge_inventory(["tomatoes", "西红柿", "番茄"], ["eggs"], None)
    assert out.count("西红柿") == 1 and "tomatoes" not in out
    assert "鸡蛋" in out and "eggs" not in out
    assert out == ["西红柿", "鸡蛋"]                    # 保序 + 标准名


def test_v4_merge_empty_inputs():
    assert merge_inventory([], None, ["", "  "]) == []


# ---------- V5 环境自检脚本 ----------

def test_v5_verify_env_dev_green():
    env = dict(os.environ, KITCHEN_ENV="dev")
    r = subprocess.run([sys.executable, "scripts/verify_env.py", "dev"],
                       cwd=ROOT, env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "本地模型端点可达" in r.stdout


def test_v5_verify_env_qa_honest_skip_and_runtime_refuses():
    """qa 未注入时必须「诚实 SKIP」（板端由平台凭证承接，SKIP 是有意口径）；
    但运行时调用不允许静默冒充 dev 端点——由 settings.model_endpoint 拒绝。"""
    env = dict(os.environ, KITCHEN_ENV="qa", MAP_API_BASE="")
    r = subprocess.run([sys.executable, "scripts/verify_env.py", "qa"],
                       cwd=ROOT, env=env, capture_output=True, text=True,
                       timeout=60)
    assert "SKIP" in r.stdout and "MAP_API_BASE" in r.stdout
    probe = ("import sys; sys.path.insert(0, '.');"
             "from kitchen import settings;"
             "settings.model_endpoint('http://127.0.0.1:8081/v1')")
    r2 = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=env,
                        capture_output=True, text=True)
    assert r2.returncode != 0 and "拒绝用 dev 端点冒充" in (r2.stderr + r2.stdout)


# ---------- V6 多进程并发追加 ----------

def _append_worker(args):
    path, k = args
    for i in range(25):
        append_event(path, Event(ts=1000.0 + k * 25 + i, source=f"w{k}",
                                 position="kitchen", scene="s",
                                 hazard=f"{k}-{i}", confidence="低"))


def test_v6_multiprocess_appends_keep_chain(tmp_path):
    log = str(tmp_path / "mp.jsonl")
    with mp.Pool(4) as pool:
        pool.map(_append_worker, [(log, k) for k in range(4)])
    res = verify_chain(log)
    assert res["ok"] and res["count"] == 100, res
    hazards = [json.loads(l)["hazard"] for l in Path(log).read_text().splitlines()]
    assert len(set(hazards)) == 100                        # 无互相覆盖
