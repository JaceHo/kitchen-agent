#!/usr/bin/env python3
"""第二十轮 dev 刁钻测试（X1–X6）：跨层输入形状、时序脏值与配置大小写。

X1 感知融合：简单适配器把单条视觉/音频 dict 直接传给 fuse（非 list），
   旧实现把它拆成键名逐字跳过（或 int 直接 TypeError）→ 证据丢失/巡检崩
X2 推荐/盘点/口播：top_k=inf、max_q=inf、avoid_tags=3、available=123、
   seen=5、fmt_duration(inf) 等脏入口不得 OverflowError/TypeError
X3 做菜会话/菜谱恢复：菜谱源给 None/字符串（而非 dict）时，
   dish_name/start/to_dict/restore 不得在 .get 处 AttributeError
X4 每日简报：render_briefing(risk="DANGER"/" danger ") 旧实现落入 safe
   分支；未知/脏 risk 不得说「一切正常」；since_ts 传 "0"/"bad"/NaN 不得崩
X5 推送配置：WX_CHANNEL / channel / 密钥带大小写或首尾空白时，旧实现
   静默返回 False，用户以为推送发出（实际告警丢失）
X6 状态机时序：update_state/acknowledge/risk_level/evolved 遇 ts="bad"/
   NaN/Inf 不得 TypeError 或把 NaN 写进 updated_ts 让灶热永不衰减
"""
from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kitchen import notifier  # noqa: E402
from kitchen.briefing import daily_summary, render_briefing  # noqa: E402
from kitchen.cooking import (  # noqa: E402
    CookSession,
    dish_name,
    fmt_duration,
    inventory_questions,
    recommend,
    recommend_or_tell,
)
from kitchen.events import Event, append_event  # noqa: E402
from kitchen.perception import fuse, to_state_inputs  # noqa: E402
from kitchen.state import (  # noqa: E402
    ACK_SEC,
    KitchenState,
    acknowledge,
    risk_level,
    update_state,
)


# ---------- X1 感知融合：单条 dict / 脏容器 ----------

def test_x1_single_vision_dict_is_fused_not_dropped():
    ev = {"name": "燃气灶", "state": "running",
          "evidence": "蓝色火焰", "confidence": "高"}
    out = fuse(ev, None)
    assert out["states"]["燃气灶"]["state"] == "running"
    assert out["hot"] == pytest.approx(0.95)
    assert out["confidence"] == "高"
    hot, _ = to_state_inputs(out, False)
    assert hot == pytest.approx(0.95)            # 旧实现是 -1.0（被当无证据）


def test_x1_single_audio_dict_is_heard_but_not_hot():
    out = fuse([], {"kind": "sizzle", "confidence": "高"})
    assert [h["kind"] for h in out["heard"]] == ["sizzle"]
    assert out["cooking"] is True
    assert to_state_inputs(out, True)[0] == -1.0  # 音频仍只作旁证


@pytest.mark.parametrize("dirty", [5, 3.14, "x", object(), True])
def test_x1_dirty_container_returns_unknown_without_crash(dirty):
    out = fuse(dirty, dirty)
    assert out == {"states": {}, "heard": [], "hot": 0.0,
                   "cooking": False, "confidence": "unknown"}


def test_x1_tuple_and_mixed_list_still_work():
    v = ({"appliance": "电磁炉", "state": "warm", "confidence": "中"}, "坏条目")
    out = fuse(v, ({"kind": "hum", "confidence": "low"},))
    assert out["states"]["电磁炉"]["state"] == "warm"
    assert out["heard"][0]["hint"].startswith("电器风机")


# ---------- X2 推荐/盘点/口播：脏数值与非可迭代入口 ----------

def test_x2_recommend_and_questions_inf_params_fall_back():
    assert recommend(["西红柿", "鸡蛋"], top_k=float("inf"))
    assert recommend(["西红柿", "鸡蛋"], top_k=float("inf")) == \
        recommend(["西红柿", "鸡蛋"], top_k=2)
    qs_inf = inventory_questions([], max_q=float("inf"))
    assert qs_inf == inventory_questions([], max_q=2)
    qs_per = inventory_questions([], max_q=1, per_q=float("inf"))
    assert qs_per == inventory_questions([], max_q=1, per_q=3)


