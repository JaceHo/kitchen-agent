"""第十五轮·语言漂移与厨房时序 M1–M6（2026-12-20）：dev mode。

这一轮把探头伸到「模型不照格式说话」与「时间/落盘出岔子」的接缝：
M1 语言漂移：VLM 置信度/状态写成 high/medium/low、RUNNING → 旧实现查表得 0 分
   → 明火被算成 hot=0 → 假 safe；
M2 布尔漂移与多 JSON 块：person_present:"false" 被当「有人在」；模型先复述
   schema 再给答案时贪婪正则整段失败；
M3 网关 200 错体：HTTP 200 但 body 是 error/空 choices/message:null → 穿透崩溃；
M4 计时尾句：最后一步/已完成仍喊「该进行下一步了」，菜谱自带 say 从未用；
M5 证据链写盘失败：磁盘满/只读时一轮巡检整体崩，风险等级与告警动作全丢；
M6 旅程脚本重跑：journey_demo 只追加不重置，重跑翻倍污染日报；另覆盖
   适配层返回非 dict / 复用同一 verdict 缓存被 target 标注污染。
"""
import io
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import patrol as patrol_mod  # noqa: E402
from kitchen.cooking import (CookSession, _ask_vision,  # noqa: E402
                             parse_json_loose, recognize_ingredients)
from kitchen.patrol import patrol  # noqa: E402
from kitchen.perception import fuse, normalize_confidence, to_state_inputs  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.vision import analyze_image, parse_verdict  # noqa: E402


def _vision_json(appliances, **kw):
    return json.dumps({"scene": "厨房", "person_present": False,
                       "appliances": appliances, "hazards": [],
                       "normal": True, "summary": "ok", **kw},
                      ensure_ascii=False)


# ---------- M1 语言漂移：英文置信度/状态不得变成假 safe ----------

def test_m1_english_confidence_and_state_normalized_in_verdict():
    v = parse_verdict(_vision_json([
        {"name": "燃气灶", "state": "RUNNING", "confidence": "high",
         "evidence": "蓝火"},
        {"name": "微波炉", "state": "warm", "confidence": "MEDIUM",
         "evidence": "蒸汽"},
        {"name": "电炉盘", "state": "off", "confidence": "low"},
    ]))
    by_name = {a["name"]: a for a in v["appliances"]}
    assert by_name["燃气灶"]["confidence"] == "高"
    assert by_name["燃气灶"]["score"] == pytest.approx(0.9)
    assert by_name["燃气灶"]["state"] == "running"     # 大写 RUNNING 归一
    assert by_name["微波炉"]["confidence"] == "中"
    assert by_name["微波炉"]["score"] == pytest.approx(0.6)
    assert by_name["电炉盘"]["confidence"] == "低"
    assert by_name["电炉盘"]["score"] == pytest.approx(0.3)
    # 原有口径不回归：不认识的档位仍然 0 分（保守不抬热）
    assert normalize_confidence("极高") == "极高"
    v2 = parse_verdict(_vision_json([
        {"name": "燃气灶", "state": "running", "confidence": "极高"}]))
    assert v2["appliances"][0]["score"] == 0.0


def test_m1_fuse_accepts_english_confidence_and_audio_side_evidence():
    ev = {"appliance": "燃气灶", "state": "RUNNING", "confidence": "HIGH"}
    fused = fuse([ev], [{"kind": "sizzle", "confidence": "Medium"}])
    assert fused["states"]["燃气灶"]["confidence"] == "高"
    assert fused["states"]["燃气灶"]["state"] == "running"
    assert fused["hot"] == pytest.approx(0.95)          # 旧实现 0.0
    assert fused["heard"][0]["confidence"] == "中"
    # 仅有音频旁证、无视觉器具：不能把「没看到灶」当成冷（沿用上一轮热度）
    audio_only = fuse([], [{"kind": "flame", "confidence": "high"}])
    hot, presented = to_state_inputs(audio_only, person_present=False)
    assert hot == -1.0 and presented is False


