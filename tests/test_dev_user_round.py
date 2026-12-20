"""dev 模式第八轮 · 六个用户场景角度（2026-12-20，Mac mini mimic）。

不是再测单函数，而是按「用户会怎么被坑」拆六个角度：
  U1 巡检口径一致性  画面三点都 normal，但时序状态机已判 danger——汇总不能还说「一切正常」
  U2 口语否定时序    「先不要继续」「我不想继续了」「这一步先不用重复」不能被当成 next/repeat
  U3 备菜单值输入    「只报一样菜」字符串不能被逐字拆；bool/NaN 计时器与字符串步骤不装样子
  U4 模型脏字段韧性  模型吐 score="high" / confidence=[] 不能打崩整轮巡检或证据链
  U5 推送动作诚实账  没配置/发送失败时，事件 actions 不得写「push 已执行」
  U6 密钥边界        MAP_API_KEY 只发远程端点；本机 llama / 局域网板子绝不带 Key
"""
from __future__ import annotations

import copy
import io
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import kitchen.notifier as notifier  # noqa: E402
from kitchen import settings  # noqa: E402
from kitchen.actions import ACTIONS, run as arun  # noqa: E402
from kitchen.cooking import (CookSession, _ask_vision, inventory_questions,  # noqa: E402
                             merge_inventory, parse_command, recommend,
                             recommend_or_tell)
from kitchen.events import Event, read_events, verify_chain  # noqa: E402
from kitchen.notifier import push_sink  # noqa: E402
from kitchen.patrol import KITCHEN_TARGETS, patrol  # noqa: E402
from kitchen.perception import fuse, normalize_confidence, to_state_inputs  # noqa: E402
from kitchen.state import KitchenState, update_state  # noqa: E402
from kitchen.vision import analyze_image, parse_verdict  # noqa: E402

IMG = str(ROOT / "tests/fixtures/ingredients3.jpg")


def _spy():
    calls = {k: [] for k in ACTIONS["high"] + ACTIONS["mid"]}
    sinks = {k: (lambda m, k=k: calls[k].append(m)) for k in calls}
    return sinks, calls


def _all_normal_analyze(person_present=False, stove_appliances=()):
    def _a(frame):
        if frame == "stove":
            return {"scene": "灶台", "hazards": [], "normal": True,
                    "appliances": list(stove_appliances)}
        if frame == "person":
            return {"scene": "人在场", "hazards": [], "normal": True,
                    "person_present": person_present}
        return {"scene": "水槽", "hazards": [], "normal": True}
    return _a


# ══════════════════════════════════════════════════════════════════════
# U1 · 巡检口径一致性：状态机风险 vs 一句话总结
# ══════════════════════════════════════════════════════════════════════

def test_u1_away_danger_all_targets_normal_summary_not_all_normal(tmp_path):
    now = time.time()
    state = KitchenState(mode="away", stove_hot=0.8, person_present=False,
                         away_since=now - 120, updated_ts=now,
                         last_risk="safe")
    log = tmp_path / "u1.jsonl"
    sinks, calls = _spy()
    rep = patrol(lambda t: t["id"], _all_normal_analyze(False), sinks,
                 log_path=str(log), state=state, mode="away",
                 audio_events=[{"kind": "sizzle", "confidence": "高"}])
    assert rep["risk"] == "danger" and rep["abnormal"] == []
    assert "一切正常" not in rep["summary"], rep["summary"]
    assert "danger" in rep["summary"] and "无人看管" in rep["summary"]
    assert calls["push"] and calls["voice_callout"] and calls["screen_alert"]
    evs = read_events(log)
    assert verify_chain(log)["ok"] is True
    assert any(e["verdict"].get("risk") == "danger" for e in evs)
    assert not any(e["hazard"] == "" and "一切正常" in str(e) for e in evs)


def test_u1_home_warn_all_normal_summary_mentions_warn(tmp_path):
    now = time.time()
    state = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                         person_absent_since=now - 10, updated_ts=now,
                         last_risk="safe")
    log = tmp_path / "u1w.jsonl"
    sinks, calls = _spy()
    rep = patrol(lambda t: t["id"], _all_normal_analyze(False), sinks,
                 log_path=str(log), state=state, mode="home")
    assert rep["risk"] == "warn" and rep["abnormal"] == []
    assert "一切正常" not in rep["summary"] and "warn" in rep["summary"]
    assert calls["screen_alert"] and calls["manual_confirm"] and not calls["push"]


