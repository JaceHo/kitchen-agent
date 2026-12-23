"""dev 模式第九轮 · 六个新角度（2026-12-20，Mac mini mimic）。

前两轮已覆盖「误报/输入边界/并发/恢复」与「巡检口径/口语否定/单值输入/脏字段/
推送账/密钥边界」；本轮专门打生产链路的用户时序与数据治理：
  V1 自检诚实性     dev 自检「8081 有 200」≠「跑的是对模型」；secrets_required 真检查
  V2 告警分级脏分   JSON true/false 与 ±Inf 评分不能把损坏日志伪装成高置信告警
  V3 降本账不变量   analyzed=-5 不能算出「省了 150% 调用」；脏计数保守归零
  V4 空巡检不报平安 targets=[] / summarize([]) 不能偷偷抓默认三点还报「一切正常」
  V5 一桌两菜并行   两道菜同时开火：计时/防抖/快照恢复/完成互不串味（厨房时序）
  V6 候选字段漂移   UGC 候选 needs/steps/tags 为整数/字典/字符串：拒收而非打崩合入门
"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen.actions import ACTIONS, run as arun, tier_of  # noqa: E402
from kitchen.cooking import CookSession  # noqa: E402
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol, summarize  # noqa: E402
from kitchen.prefilter import call_budget  # noqa: E402
from kitchen.replay import replay  # noqa: E402


def _load_script(name: str):
    import importlib.util
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ══════════════════════════════════════════════════════════════════════
# V1 · dev 自检诚实性：模型身份、profile 归一、secrets_required
# ══════════════════════════════════════════════════════════════════════

def _models_server(payload: bytes, status: int = 200):
    seen = {"path": None, "auth": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, seen


def _run_verify(env_extra: dict[str, str], *args: str):
    import subprocess
    env = dict(os.environ, **env_extra)
    return subprocess.run(
        [sys.executable, "scripts/verify_env.py", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def test_v1_dev_verify_accepts_llama_cpp_full_path_model_id():
    """llama.cpp 1.2.0 /v1/models 返回模型绝对路径：basename 匹配即 PASS。"""
    payload = json.dumps({"data": [{
        "id": "/Users/jace/code/ai/minicpm-v-4.7/models/MiniCPM-V-4_7-1B-Q4_K_M.gguf",
    }]}).encode()
    srv, port, seen = _models_server(payload)
    try:
        r = _run_verify({
            "KITCHEN_ENV": "dev",
            "KITCHEN_DEV_MIMIC": "0",
            "DEV_MODEL_API": f"http://127.0.0.1:{port}/v1",
            "DEV_MODEL": "MiniCPM-V-4_7-1B-Q4_K_M.gguf",
        }, "dev")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "PASS [dev] 模型身份匹配" in r.stdout
        assert seen["path"] == "/v1/models"
    finally:
        srv.shutdown()
        srv.server_close()


def test_v1_dev_verify_rejects_wrong_model_identity():
    """8081 返回 200 但跑的是别的模型：不能假绿说 dev 就绪。"""
    payload = json.dumps({"data": [{"id": "SomeOtherModel-Q4.gguf"}]}).encode()
    srv, port, seen = _models_server(payload)
    try:
        r = _run_verify({
            "KITCHEN_ENV": "dev",
            "DEV_MODEL_API": f"http://127.0.0.1:{port}/v1",
            "DEV_MODEL": "MiniCPM-V-4_7-1B-Q4_K_M.gguf",
        }, "dev")
        assert r.returncode == 1, r.stdout + r.stderr
        assert "PASS [dev] 本地模型端点可达" in r.stdout
        assert "FAIL [dev] 模型身份匹配" in r.stdout
        assert "MiniCPM-V-4_7-1B-Q4_K_M.gguf" in r.stdout
        assert seen["path"] == "/v1/models"
        assert seen["auth"] is None or "Bearer" not in seen["auth"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_v1_dev_verify_malformed_models_body_is_not_reachable():
    """/{models} 返回 200 但 JSON 坏掉/缺 data 列表：不算「端点可达」。"""
    for payload in (b"not-json", json.dumps({"models": []}).encode(),
                    json.dumps({"data": "oops"}).encode()):
        srv, port, _ = _models_server(payload)
        try:
            r = _run_verify({
                "KITCHEN_ENV": "dev",
                "DEV_MODEL_API": f"http://127.0.0.1:{port}/v1",
                "DEV_MODEL": "MiniCPM-V-4_7-1B-Q4_K_M.gguf",
            }, "dev")
            assert "FAIL [dev] 本地模型端点可达" in r.stdout, r.stdout
            assert "PASS [dev] 模型身份匹配" not in r.stdout
            assert r.returncode == 1
        finally:
            srv.shutdown()
            srv.server_close()


def test_v1_verify_list_normalizes_kitchen_env_and_rejects_invalid():
    """KITCHEN_ENV=' DEV ' 归一输出 dev；非法值不应被 list 原样冒充。"""
    r = _run_verify({"KITCHEN_ENV": " DEV "}, "list")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["current"] == "dev"

    r2 = _run_verify({"KITCHEN_ENV": "staging"}, "list")
    assert r2.returncode != 0
    assert "staging" not in r2.stdout and "current" not in r2.stdout


def test_v1_secrets_required_actually_checked_and_never_echoed():
    """qa 的 secrets_required 含飞书机器人凭据：缺=SKIP，有=PASS且不回显。"""
    clean = {"KITCHEN_ENV": "qa", "MAP_API_BASE": "", "MAP_MODEL": "",
             "MAP_API_KEY": "", "FEISHU_APP_ID": "", "FEISHU_APP_SECRET": "",
             "FEISHU_OPEN_ID": "", "MODELBEST_API_KEY": ""}
    r = _run_verify(clean, "qa")
    out = r.stdout + r.stderr
    assert "SKIP [qa] 环境变量 MAP_API_KEY" in out
    assert "SKIP [qa] 环境变量 FEISHU_APP_ID" in out
    assert "SKIP [qa] 环境变量 FEISHU_APP_SECRET" in out
    assert "SKIP [qa] 环境变量 FEISHU_OPEN_ID" in out

    secret_key = "sk-very-secret-v1-test"
    secret_feishu = "fs-very-secret-v1-test"
    r2 = _run_verify({**clean, "MAP_API_KEY": secret_key,
                      "FEISHU_APP_ID": "cli_test", "FEISHU_APP_SECRET": secret_feishu,
                      "FEISHU_OPEN_ID": "ou_test"}, "qa")
    out2 = r2.stdout + r2.stderr
    assert "PASS [qa] 环境变量 MAP_API_KEY" in out2
    assert "PASS [qa] 环境变量 FEISHU_APP_SECRET" in out2
    assert secret_key not in out2 and secret_feishu not in out2


# ══════════════════════════════════════════════════════════════════════
# V2 · 告警分级脏分：true / Inf 不能冒充高置信
# ══════════════════════════════════════════════════════════════════════

def test_v2_tier_of_bool_and_inf_are_low():
    for dirty in (True, False, float("inf"), float("-inf")):
        assert tier_of(dirty) == "low", (dirty, tier_of(dirty))
    # 正常边界不受影响
    assert tier_of(0.9) == "high"
    assert tier_of("0.8") == "high"
    assert tier_of(0.5) == "mid"
    assert tier_of(0.1) == "low"
    assert tier_of(None) == "low"


def test_v2_dirty_score_event_not_treated_as_high_in_actions_and_replay(tmp_path):
    ev = Event(ts=1000.0, source="patrol", position="kitchen", scene="灶台",
               hazard="模型吐了 true 分数", confidence="高", score=True)
    calls = {k: [] for k in ACTIONS["high"] + ACTIONS["mid"] + ACTIONS["low"]}
    sinks = {k: (lambda m, k=k: calls[k].append(m)) for k in calls}
    done = arun(ev, sinks)
    assert done == ["log_only"], done
    assert not calls["screen_alert"] and not calls["voice_callout"] and not calls["push"]

    log = tmp_path / "v2.jsonl"
    append_event(str(log), ev)
    rows = replay(log, sinks={}, verbose=False)
    assert rows and rows[0]["tier"] == "low"
    assert rows[0]["planned"] == ["log_only"]
    assert rows[0]["executed"] == []


# ══════════════════════════════════════════════════════════════════════
# V3 · 降本账不变量：脏计数绝不吹省
# ══════════════════════════════════════════════════════════════════════

def test_v3_call_budget_normal_and_dirty_counters_conservative():
    assert call_budget(720, 65) == {"total": 720, "analyzed": 65,
                                    "skipped": 655, "save_pct": 91.0}
    # 旧实现 analyzed=-5 → skipped=15, save_pct=150.0（假省调用）
    assert call_budget(10, -5) == {"total": 10, "analyzed": 10,
                                   "skipped": 0, "save_pct": 0.0}
    assert call_budget(10, 15) == {"total": 10, "analyzed": 10,
                                   "skipped": 0, "save_pct": 0.0}
    assert call_budget("10", "4") == {"total": 10, "analyzed": 4,
                                      "skipped": 6, "save_pct": 60.0}
    assert call_budget(10, "bad")["save_pct"] == 0.0
    assert call_budget(-5, 2) == {"total": 0, "analyzed": 0,
                                  "skipped": 0, "save_pct": 0.0}
    assert call_budget(True, 1)["total"] == 0
    assert call_budget(10, True)["save_pct"] == 0.0


def test_v3_call_budget_invariants_hold_for_dirty_matrix():
    dirty = [None, True, False, -1, -999, 0, 1, 10, 15, 720,
             "bad", "10", "4", 4.7, float("nan"), float("inf"), float("-inf")]
    for total in dirty:
        for analyzed in dirty:
            b = call_budget(total, analyzed)
            assert set(b) == {"total", "analyzed", "skipped", "save_pct"}
            assert all(isinstance(b[k], int) for k in ("total", "analyzed", "skipped"))
            assert b["total"] >= 0 and b["analyzed"] >= 0 and b["skipped"] >= 0
            assert b["analyzed"] + b["skipped"] == b["total"]
            assert 0.0 <= b["save_pct"] <= 100.0, (total, analyzed, b)


# ══════════════════════════════════════════════════════════════════════
# V4 · 空巡检不报平安
# ══════════════════════════════════════════════════════════════════════

def test_v4_empty_targets_do_not_capture_default_cameras_or_claim_normal(tmp_path):
    calls = []
    log = tmp_path / "v4.jsonl"
    rep = patrol(lambda t: calls.append(t) or "frame",
                 lambda f: {"normal": True, "hazards": [], "appliances": []},
                 {}, log_path=str(log), targets=[])
    assert calls == []                       # 不再偷偷抓默认三点
    assert rep["points"] == 0 and rep["detail"] == [] and rep["abnormal"] == []
    assert rep["risk"] == "unknown"
    assert "一切正常" not in rep["summary"] and "正常" not in rep["summary"]
    assert "未产生结论" in rep["summary"]
    assert not log.exists()
    assert verify_chain(log)["ok"] is True    # 空/不存在日志链仍诚实


def test_v4_default_targets_unchanged_and_zero_verdict_summary_not_normal():
    calls = []
    rep = patrol(lambda t: calls.append(t["id"]) or "frame",
                 lambda f: {"normal": True, "hazards": [], "appliances": []}, {})
    assert calls == [t["id"] for t in KITCHEN_TARGETS]
    assert rep["points"] == 3 and "一切正常" in rep["summary"]

    s = summarize([])
    assert "一切正常" not in s and "未产生结论" in s
    assert "一切正常" in summarize([{"normal": True, "hazards": []}])


# ══════════════════════════════════════════════════════════════════════
# V5 · 一桌两菜并行：厨房时序 + 共享语音 + 快照恢复隔离
# ══════════════════════════════════════════════════════════════════════

def _dual_dishes():
    dish_a = {"name": "番茄炒蛋", "mins": 10,
              "steps": ["番茄切块", "鸡蛋打散", "下锅翻炒", "调味出锅"],
              "timers": [{"at": 1, "sec": 5, "say": "给番茄翻个面"}]}
    dish_b = {"name": "冬瓜排骨汤", "mins": 40,
              "steps": ["排骨焯水", "下冬瓜块", "小火慢炖"],
              "timers": [{"at": 2, "sec": 5, "say": "给汤加盐"}]}
    return dish_a, dish_b


def test_v5_two_dishes_share_sinks_but_timers_and_progress_are_isolated():
    dish_a, dish_b = _dual_dishes()
    voice, screen = [], []
    sinks = {"voice": voice.append, "screen": screen.append}
    a, b = CookSession(dish_a, sinks), CookSession(dish_b, sinks)

    a.start(now=1000.0)
    b.start(now=1000.0)
    a.next(now=1000.0)               # A 第1步挂 5s 计时（1005 到点）
    b.next(now=1000.0)               # B 第1步无计时
    b.next(now=1001.0)               # B 第2步挂 5s 计时（锚偏移 1s → 1006 到点）

    assert a.tick(now=1004.0) == []
    assert b.tick(now=1004.0) == []

    due_a = a.tick(now=1005.0)
    assert len(due_a) == 1
    assert "番茄炒蛋" in due_a[0]["voice"] and "给番茄翻个面" in due_a[0]["voice"]
    assert b.tick(now=1005.0) == []  # 别让 A 的到点催 B 提前响

    due_b = b.tick(now=1006.0)
    assert len(due_b) == 1
    assert "冬瓜排骨汤" in due_b[0]["voice"] and "给汤加盐" in due_b[0]["voice"]
    assert a.tick(now=1006.0) == []  # A 已响过不重复
    assert len(voice) >= 7 and len(screen) >= 5

    # 同一时刻的 ASR 防抖不能跨菜吞指令：A 的「下一步」不影响 B
    r_a = a.handle("下一步", now=1010.0)
    assert r_a.get("step") == "鸡蛋打散" and not r_a.get("deduped")
    r_b = b.handle("下一步", now=1010.0)
    assert r_b.get("step") == "小火慢炖" and not r_b.get("deduped")
    assert a.idx == 2 and b.idx == 3

    # 快照各自恢复：已响计时记忆/步号不串菜
    snap_a, snap_b = a.to_dict(), b.to_dict()
    restored_a = CookSession.restore(snap_a, [dish_a, dish_b], sinks)
    restored_b = CookSession.restore(snap_b, [dish_a, dish_b], sinks)
    assert (restored_a.idx, restored_a._fired) == (2, {1})
    assert (restored_b.idx, restored_b._fired) == (3, {2})
    assert restored_a.tick(now=9999.0) == []
    assert restored_b.tick(now=9999.0) == []

    # A 做完（还碰了一遍 order 的下一步）不把 B 标完成
    while not a.done:
        a.next(now=1020.0 + a.idx)
    assert a.done and not b.done
    assert b.handle("重复一遍", now=1030.0)["step"] == "小火慢炖"


# ══════════════════════════════════════════════════════════════════════
# V6 · UGC 候选字段类型漂移：拒收该条，不崩整个合入门
# ══════════════════════════════════════════════════════════════════════

def _good_recipe():
    return {"name": "候选好菜", "needs": ["鸡蛋"],
            "steps": ["打散鸡蛋", "热锅倒油", "翻炒出锅"],
            "mins": 5, "tags": ["家常"]}


@pytest.mark.parametrize("bad,why", [
    ({"needs": 5}, "bad_needs"),
    ({"needs": {"鸡蛋": 1}}, "bad_needs"),
    ({"needs": "鸡蛋"}, "bad_needs"),
    ({"steps": 5}, "bad_steps"),
    ({"steps": {"a": 1}}, "bad_steps"),
    ({"tags": 5}, "bad_tags"),
    ({"tags": {"家常": 1}}, "bad_tags"),
    ({"tags": "家常"}, "bad_tags"),
])
def test_v6_check_rejects_dirty_field_types_without_crashing(bad, why):
    vr = _load_script("validate_recipes")
    r = _good_recipe()
    r.update(bad)
    assert vr.check(r) == why, (bad, vr.check(r))
    # 合法样例不受影响，未改字段类型时仍通过
    assert vr.check(_good_recipe()) == ""


def test_v6_validate_main_merges_good_and_reports_dirty_candidates(tmp_path,
                                                                  monkeypatch, capsys):
    vr = _load_script("validate_recipes")
    cand = tmp_path / "candidates.jsonl"
    good1 = _good_recipe()
    good2 = _good_recipe()
    good2["name"] = "候选好菜二"
    dirty_needs = {**_good_recipe(), "name": "脏needs", "needs": 5}
    dirty_steps = {**_good_recipe(), "name": "脏steps", "steps": 5}
    dirty_tags = {**_good_recipe(), "name": "脏tags", "tags": 5}
    dirty_dict = {**_good_recipe(), "name": "脏dict", "needs": {"鸡蛋": 1}}
    cand.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in (
        good1, dirty_needs, dirty_steps, dirty_tags, dirty_dict, good2)) + "\n",
        encoding="utf-8")
    monkeypatch.setattr(sys, "argv",
                        ["validate_recipes.py", "--candidates", str(cand)])
    rc = vr.main()
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["candidates_seen"] == 6
    assert report["merged_total"] == report["existing"] + 2
    whys = [r["why"] for r in report["rejected"]]
    assert whys.count("bad_needs") == 2
    assert whys.count("bad_steps") == 1
    assert whys.count("bad_tags") == 1