def test_m1_patrol_english_high_flame_is_not_safe():
    """端到端：英文 high 的明火 + 离家 → 必须 warn，不是 safe。"""
    def analyze(frame):
        if frame == "stove":
            return parse_verdict(_vision_json([
                {"name": "燃气灶", "state": "RUNNING", "confidence": "high",
                 "evidence": "明火"}], person_present=False))
        if frame == "person":
            return parse_verdict(_vision_json([], person_present="false"))
        return parse_verdict(_vision_json([], person_present=False))

    rep = patrol(lambda t: t["id"], analyze, {}, state=KitchenState(mode="away"),
                 mode="away")
    assert rep["fused"]["hot"] == pytest.approx(0.95)
    assert rep["state"]["stove_hot"] == pytest.approx(0.95)
    assert rep["state"]["person_present"] is False
    assert rep["risk"] != "safe"
    assert rep["risk"] == "warn"


# ---------- M2 布尔漂移 + 多 JSON 块（模型先复述 schema 再作答） ----------

@pytest.mark.parametrize("raw,expected", [
    ("false", False), ("False", False), ("否", False), ("没有", False),
    ("0", False), (0, False),
    ("true", True), ("是", True), ("1", True), (1, True),
    (False, False), (True, True),
])
def test_m2_string_booleans_normalized(raw, expected):
    v = parse_verdict(_vision_json([], person_present=raw, normal=raw))
    assert v["person_present"] is expected
    assert v["normal"] is expected


def test_m2_string_false_person_present_does_not_fake_safe_in_patrol():
    """person_present:"false" 旧实现落在 isinstance(bool) 外 → 回落 normal=True
    → 离家明火判 safe。现在必须识别为无人。"""
    json_text = ('{"scene":"灶台","person_present":"false",'
                 '"appliances":[{"name":"燃气灶","state":"running",'
                 '"confidence":"高"}],"hazards":[],"normal":true,"summary":"ok"}')
    v = parse_verdict(json_text)
    assert v["person_present"] is False

    def analyze(frame):
        if frame == "stove":
            return parse_verdict(json_text)
        if frame == "person":
            return parse_verdict(json_text)
        return parse_verdict(_vision_json([], person_present=False))

    rep = patrol(lambda t: t["id"], analyze, {}, state=KitchenState(mode="away"),
                 mode="away")
    assert rep["state"]["person_present"] is False
    assert rep["risk"] != "safe"


def test_m2_multiple_json_blocks_pick_answer_not_schema():
    text = ('请按这个格式回答：{"scene":"模板","hazards":[],"normal":true}。\n'
            '答案：{"scene":"真实厨房","person_present":"false",'
            '"appliances":[{"name":"燃气灶","state":"running","confidence":"high"}],'
            '"hazards":[],"normal":"true","summary":"真实答案"}')
    v = parse_verdict(text)
    assert v["scene"] == "真实厨房"
    assert v["summary"] == "真实答案"
    assert v.get("_raw") is None
    assert v["person_present"] is False
    assert v["appliances"][0]["score"] == pytest.approx(0.9)
    assert v["appliances"][0]["confidence"] == "高"


def test_m2_parse_json_loose_multiple_blocks_and_broken_regressions():
    text = ('说明 {"ingredients":["模板"]}。\n'
            '答案：{"ingredients":["西红柿","鸡蛋"]}')
    d = parse_json_loose(text)
    assert d == {"ingredients": ["西红柿", "鸡蛋"]}
    # 旧修复路径不回归：键缺右引号仍可解析
    broken = parse_json_loose('{"dishes:[{"name":"西红柿炒鸡蛋"}]}')
    assert broken and broken["dishes"][0]["name"] == "西红柿炒鸡蛋"
    # 完全没有 JSON / 有花括号但没一个可解码对象 → None
    assert parse_json_loose("完全不是JSON") is None
    assert parse_json_loose('不是JSON {坏的: }') is None


# ---------- M3 网关 HTTP 200 但响应体结构异常 ----------

class _FakeResp:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def __enter__(self):
        return self._buf

    def __exit__(self, *exc):
        self._buf.close()
        return False


BAD_BODIES = [
    b'{"error":{"message":"overloaded"}}',
    b'{"choices":[]}',
    b'{"choices":[{"message":null}]}',
    b'{"choices":[{"message":{"content":"   "}}]}',
    b'{"choices":[{"message":{"content":123}}]}',
    b'[]',
    b'null',
]