def test_u1_safe_normal_summary_stays_concise(tmp_path):
    now = time.time()
    state = KitchenState(mode="home", stove_hot=0.9, person_present=True,
                         updated_ts=now, last_risk="safe")
    log = tmp_path / "u1s.jsonl"
    sinks, _ = _spy()
    rep = patrol(lambda t: t["id"], _all_normal_analyze(True), sinks,
                 log_path=str(log), state=state, mode="home")
    assert rep["risk"] == "safe"
    assert rep["summary"] == "今天家里一切正常。"
    assert not any(e["verdict"].get("risk") in ("warn", "danger")
                   for e in read_events(log))


# ══════════════════════════════════════════════════════════════════════
# U2 · 口语否定：礼貌垫词不能把「不要继续」变成继续
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("text", [
    "先不要继续", "先不要下一步", "暂时别继续", "我不想继续了",
    "我现在不想继续了", "这一步先不用重复", "不用再重复了",
])
def test_u2_soft_prefixed_negations_are_negated(text):
    assert parse_command(text) == ("negated", None)


@pytest.mark.parametrize("text,want", [
    ("我现在想继续", ("next", None)),
    ("先开始", ("next", None)),
    ("今天就继续吧", ("next", None)),
    ("不要辣", ("unknown", None)),
    ("今天先不做了", ("unknown", None)),
])
def test_u2_affirmative_and_non_command_not_misclassified(text, want):
    assert parse_command(text) == want


def test_u2_session_negation_never_advances_or_repeats():
    voices = []
    s = CookSession({"name": "否定菜", "steps": ["切菜", "下锅", "收尾"], "mins": 5},
                    {"voice": voices.append, "screen": lambda m: None})
    s.start(now=1000.0)
    assert "第1步" in s.next(now=1000.0)["voice"]
    n1 = s.handle("先不要继续", now=1000.5)
    assert s.idx == 1 and "先不往下走" in n1["voice"]
    before = len(voices)
    n2 = s.handle("这一步先不用重复", now=1002.0)
    assert s.idx == 1 and "先不往下走" in n2["voice"]
    assert not any("重复一遍" in m for m in voices[before:])
    nxt = s.handle("我现在想继续", now=1004.0)
    assert "第2步" in nxt["voice"] and s.idx == 2


# ══════════════════════════════════════════════════════════════════════
# U3 · 备菜单值输入与脏计时字段
# ══════════════════════════════════════════════════════════════════════

def test_u3_single_string_available_never_split_into_chars():
    assert merge_inventory("西红柿") == ["西红柿"]
    assert merge_inventory("西红柿", ["鸡蛋"]) == ["西红柿", "鸡蛋"]
    assert merge_inventory({"西红柿": 1}, None, "鸡蛋") == ["鸡蛋"]

    assert inventory_questions("鸡蛋") == inventory_questions(["鸡蛋"])
    assert recommend("鸡蛋") == recommend(["鸡蛋"]) and len(recommend("鸡蛋")) >= 1
    assert recommend_or_tell("鸡蛋")["dishes"] == recommend_or_tell(["鸡蛋"])["dishes"]
    assert recommend_or_tell("鸡蛋")["dishes"]          # 不再因为逐字拆而零推荐


def test_u3_single_string_avoid_tags_filters_alias():
    got = recommend(["猪肉", "土豆", "青椒"], avoid_tags="家常菜", top_k=4)
    want = recommend(["猪肉", "土豆", "青椒"], avoid_tags=("家常菜",), top_k=4)
    assert [d["name"] for d in got] == [d["name"] for d in want]
    assert all("家常" not in d["tags"] for d in got)


def test_u3_bool_nan_inf_timers_and_string_steps_are_rejected():
    d = {"name": "怪菜", "steps": "洗菜切菜", "mins": 3,
         "timers": [{"at": True, "sec": 10}, {"at": 1, "sec": True},
                    {"at": 1, "sec": 5}, {"at": 2, "sec": float("nan")},
                    {"at": 1, "sec": float("inf")}]}
    s = CookSession(d, {"voice": lambda m: None, "screen": lambda m: None})
    assert s.steps == ["洗菜切菜"]
    assert s.timers == [{"at": 1, "sec": 5}]
    s.start(now=1000.0)
    out = s.next(now=1000.0)                     # bool at=True 不得冒充第1步计时
    assert "第1步，洗菜切菜" in out["voice"] and "计时5秒" in out["voice"]
    assert CookSession(d, {"voice": lambda m: None}, servings="two").servings == 2