def test_x2_dirty_avoid_tags_and_available_do_not_crash():
    assert len(recommend(["西红柿", "鸡蛋"], avoid_tags=3)) >= 1
    assert len(recommend(["西红柿", "鸡蛋"], avoid_tags={"辣"})) >= 1
    assert recommend(123) == []
    out = recommend_or_tell(123)
    assert out["dishes"] == [] and "还没看到食材" in out["message"]
    # 原有单值/别名口径保持
    assert recommend_or_tell("鸡蛋")["dishes"]
    assert len(recommend(["西红柿", "鸡蛋"], avoid_tags="家常菜")) >= 1


def test_x2_inventory_questions_dirty_seen_and_fmt_duration_inf():
    assert inventory_questions(seen=5) == inventory_questions(seen=None)
    assert inventory_questions("鸡蛋") == inventory_questions(["鸡蛋"])
    assert fmt_duration(float("inf")) == "inf秒"
    assert fmt_duration(90) == "1分30秒"


# ---------- X3 做菜会话与菜谱恢复：非 dict 菜谱 ----------

class _Sinks:
    def __init__(self):
        self.voice = []
        self.screen = []

    def __call__(self):
        return {"voice": self.voice.append, "screen": self.screen.append}


def test_x3_cook_session_none_dish_starts_and_finishes():
    s = CookSession(None, _Sinks()())
    out = s.start(now=1000.0)
    assert "这道菜" in out["voice"] and "0步" in out["voice"] and "15分钟" in out["voice"]
    assert s.to_dict()["name"] == "这道菜"
    done = s.next(now=1001.0)
    assert done["done"] is True and "这道菜做好了" in done["voice"]


def test_x3_cook_session_string_dish_uses_name():
    s = CookSession("  番茄炒蛋  ", _Sinks()())
    out = s.start(now=1000.0)
    assert "番茄炒蛋" in out["voice"] and s.to_dict()["name"] == "番茄炒蛋"


@pytest.mark.parametrize("bad", [None, "", "  ", 123, [], {"name": []}])
def test_x3_dish_name_dirty_returns_fallback(bad):
    assert dish_name(bad) == "这道菜"


def test_x3_restore_with_dirty_dishes_list_stays_safe():
    snap = {"name": "这道菜", "idx": 0, "done": False}
    s = CookSession.restore(snap, [None, 123], _Sinks()())
    assert s.to_dict()["name"] == "这道菜"
    assert s.start(now=1000.0)["voice"]


# ---------- X4 简报：风险等级大小写/脏值与 since_ts 脏值 ----------

@pytest.fixture
def briefing_log(tmp_path):
    p = tmp_path / "events.jsonl"
    append_event(p, Event(ts=100.0, source="patrol", position="kitchen",
                          scene="x", hazard="明火", confidence="高", score=0.9))
    return p


@pytest.mark.parametrize("risk", ["DANGER", " danger ", "Danger"])
def test_x4_briefing_risk_case_and_spaces_still_danger(briefing_log, risk):
    summ = daily_summary(str(briefing_log))
    voice, screen = render_briefing(summ, risk=risk)
    assert "持续异常" in voice and "一切正常" not in voice
    assert screen.splitlines()[-1] == "状态：danger"


@pytest.mark.parametrize("risk", [None, "", "预警", "unsure", 3, "SAFE?"])
def test_x4_unknown_dirty_risk_never_says_all_normal(briefing_log, risk):
    summ = daily_summary(str(briefing_log))
    voice, screen = render_briefing(summ, risk=risk)
    assert "一切正常" not in voice
    assert "当前状态未知" in voice
    assert screen.splitlines()[-1] == "状态：unknown"


@pytest.mark.parametrize("since", ["0", "bad", float("nan"), "", object()])
def test_x4_since_ts_dirty_does_not_crash(briefing_log, since):
    # "0" 能正常当时间窗；不可用窗口回落为不限窗（至少不崩）
    summ = daily_summary(str(briefing_log), since_ts=since)
    assert summ["total"] == 1