@pytest.mark.parametrize("body", BAD_BODIES)
def test_m3_analyze_image_200_bad_body_degrades(monkeypatch, body):
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=30: _FakeResp(body))
    v = analyze_image(str(ROOT / "tests/fixtures/ingredients3.jpg"),
                      api="http://stub/v1", model="m")
    assert v["scene"] == "" and v["hazards"] == []
    assert v["normal"] is False
    assert v["summary"].startswith("判定失败")
    assert v["confidence"] == "未知"


@pytest.mark.parametrize("body", BAD_BODIES)
def test_m3_ask_vision_200_bad_body_returns_empty(monkeypatch, body):
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=30: _FakeResp(body))
    out = _ask_vision(str(ROOT / "tests/fixtures/ingredients3.jpg"),
                      "p", "http://stub/v1", "m", 100, 0.0, 5)
    assert out == ""


def test_m3_recognize_retries_strict_then_honest_empty(monkeypatch):
    calls = {"n": 0}

    def fake(req, timeout=30):
        calls["n"] += 1
        return _FakeResp(b'{"error":{"message":"overloaded"}}')

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    d = recognize_ingredients(str(ROOT / "tests/fixtures/ingredients3.jpg"),
                              api="http://stub/v1", model="m", timeout=5)
    assert d["ingredients"] == []
    assert d["notes"] == "解析失败"
    assert calls["n"] == 2          # 两段姿态都试了，不静默吞成「没食材」直接成功


def test_m3_parse_verdict_missing_contract_keys_still_complete(monkeypatch):
    """实跑小模型偶发吐回器具对象（无 scene/summary）：parse_verdict 必须补全
    契约键，否则 smoke_local / 下游断言「输出结构不完整」间歇失败。"""
    v = parse_verdict(json.dumps({"name": "铸铁炉盘", "state": "warm",
                                  "evidence": "余温"}, ensure_ascii=False))
    assert v["scene"] == ""
    assert v["summary"] == ""
    assert v["hazards"] == [] and v["appliances"] == []
    assert isinstance(v["normal"], bool)


def test_m3_valid_200_body_still_parses(monkeypatch):
    payload = json.dumps({"choices": [{"message": {"content": _vision_json(
        [{"name": "燃气灶", "state": "running", "confidence": "高"}])}}]}).encode()
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=30: _FakeResp(payload))
    v = analyze_image(str(ROOT / "tests/fixtures/ingredients3.jpg"),
                      api="http://stub/v1", model="m")
    assert v["scene"] == "厨房"
    assert v["appliances"][0]["score"] == pytest.approx(0.9)


# ---------- M4 厨房时序：计时尾句与最后一步/已完成 ----------

def _session(steps, timers, name="测试菜"):
    spoken = []
    s = CookSession({"name": name, "steps": steps, "timers": timers, "mins": 5},
                    {"voice": spoken.append, "screen": lambda m: None})
    return s, spoken


def test_m4_mid_step_timer_still_says_next_step_and_names_dish():
    s, spoken = _session(["炒蛋", "盛出", "装盘"],
                         [{"at": 1, "sec": 10}], name="西红柿炒鸡蛋")
    s.start(now=0)
    s.next(now=0)
    assert s.tick(now=9.9) == []
    due = s.tick(now=10)
    assert len(due) == 1
    voice = due[0]["voice"]
    assert "计时到了" in voice and "该进行下一步了" in voice
    assert "西红柿炒鸡蛋" in voice            # 一桌多菜能分清谁在响
    assert s.tick(now=100) == []              # 幂等


def test_m4_timer_say_used_as_tail():
    s, _ = _session(["炒", "煮"], [{"at": 1, "sec": 5, "say": "该翻面了"}])
    s.start(now=0)
    s.next(now=0)
    voice = s.tick(now=5)[0]["voice"]
    assert "该翻面了" in voice
    assert "该进行下一步了" not in voice


def test_m4_last_step_timer_never_says_next_step():
    s, _ = _session(["炒", "收汁"], [{"at": 2, "sec": 5}])
    s.start(now=0)
    s.next(now=0)
    s.next(now=5)
    due = s.tick(now=10)
    assert len(due) == 1
    voice = due[0]["voice"]
    assert "计时到了" in voice
    assert "该进行下一步了" not in voice
    assert "出锅" in voice or "火候" in voice