# ══════════════════════════════════════════════════════════════════════
# U4 · 模型脏字段：score/confidence 类型漂移不得打崩巡检
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("conf", [[], {}, None, 3])
def test_u4_fuse_non_string_confidence_never_crashes(conf):
    fused = fuse([{"name": "燃气灶", "state": "running", "confidence": conf}],
                 [{"kind": "sizzle", "confidence": conf}])
    assert fused["hot"] == 0.0
    assert isinstance(normalize_confidence(conf), (str, int, float, type(None)))
    hot, _ = to_state_inputs(fused, person_present=False)
    assert hot == 0.0
    # 脏置信度按 0 分，但已有热度由状态机保持（不假 safe）
    st = KitchenState(stove_hot=0.8, person_present=False,
                      person_absent_since=1000.0, updated_ts=1000.0)
    new = update_state(st, hot, False, ts=1000.0)
    assert new.stove_hot >= 0.8


def test_u4_patrol_dirty_hazard_score_does_not_crash_or_mutate_cache(tmp_path):
    shared = {"scene": "灶台", "normal": False, "appliances": [],
              "hazards": [{"item": "干烧", "confidence": "高", "score": "high"},
                          {"item": "油锅", "confidence": "中", "score": 0.5}]}
    snap = copy.deepcopy(shared)
    log = tmp_path / "u4.jsonl"
    sinks, calls = _spy()
    rep = patrol(lambda t: "f.jpg", lambda f: shared, sinks,
                 log_path=str(log), targets=[KITCHEN_TARGETS[0]])
    assert shared == snap                        # 共享缓存不被污染
    assert rep["abnormal"] == ["灶台"]
    ev = read_events(log)[0]
    assert ev["hazard"] == "油锅" and ev["score"] == 0.5
    assert set(ev["actions"]) == set(ACTIONS["mid"])
    assert verify_chain(log)["ok"] is True


def test_u4_parse_verdict_with_unhashable_confidence_degrades(tmp_path):
    raw = json.dumps({
        "scene": "灶台", "normal": False,
        "appliances": [{"name": "燃气灶", "state": "running", "confidence": []}],
        "hazards": [{"item": "干烧", "confidence": {}}],
    }, ensure_ascii=False)
    v = parse_verdict(raw)
    assert v["hazards"][0]["score"] == 0.0
    assert v["appliances"][0]["confidence"] == ""
    log = tmp_path / "u4p.jsonl"
    rep = patrol(lambda t: "f.jpg", lambda f: v, _spy()[0],
                 log_path=str(log), targets=[KITCHEN_TARGETS[0]])
    assert rep["points"] == 1 and rep["abnormal"] == ["灶台"]
    assert verify_chain(log)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# U5 · 推送动作诚实账
# ══════════════════════════════════════════════════════════════════════

def _high_event():
    return Event(ts=1.0, source="patrol", position="kitchen", scene="s",
                 hazard="明火离人", confidence="高", score=0.95)


def test_u5_false_push_not_counted_none_and_true_still_counted():
    seen = []
    ev = _high_event()
    done = arun(ev, {"screen_alert": seen.append,
                     "voice_callout": seen.append,
                     "push": lambda m: False})
    assert done == ["screen_alert", "voice_callout"]
    done_none = arun(ev, {"screen_alert": lambda m: None,
                          "voice_callout": lambda m: None,
                          "push": lambda m: None})
    assert done_none == ACTIONS["high"]          # 传统 lambda sink 兼容
    done_true = arun(ev, {"screen_alert": lambda m: None,
                          "voice_callout": lambda m: None,
                          "push": lambda m: True})
    assert done_true == ACTIONS["high"]