def test_x4_since_ts_numeric_string_filters(briefing_log):
    assert daily_summary(str(briefing_log), since_ts="50")["total"] == 1
    assert daily_summary(str(briefing_log), since_ts="1000")["total"] == 0


# ---------- X5 推送配置：channel 大小写/空白与密钥清洗 ----------

def test_x5_channel_case_and_whitespace_normalized(monkeypatch):
    monkeypatch.setenv("WX_SENDKEY", "  KEY123\n")
    calls = []
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: calls.append((url, payload)) or {"code": 0})
    assert notifier.send_wechat(channel=" ServerChan ", title="t", content="c") is True
    assert calls[0][0] == "https://sctapi.ftqq.com/KEY123.send"
    assert "KEY123" in calls[0][0] and "\n" not in calls[0][0]


def test_x5_env_channel_case_and_whitespace(monkeypatch):
    monkeypatch.setenv("WX_CHANNEL", " SERVERCHAN ")
    monkeypatch.setenv("WX_SENDKEY", "K")
    monkeypatch.setattr(notifier, "_post", lambda url, payload: {"code": 0})
    assert notifier.send_wechat(title="t", content="c") is True


def test_x5_wxpusher_dirty_config_stripped_and_receipt(monkeypatch):
    calls = []
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", " TOKEN \n")
    monkeypatch.setenv("WXPUSHER_UID", " UID ")
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: calls.append(payload) or {"code": 1000})
    assert notifier.send_wechat(channel=" WxPusher ", title="t", content="c") is True
    assert calls[0]["appToken"] == "TOKEN" and calls[0]["uids"] == ["UID"]


def test_x5_whitespace_only_key_is_not_configured(monkeypatch):
    calls = []
    monkeypatch.setenv("WX_SENDKEY", "   ")
    monkeypatch.setattr(notifier, "_post",
                        lambda url, payload: calls.append(url) or {"code": 0})
    assert notifier.send_wechat(channel="serverchan", title="t", content="c") is False
    assert calls == []


# ---------- X6 状态机：脏时间戳与 NaN 衰减 ----------

@pytest.mark.parametrize("dirty_ts", ["bad", float("nan"), float("inf"),
                                      float("-inf"), object(), True])
def test_x6_update_state_dirty_ts_falls_back_to_finite_clock(dirty_ts):
    st = KitchenState(mode="home", stove_hot=0.9, person_present=False,
                      updated_ts=0, person_absent_since=0)
    now = time.time()
    out = update_state(st, 0.9, False, ts=dirty_ts, mode="away")
    assert math.isfinite(out.updated_ts) and out.updated_ts >= now - 5
    assert math.isfinite(out.away_since) and math.isfinite(out.person_absent_since)
    assert risk_level(out, ts=out.away_since + 31) == "danger"


def test_x6_update_state_numeric_string_ts_is_accepted():
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000, updated_ts=1000)
    out = update_state(st, 0.9, False, ts="1031")
    assert out.updated_ts == 1031.0
    assert out.away_since == 1000.0
    assert risk_level(out, ts=1031.0) == "danger"


def test_x6_evolved_and_ack_and_risk_survive_nan_ts():
    st = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                      away_since=1000, updated_ts=1000)
    for bad in ("bad", float("nan"), float("inf")):
        assert st.evolved(bad).stove_hot == pytest.approx(0.9)
        acked = acknowledge(st, ts=bad)
        assert math.isfinite(acked.acked_until)
        assert acked.acked_until > time.time() + ACK_SEC - 5
        # 不把 NaN 写进状态机，risk_level 也能给出等级
        assert risk_level(st, ts=bad) in ("safe", "warn", "danger")
    # 合法时钟仍正常衰减/确认
    assert st.evolved(1000.0 + 600).stove_hot == pytest.approx(0.5)
    assert acknowledge(st, ts=1000.0).acked_until == 1000.0 + ACK_SEC