def test_m4_done_before_timer_due_does_not_urge_next_step():
    s, _ = _session(["炒", "收汁"], [{"at": 2, "sec": 5}])
    s.start(now=0)
    s.next(now=0)
    s.next(now=0)
    assert s.next(now=0)["done"] is True
    due = s.tick(now=60)
    assert due and "该进行下一步了" not in due[0]["voice"]


def test_m4_real_dish_kele_jichi_timer_uses_recipe_say():
    """真实菜谱：可乐鸡翅第 6 步计时 900s，自带 say「该收汁了」。"""
    from kitchen.cooking import load_recipes
    dish = next(r for r in load_recipes() if r["name"] == "可乐鸡翅")
    s = CookSession(dish, {"voice": lambda m: None, "screen": lambda m: None})
    s.start(now=0)
    for _ in range(6):
        s.next(now=0)
    assert s.tick(now=899) == []
    due = s.tick(now=900)
    assert len(due) == 1
    assert "可乐鸡翅" in due[0]["voice"]
    assert "该收汁了" in due[0]["voice"]
    assert "下一步" not in due[0]["voice"]


# ---------- M5 写盘失败隔离 + 适配层脏返回/缓存复用 ----------

def test_m5_log_write_failure_does_not_abort_patrol(monkeypatch, capsys, tmp_path):
    import kitchen.events as events_mod

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(events_mod, "append_event", boom)
    hits = []

    def mk(name):
        return lambda msg: hits.append((name, msg))

    sinks = {k: mk(k) for k in ("screen_alert", "voice_callout", "push",
                                "manual_confirm", "log_only")}

    def analyze(frame):
        if frame == "stove":
            return {"scene": "灶台", "person_present": False,
                    "hazards": [{"item": "干烧", "confidence": "高", "score": 0.9}],
                    "normal": False,
                    "appliances": [{"name": "燃气灶", "state": "running",
                                    "confidence": "高"}]}
        return {"scene": "x", "hazards": [], "normal": True,
                "person_present": False}

    rep = patrol(lambda t: t["id"], analyze, sinks,
                 log_path=str(tmp_path / "events.jsonl"),
                 state=KitchenState(mode="away"), mode="away")
    # 整轮结果完整返回，风险与处置动作照常落地
    assert rep["risk"] == "warn"
    assert rep["next_state"].stove_hot == pytest.approx(0.95)
    assert any(name in ("screen_alert", "voice_callout", "push")
               for name, _ in hits)
    err = capsys.readouterr().err
    assert "事件落盘失败" in err and "OSError" in err


def test_m5_cached_verdict_not_polluted_and_none_verdict_does_not_crash():
    cached = {"scene": "灶台", "hazards": [], "normal": True}

    def analyze(frame):
        if frame == "stove":
            return cached                 # 适配层复用同一 dict（缓存）
        if frame == "sink":
            return None                   # 适配层脏返回
        return {"scene": "人", "hazards": [], "normal": True,
                "person_present": False}

    rep = patrol(lambda t: t["id"], analyze, {})
    assert "target_label" not in cached and "target_id" not in cached
    sink_v = next(v for v in rep["detail"] if v.get("target_id") == "sink")
    assert sink_v["confidence"] == "未知"
    assert sink_v["summary"].startswith("判定失败")
    assert sink_v["normal"] is False
    stove_v = next(v for v in rep["detail"] if v.get("target_id") == "stove")
    assert stove_v["target_label"] == "灶台"


# ---------- M6 用户旅程脚本重跑幂等 ----------

def test_m6_journey_demo_rerun_resets_log_and_honors_env(tmp_path):
    log = tmp_path / "journey.jsonl"
    env = dict(os.environ, KITCHEN_JOURNEY_LOG=str(log))
    for _ in range(2):
        r = subprocess.run([sys.executable, "scripts/journey_demo.py"],
                           cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=60)
        assert r.returncode == 0, r.stderr[-500:]
        assert "'ok': True" in r.stdout
        assert "'count': 8" in r.stdout
        lines = [l for l in log.read_text(encoding="utf-8").splitlines()
                 if l.strip()]
        assert len(lines) == 8          # 旧实现第二次跑变 16 行