def test_u5_push_sink_returns_bool_and_failure_excluded(monkeypatch):
    for var in ("WX_CHANNEL", "WX_SENDKEY", "WXPUSHER_APP_TOKEN", "WXPUSHER_UID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    sink = push_sink()
    assert sink("x") is False
    done = arun(_high_event(), {"screen_alert": lambda m: None,
                                "voice_callout": lambda m: None,
                                "push": sink})
    assert done == ["screen_alert", "voice_callout"]

    monkeypatch.setenv("WX_SENDKEY", "TESTKEY")
    orig = notifier._post
    try:
        notifier._post = lambda url, payload: 200
        ok_sink = push_sink(channel="serverchan")
        assert ok_sink("x") is True
        assert "push" in arun(_high_event(), {"push": ok_sink})

        notifier._post = lambda url, payload: (_ for _ in ()).throw(
            RuntimeError("network down"))
        bad_sink = push_sink(channel="serverchan")
        assert bad_sink("x") is False
        assert "push" not in arun(_high_event(), {
            "screen_alert": lambda m: None, "push": bad_sink})
    finally:
        notifier._post = orig


def test_u5_patrol_danger_event_does_not_claim_unconfigured_push(tmp_path, monkeypatch):
    for var in ("WX_CHANNEL", "WX_SENDKEY", "WXPUSHER_APP_TOKEN", "WXPUSHER_UID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    now = time.time()
    state = KitchenState(mode="away", stove_hot=0.95, person_present=False,
                         away_since=now - 120, updated_ts=now, last_risk="safe")
    log = tmp_path / "u5.jsonl"
    screen, voice, push = [], [], []
    sinks = {"screen_alert": screen.append, "voice_callout": voice.append,
             "push": push_sink()}
    rep = patrol(lambda t: t["id"], _all_normal_analyze(False), sinks,
                 log_path=str(log), state=state, mode="away")
    assert rep["risk"] == "danger"
    ev = [e for e in read_events(log) if e["verdict"].get("risk") == "danger"][0]
    assert ev["actions"] == ["screen_alert", "voice_callout"]
    assert screen and voice and push == []       # 未配置推送：没发，也不记账
    assert "一切正常" not in rep["summary"]


# ══════════════════════════════════════════════════════════════════════
# U6 · 密钥边界：本机/局域网端点绝不带 MAP Key
# ══════════════════════════════════════════════════════════════════════

class _Resp:
    def __init__(self, payload: bytes):
        self._b = io.BytesIO(payload)

    def __enter__(self):
        return self._b

    def __exit__(self, *a):
        self._b.close()
        return False


def _ok(content: str) -> bytes:
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode()


def test_u6_local_and_lan_endpoints_never_get_api_key(monkeypatch):
    monkeypatch.setenv("MAP_API_KEY", "sk-secret")
    for url in ("http://127.0.0.1:8081/v1/chat/completions",
                "http://localhost:8081/v1", "http://[::1]:8081/v1",
                "http://pinecam.local:8081/v1", "http://192.168.31.29:8081/v1",
                "http://10.0.0.5/v1", "http://172.16.0.2/v1"):
        assert settings.is_local_endpoint(url)
        assert "Authorization" not in settings.api_headers(url), url
    assert not settings.is_local_endpoint("https://api.modelbest.cn/v1")
    assert settings.api_headers("https://api.modelbest.cn/v1")["Authorization"] == \
        "Bearer sk-secret"
    # 兼容旧调用：不传 URL 时仍按旧口径带 Key（显式自管请求头的调用方）
    assert settings.api_headers()["Authorization"] == "Bearer sk-secret"


def test_u6_vision_and_cooking_requests_drop_key_for_local_keep_for_remote(monkeypatch):
    monkeypatch.setenv("MAP_API_KEY", "sk-secret")
    seen = []

    def fake_urlopen(req, timeout=120):
        seen.append(req.get_header("Authorization"))
        content = ('{"scene":"厨房","person_present":true,"appliances":[],'
                   '"hazards":[],"normal":true,"summary":"ok"}')
        return _Resp(_ok(content))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    local_chat = "http://127.0.0.1:8081/v1/chat/completions"
    analyze_image(IMG, api=local_chat, model="m")
    assert seen[-1] is None                       # 本机 llama 不收 Key

    _ask_vision(IMG, "p", "http://127.0.0.1:8081/v1", "m", 100, 0.0, 5)
    assert seen[-1] is None

    analyze_image(IMG, api="https://api.modelbest.cn/v1", model="MiniCPM-V-4.7-1B")
    assert seen[-1] == "Bearer sk-secret"         # 官方 MAP 仍正常鉴权

    _ask_vision(IMG, "p", "https://api.modelbest.cn/v1",
                "MiniCPM-V-4.7-1B", 100, 0.0, 5)
    assert seen[-1] == "Bearer sk-secret"