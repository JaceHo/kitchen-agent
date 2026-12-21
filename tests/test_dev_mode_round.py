"""dev 模式六角度全面用例（2026-12-20 第七轮，Mac mini mimic）。

目标：用「模拟真实用户 + 真实本地小模型缺陷」的角度压当前 dev 链路，
六个角度各回答一个产品问题：
  A 误报边界    正常帧带「无危险/置信高」哨兵 hazard 会不会真的推送/喊话？解析失败是否转人工？
  B 输入边界    手机 PNG/竖拍/全景/超大图送模型时红线与 MIME 是否诚实？识别失败是否上账？
  C 真实链路    本地 llama.cpp 的 MiniCPM-V 真输出能否安全走完识别/巡检契约（LIVE）？
  D 双技能并发  做饭计时到点与安全 danger 同时发生，共享语音/屏幕/日志是否都送达且互不吞？
  E 三方对账    事件链→回放→每日简报，总次数/分级/隐患榜是否口径一致、不把「风险解除」当隐患？
  F 断点与边界  断电恢复后计时不撒谎、重做计时步能重挂；默认 dev 不推送、不连错环境？
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import settings  # noqa: E402
from kitchen.actions import ACTIONS, DEFAULT_SINKS  # noqa: E402
from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.camera import frame_max_side, image_data_url, image_mime, prepare_frame  # noqa: E402
from kitchen.cooking import (CookSession, inventory_from_photos,  # noqa: E402
                             load_recipes, recommend_or_tell)
from kitchen.events import Event, append_event, read_events, verify_chain  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol, summarize  # noqa: E402
from kitchen.replay import replay  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.vision import analyze_image, parse_verdict  # noqa: E402


def _spy_sinks():
    calls = {k: [] for k in DEFAULT_SINKS}
    sinks = {k: (lambda m, k=k: calls[k].append(m)) for k in DEFAULT_SINKS}
    return sinks, calls


def _assert_path(png: Path, fmt: str, size: tuple[int, int], mode: str = "RGB"):
    im = Image.new(mode, size, (200, 100, 50, 255) if mode == "RGBA" else (200, 100, 50))
    if mode == "RGBA":
        im.putpixel((0, 0), (10, 20, 30, 128))
    im.save(png, format=fmt)
    return png


# ══════════════════════════════════════════════════════════════════════
# 角度 A · 误报边界：正常帧绝不触发告警；解析失败必须转人工
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("normal", [True, "true", "True"])
def test_a1_normal_true_with_sentinel_hazard_never_alerts(tmp_path, normal):
    """实跑本地 MiniCPM-V 的典型输出：normal=true + hazards=[无危险, score .9]。"""
    sinks, calls = _spy_sinks()
    log = tmp_path / "a1.jsonl"
    v = {"scene": "食材台面", "normal": normal,
         "hazards": [{"item": "无危险", "confidence": "高", "score": 0.9}],
         "appliances": []}
    rep = patrol(lambda t: "f.jpg", lambda f: dict(v), sinks, log_path=str(log),
                 targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == [] and "一切正常" in rep["summary"]
    assert calls["push"] == [] and calls["voice_callout"] == [] and calls["screen_alert"] == []
    ev = read_events(log)[0]
    assert ev["hazard"] == "" and ev["score"] == 0 and ev["actions"] == ["log_only"]
    assert verify_chain(log)["ok"] is True


@pytest.mark.parametrize("normal", [False, "false", "False", "否", 0])
def test_a2_normal_false_or_string_false_never_swallowed(tmp_path, normal):
    """normal 的字符串/数字写法若被当真值，真实隐患会被静默吞掉。"""
    sinks, calls = _spy_sinks()
    log = tmp_path / "a2.jsonl"
    v = {"scene": "灶台", "normal": normal,
         "hazards": [{"item": "油锅冒烟", "confidence": "高", "score": 0.95}],
         "appliances": []}
    rep = patrol(lambda t: "f.jpg", lambda f: dict(v), sinks, log_path=str(log),
                 targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == ["灶台"]
    assert "油锅冒烟" in rep["summary"]
    assert calls["push"] and calls["voice_callout"] and calls["screen_alert"]
    ev = read_events(log)[0]
    assert ev["hazard"] == "油锅冒烟" and ev["score"] == 0.95
    assert set(ev["actions"]) == set(ACTIONS["high"])


def test_a3_numeric_one_keeps_abnormal(tmp_path):
    sinks, calls = _spy_sinks()
    v = {"scene": "灶台", "normal": 1,
         "hazards": [{"item": "明火", "confidence": "高", "score": 0.9}]}
    rep = patrol(lambda t: "f", lambda f: dict(v), sinks,
                 targets=[KITCHEN_TARGETS[0]])
    assert rep["abnormal"] == [] and calls["push"] == []


@pytest.mark.parametrize("raw,summary", [("我看了一眼", "解析失败"),
                                         ("", "解析失败"),
                                         ('{"a": }', "JSON 损坏")])
def test_a4_parse_failure_is_unknown_manual_not_silent(tmp_path, raw, summary):
    """解析失败曾被漏判成低置信日志事件（hazard 空、actions log_only）。"""
    sinks, calls = _spy_sinks()
    log = tmp_path / "a4.jsonl"
    v = parse_verdict(raw)
    assert v["summary"] == summary and v["confidence"] == "未知"
    rep = patrol(lambda t: "f", lambda f: dict(v), sinks, log_path=str(log),
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]])
    assert rep["points"] == 2 and len(rep["abnormal"]) == 2
    assert "判定存疑" in rep["summary"]
    assert calls["push"] == [] and calls["voice_callout"] == []
    for ev in read_events(log):
        assert "判定失败转人工" in ev["hazard"] and ev["confidence"] == "未知"
        # 未知不是低分可忽略：上屏 + 人工确认（不能只落日志）
        assert ev["actions"] == ["screen_alert", "manual_confirm"]
    assert verify_chain(log)["ok"] is True


def test_a5_summarize_normal_model_output_never_says_hazard():
    verdicts = [{"target_label": "灶台", "normal": True,
                 "hazards": [{"item": "无危险", "score": 0.9}]}]
    assert summarize(verdicts) == "今天家里一切正常。"


# ══════════════════════════════════════════════════════════════════════
# 角度 B · 输入边界：多格式/大图/全景 + MIME 诚实 + 失败上账
# ══════════════════════════════════════════════════════════════════════

def test_b1_image_data_url_mime_matches_actual_format(tmp_path):
    png = _assert_path(tmp_path / "small.png", "PNG", (32, 24), "RGBA")
    url = image_data_url(png)
    assert url.startswith("data:image/png;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as im:
        assert im.format == "PNG" and im.size == (32, 24)

    jpg = _assert_path(tmp_path / "small.jpg", "JPEG", (32, 24))
    assert image_mime(jpg) == "image/jpeg"
    assert image_data_url(jpg).startswith("data:image/jpeg;base64,")


def test_b2_big_png_compressed_to_jpeg_under_redline_and_original_intact(tmp_path):
    src = tmp_path / "big.png"
    im = Image.new("RGBA", (2000, 100), (255, 0, 0, 255))
    im.save(src, format="PNG")
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    url = image_data_url(src, cache_dir=tmp_path / "cache")
    assert url.startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as out:
        assert out.format == "JPEG" and max(out.size) <= 800 and out.mode == "RGB"
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before


def test_b3_extreme_aspect_panorama_and_tiny_image(tmp_path):
    big = _assert_path(tmp_path / "pano.jpg", "JPEG", (4000, 60))
    out = prepare_frame(big, max_side=800, cache_dir=tmp_path / "c2")
    assert frame_max_side(out) <= 800
    tiny = _assert_path(tmp_path / "tiny.png", "PNG", (1, 1), "RGBA")
    assert prepare_frame(tiny, max_side=800) == str(tiny)


def test_b4_png_request_payload_uses_png_mime(monkeypatch, tmp_path):
    png = _assert_path(tmp_path / "photo.png", "PNG", (40, 30), "RGBA")
    seen = {}

    class Resp:
        def __init__(self, payload):
            self._b = io.BytesIO(payload)

        def __enter__(self):
            return self._b

        def __exit__(self, *a):
            self._b.close()
            return False

    def fake_urlopen(req, timeout=120):
        seen["body"] = json.loads(req.data.decode())
        return Resp(json.dumps({"choices": [{"message": {"content": json.dumps({
            "scene": "台面", "person_present": True, "appliances": [],
            "hazards": [], "normal": True, "summary": "ok"})}}]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    v = analyze_image(str(png), api="http://stub/v1", model="m")
    assert v["normal"] is True
    content = seen["body"]["messages"][0]["content"]
    data_url = next(c for c in content if c["type"] == "image_url")["image_url"]["url"]
    assert data_url.startswith("data:image/png;base64,")


def test_b5_inventory_counts_parse_failed_and_non_dict_as_failed():
    def recognizer(photo, **_kw):
        if photo == "bad_parse.jpg":
            return {"ingredients": [], "notes": "解析失败", "_raw": "{"}
        if photo == "none.jpg":
            return None
        return {"ingredients": ["西红柿", "鸡蛋"], "notes": ""}

    inv = inventory_from_photos(["bad_parse.jpg", "none.jpg", "good.jpg"],
                                recognize=recognizer,
                                api="http://unused/v1", model="m")
    assert inv["sources"] == 3 and inv["failed"] == 2
    assert inv["ingredients"] == ["西红柿", "鸡蛋"]

    inv_all_bad = inventory_from_photos(["bad_parse.jpg", "bad_parse.jpg"],
                                        recognize=recognizer,
                                        api="http://unused/v1", model="m")
    assert inv_all_bad["ingredients"] == [] and inv_all_bad["failed"] == 2


def test_b6_inventory_exception_and_empty_frame_distinction():
    def recognizer(photo, **_kw):
        if photo == "boom.jpg":
            raise TimeoutError("model slow")
        return {"ingredients": [], "notes": ""}       # 合法空画面不算失败

    inv = inventory_from_photos(["boom.jpg", "empty.jpg"], recognize=recognizer,
                                api="http://unused/v1", model="m")
    assert inv["sources"] == 2 and inv["failed"] == 1 and inv["ingredients"] == []


# ══════════════════════════════════════════════════════════════════════
# 角度 C · 真实本地模型（LIVE）：真实输出走完整 dev 链路
# ══════════════════════════════════════════════════════════════════════

def _llama_live() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8081/v1/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


LIVE = pytest.mark.skipif(not _llama_live(), reason="本地 llama.cpp :8081 不可达")


@LIVE
def test_c1_live_model_verdict_patrol_and_inventory_contract(tmp_path):
    from kitchen.cooking import recognize_ingredients
    img = str(ROOT / "tests/fixtures/ingredients2.jpg")

    # 1) 真实视觉判定 → 契约完整 → 正常帧零误报；解析失败则诚实转人工
    v = analyze_image(img)
    assert {"scene", "hazards", "normal", "summary"} <= set(v)
    sinks, calls = _spy_sinks()
    log = tmp_path / "live.jsonl"
    rep = patrol(lambda t: img, lambda f: json.loads(json.dumps(v)), sinks,
                 log_path=str(log),
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]])
    assert verify_chain(log)["ok"] is True and len(read_events(log)) == 2
    if v.get("normal") is True:
        assert calls["push"] == [] and calls["voice_callout"] == []
        assert all(e["hazard"] == "" for e in read_events(log))
    elif v.get("summary") in ("解析失败", "JSON 损坏"):
        assert all("判定失败转人工" in e["hazard"] for e in read_events(log))
    else:
        assert "一切正常" not in rep["summary"]

    # 2) 真实食材识别 → 合同字段 → 有结果时推荐必出自本地菜谱库
    r = recognize_ingredients(img)
    assert set(r) >= {"ingredients", "notes"} and isinstance(r["ingredients"], list)
    if r["ingredients"]:
        out = recommend_or_tell(r["ingredients"])
        names = {d["name"] for d in load_recipes()}
        assert all(d["name"] in names for d in out["dishes"])
        assert all(d.get("steps") for d in out["dishes"])
    else:
        assert r["notes"] == "解析失败"


# ══════════════════════════════════════════════════════════════════════
# 角度 D · 双技能并发：做饭计时 × 安全 danger 共享外设互不吞
# ══════════════════════════════════════════════════════════════════════

def test_d1_cooking_timer_and_safety_danger_coexist(tmp_path):
    dish = {"name": "番茄炖牛腩", "mins": 30,
            "steps": ["切菜", "下锅炖", "收汁出锅"],
            "timers": [{"at": 2, "sec": 30, "say": "看看锅里的水"}]}
    shared = {k: [] for k in ("voice", "screen", "screen_alert", "voice_callout",
                              "push", "manual_confirm", "log_only")}
    sinks = {k: (lambda m, k=k: shared[k].append(m)) for k in shared}
    s = CookSession(dish, sinks)
    s.start(now=1000.0)
    s.next(now=1000.0)
    s.next(now=1000.0)                         # 第2步挂 30s 计时
    fired = s.tick(now=1030.0)
    assert fired and "番茄炖牛腩" in fired[0]["voice"]

    state = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                         away_since=900.0, updated_ts=900.0)
    log = tmp_path / "cross.jsonl"

    def analyze(frame):
        if "stove" in frame:
            return {"scene": "灶台", "normal": False, "person_present": False,
                    "appliances": [{"name": "燃气灶", "state": "running",
                                    "confidence": "高", "evidence": "明火"}],
                    "hazards": [{"item": "明火", "confidence": "高", "score": 0.95}]}
        return {"scene": "无人", "normal": True, "person_present": False,
                "hazards": [], "appliances": []}

    rep = patrol(lambda t: f"{t['id']}.jpg", analyze, sinks, log_path=str(log),
                 state=state, mode="away",
                 targets=[KITCHEN_TARGETS[0], KITCHEN_TARGETS[2]])
    assert rep["risk"] == "danger"
    assert shared["push"] and shared["voice_callout"] and shared["screen_alert"]
    # 两条语音通道都真的送达：做饭计时 + 安全喊话
    assert any("计时到了" in m for m in shared["voice"])
    assert any("风险danger" in m for m in shared["voice_callout"])
    # 安全警报不推进/不破坏做饭会话；下一步照常
    assert s.idx == 2 and s.done is False
    nxt = s.handle("下一步", now=1032.0)
    assert "第3步" in nxt["voice"] and s.idx == 3
    assert verify_chain(log)["ok"] is True


def test_d2_same_tick_triggers_second_dish_also_names_dish():
    d1 = {"name": "米饭", "steps": ["淘米", "蒸"], "mins": 30,
          "timers": [{"at": 2, "sec": 10}]}
    d2 = {"name": "蒸蛋", "steps": ["打蛋", "蒸"], "mins": 10,
          "timers": [{"at": 2, "sec": 10}]}
    voices = []
    sinks = {"voice": voices.append, "screen": lambda m: None}
    a, b = CookSession(d1, sinks), CookSession(d2, sinks)
    for s in (a, b):
        s.start(now=500.0)
        s.next(now=500.0)
        s.next(now=500.0)
    out_a = a.tick(now=510.0)
    out_b = b.tick(now=510.0)
    assert out_a and out_b
    assert "米饭" in out_a[0]["voice"] and "蒸蛋" in out_b[0]["voice"]
    fired = [m for m in voices if "计时到了" in m]
    assert len(fired) == 2 and any("米饭" in m for m in fired) and any("蒸蛋" in m for m in fired)


# ══════════════════════════════════════════════════════════════════════
# 角度 E · 三方对账：事件链 → 回放 → 每日简报
# ══════════════════════════════════════════════════════════════════════

def _day_log(path):
    rows = [
        Event(ts=1000.0, source="patrol", position="kitchen", scene="home",
              hazard="", confidence="低", score=0.0, actions=["log_only"]),
        Event(ts=1001.0, source="patrol", position="kitchen", scene="灶台",
              hazard="油锅冒烟", confidence="高", score=0.95,
              actions=ACTIONS["high"]),
        Event(ts=1002.0, source="patrol", position="kitchen", scene="away",
              hazard="风险danger：离家无人看管，灶台热度0.95",
              confidence="高", score=0.9, actions=ACTIONS["high"]),
        Event(ts=1003.0, source="patrol", position="kitchen", scene="home",
              hazard="风险解除（原danger）", confidence="中", score=0.3,
              actions=["log_only"]),
        Event(ts=1004.0, source="patrol", position="kitchen", scene="",
              hazard="灶台判定失败转人工", confidence="未知", score=0.0,
              actions=["log_only"]),
    ]
    for e in rows:
        append_event(path, e)
    return path


def test_e1_chain_replay_briefing_reconcile(tmp_path):
    log = _day_log(tmp_path / "day.jsonl")
    chain = verify_chain(log)
    assert chain == {"ok": True, "count": 5, "broken_at": None}
    assert len(read_events(log)) == 5

    quiet = {k: (lambda m: None) for k in DEFAULT_SINKS}
    rows = replay(log, sinks=quiet, verbose=False)
    assert len(rows) == 5
    assert [r["tier"] for r in rows] == ["low", "high", "high", "low", "unknown"]
    assert rows[1]["executed"] == ACTIONS["high"]
    assert rows[2]["executed"] == ACTIONS["high"]
    assert all(r["executed"] == ["log_only"] for r in (rows[0], rows[3]))
    assert rows[4]["executed"] == ["screen_alert", "manual_confirm"]

    s = daily_summary(str(log))
    assert s["total"] == 5 and s["high"] == 2
    assert "风险解除（原danger）" not in s["top_hazards"]      # 闭环通知不是隐患
    assert "油锅冒烟" in s["top_hazards"]
    assert any("风险danger" in h for h in s["top_hazards"])

    v_warn, _ = render_briefing(s, risk="warn")
    assert "当前有预警" in v_warn and "一切正常" not in v_warn
    v_unknown, _ = render_briefing(s, risk="unknown")
    assert "当前状态未知" in v_unknown and "一切正常" not in v_unknown


def test_e2_replay_dry_run_never_touches_network(tmp_path):
    log = _day_log(tmp_path / "day2.jsonl")
    quiet = {k: (lambda m: None) for k in DEFAULT_SINKS}
    rows = replay(log, sinks=quiet, verbose=False)
    assert sum(len(r["planned"]) for r in rows) >= 5
    # replay 只按落盘 score 重算动作，不重新推理、不改写证据链
    before = log.read_text()
    replay(log, sinks=quiet, verbose=False)
    assert log.read_text() == before and verify_chain(log)["ok"]


# ══════════════════════════════════════════════════════════════════════
# 角度 F · 断电恢复 + dev 模式边界
# ══════════════════════════════════════════════════════════════════════

def test_f1_restore_does_not_invent_timer_but_rearm_after_redo():
    d = {"name": "炖菜", "steps": ["焯水", "下锅", "收汁"], "mins": 40,
         "timers": [{"at": 2, "sec": 30, "say": "看火"}]}
    voices = []
    s = CookSession(d, {"voice": voices.append, "screen": lambda m: None})
    s.start(now=1000.0)
    s.next(now=1000.0)
    s.next(now=1000.0)                         # 第2步挂计时
    snap = s.to_dict()

    r = CookSession.restore(snap, [d],
                            {"voice": voices.append, "screen": lambda m: None})
    assert r.idx == 2
    assert r.tick(now=99999.0) == []           # 断电不猜经过多久、不谎报计时
    # 用户重做第2步 → 从重做时刻重新挂满 30s，到点才响
    out = r.handle("换第2步", now=20000.0)
    assert "第2步" in out["voice"] and "计时30秒" in out["voice"]
    assert r.tick(now=20029.0) == []
    fired = r.tick(now=20030.0)
    assert fired and "看火" in fired[0]["voice"] and "炖菜" in fired[0]["voice"]


def test_f2_default_profile_is_dev_and_isolated():
    code = ("import os,sys; sys.path.insert(0,'.');"
            "from kitchen import settings;"
            "p=settings.profile(); print(p); print(settings.get('log'));"
            "print(settings.get('notify.channel')); print(settings.get('sinks.voice'))")
    env = {k: v for k, v in os.environ.items() if k != "KITCHEN_ENV"}
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "dev"
    assert lines[1] == "./data/events.dev.jsonl"
    assert lines[2] == "none" and lines[3] == "console"
    assert lines[1] != settings.load("qa")["log"]
    # verify_env list 也如实报告 current=dev
    r2 = subprocess.run([sys.executable, "scripts/verify_env.py", "list"],
                        cwd=ROOT, env=env, capture_output=True, text=True)
    assert json.loads(r2.stdout)["current"] == "dev"


def test_f3_dev_setup_script_is_valid_and_honest():
    script = ROOT / "scripts/dev_setup.sh"
    assert script.exists() and os.access(script, os.X_OK)
    r = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    src = script.read_text()
    assert "--full" in src and "verify_env.py all" in src
    assert "map.env" in src                       # 通过本机私密文件加载，不把 key 字面量放脚本
    assert "sk-live-" not in src                  # 绝无密钥入库

def test_f3_dev_setup_full_verification_artifacts_stay_out_of_worktree():
    """一键 --full 验证不能把已提交证据文件改成 dirty。"""
    src = (ROOT / "scripts" / "dev_setup.sh").read_text(encoding="utf-8")
    assert "mktemp -d" in src and "VERIFY_DIR" in src
    assert '--out "$VERIFY_DIR/REVIEW-PACKET.md"' in src
    assert '--log "$VERIFY_DIR/golden_path.review.jsonl"' in src
    assert '--output "$VERIFY_DIR/board_preflight.dev.json"' in src
    assert '--log "$VERIFY_DIR/golden_path.dev.jsonl"' in src
    assert "--output data/board_preflight.dev.json" not in src


def test_f3_demo_dev_angles_angle4_uses_independent_writer_processes():
    """macOS multiprocessing.Pool 在 dev 租约内曾半开卡死；角度4 改用独立子进程。"""
    src = (ROOT / "scripts" / "demo_dev_angles.py").read_text(encoding="utf-8")
    assert "import multiprocessing" not in src and "mp.Pool" not in src
    assert "subprocess.Popen" in src and '"--writer"' in src
