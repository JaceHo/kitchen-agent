#!/usr/bin/env python3
"""语音模式三项用户反馈回归：
1) 「今天吃点啥」按菜品推荐回答，不再误答今日营养统计；
2) 用户语音整句经本地 ASR 实时上屏到右侧「你问」；
3) 顶栏「语音」按钮回到原始左侧次级位置与轻量样式，不占主模式 Tab 队列。
"""
from __future__ import annotations

import struct
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import board_ui, cooking, omni_realtime  # noqa: E402
from test_recipe_voice_sota_p0_p1 import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press,
)


def _frame(amp: int) -> bytes:
    return struct.pack("<1600h", *([amp] * 1600))


def test_dish_question_prompt_has_recommendation_rule_and_suggestions():
    ctx = {
        "page": "patrol",
        "voice_mode": True,
        "return_page": "patrol",
        "ingredients": ["鸡蛋", "番茄", "冬瓜", "排骨"],
        "dish_suggestions": ["番茄炒蛋", "冬瓜排骨汤"],
        "diet": "今天粗估吃了369千卡，蔬菜300克，蛋白质16克",
        "dish": "冬瓜排骨汤",
    }
    prompt = omni_realtime.build_system_prompt(ctx)
    assert "今天吃点啥" in prompt and "是在让你推荐菜" in prompt
    assert "不是问已经吃了什么" in prompt
    assert "不要回答营养摄入或今日饮食统计" in prompt
    assert "今日饮食记录（仅当用户明确问吃了什么/热量/营养时使用" in prompt
    assert "按现有食材和口味可推荐的菜：番茄炒蛋、冬瓜排骨汤" in prompt


def test_voice_mode_context_carries_local_dish_suggestions(tmp_path):
    ui, touch = _make_ui()
    ui.pool.clear()
    ui.add_ingredients(["鸡蛋", "番茄"], "camera")
    touch.events = _press(ui.button_rects()["voice_btn"])
    captured = []
    state = {"t0": time.time()}

    def start_fn(ctx):
        captured.append(dict(ctx))
        sid = 51
        ctx["on_event"](sid, "ready", {})
        return {"ok": True, "session_id": sid, "mode": "inline"}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: (bool(captured) and time.time() - state["t0"] > 0.1)
                          or time.time() - state["t0"] > 6.0,
        **_base_kwargs(
            tmp_path, voice_mode_button=True, first_use_guide=False,
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            listen_fn=lambda on_tick=None: "语音模式",
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert captured
    names = list(ui.pool.active_names())
    expect = [d["name"] for d in cooking.recommend_or_tell(
        names, top_k=3)["dishes"]]
    assert expect, "应能用鸡蛋+番茄本地推荐出菜"
    assert captured[0]["dish_suggestions"] == expect
    assert captured[0]["ingredients"] == names


def test_user_speech_tap_segments_utterance():
    tap = omni_realtime.UserSpeechTap(threshold=550.0)
    silence = _frame(0)
    speech = _frame(2500)
    assert tap.feed(silence) == []
    segs = []
    for _ in range(5):  # 0.5s 说话
        segs.extend(tap.feed(speech))
    for _ in range(6):  # 0.6s 静音后收句
        segs.extend(tap.feed(silence))
    assert len(segs) == 1
    assert len(segs[0]) >= 5 * 3200
    # 打断/播报期间 can_listen=False 会清空状态，不留半句
    tap.feed(speech * 3)
    assert tap.feed(speech, can_listen=False) == []
    assert tap.feed(silence * 8) == []


def test_user_speech_tap_short_noise_is_not_transcribed():
    tap = omni_realtime.UserSpeechTap(threshold=550.0)
    speech = _frame(2500)
    silence = _frame(0)
    segs = []
    segs.extend(tap.feed(speech))  # 仅 0.1s 噪声
    for _ in range(7):
        segs.extend(tap.feed(silence))
    assert segs == []


def test_realtime_engine_emits_user_text_and_filters_echo():
    got = []
    evt = threading.Event()

    def on_event(kind, payload):
        got.append((kind, dict(payload or {})))
        evt.set()

    eng = omni_realtime.RealtimeEngine(
        config=omni_realtime.OmniConfig(),
        frame_fn=lambda: None,
        audio_factory=lambda: None,
        on_event=on_event,
        user_asr_fn=lambda pcm: "今天吃点啥",
    )
    eng._transcribe_user_segment(_frame(2500) * 6)
    assert evt.wait(2.0)
    assert ("user_text", {"text": "今天吃点啥"}) in got

    # 助手回答文本被回声误收时不上屏为用户问题
    got.clear()
    evt.clear()
    eng._user_asr_busy = False
    eng._user_last_text = ""
    eng._text_buf = "今天吃点啥都行，冰箱里有鸡蛋和番茄。"
    eng._user_asr_fn = lambda pcm: "今天吃点啥都行"
    eng._transcribe_user_segment(_frame(2500) * 6)
    time.sleep(0.25)
    assert not any(k == "user_text" for k, _ in got)


def test_voice_user_text_updates_question_and_renders_live(tmp_path):
    ui, touch = _make_ui()
    ui.omni_available = True
    ui.pool.clear()
    ui.add_ingredients(["鸡蛋", "番茄"], "camera")
    touch.events = _press(ui.button_rects()["voice_btn"])
    state = {"t0": time.time()}

    def start_fn(ctx):
        sid = 52
        ctx["on_event"](sid, "ready", {})
        ctx["on_event"](sid, "text", {"text": "我在，你说。"})
        # MAP 不返回用户转写；本地 ASR 回传后右侧「你问」必须实时更新并清掉旧答
        ctx["on_event"](sid, "user_text", {"text": "今天吃点啥"})
        ctx["on_event"](sid, "text", {"text": "推荐番茄炒蛋或蒸蛋。"})
        return {"ok": True, "session_id": sid, "mode": "inline"}

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: (ui.omni_question == "今天吃点啥"
                           and ui.omni_reply == "推荐番茄炒蛋或蒸蛋。")
                          or time.time() - state["t0"] > 6.0,
        **_base_kwargs(
            tmp_path, voice_mode_button=True, first_use_guide=False,
            sinks={"voice_callout": lambda m: None, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert ui.omni_question == "今天吃点啥"
    assert ui.omni_reply == "推荐番茄炒蛋或蒸蛋。"
    ui.render()
    texts = [t[2] for t in ui._canvas.texts]
    assert "你问" in texts and "灶灵回答" in texts
    q_y = min(t[1] for t in ui._canvas.texts if "今天吃点啥" in t[2])
    a_y = min(t[1] for t in ui._canvas.texts if "推荐番茄炒蛋" in t[2])
    assert q_y < a_y
    evs = _events(tmp_path)
    assert any(e.get("event") == "omni_user_text"
               and e.get("text") == "今天吃点啥" for e in evs)


def test_voice_button_keeps_original_secondary_position_and_light_style():
    ui, _ = _make_ui()
    ui.page = "patrol"
    rects = ui.button_rects()
    w = ui.w
    assert rects["voice_btn"] == (w - 472, 4, 112, 44)
    assert rects["tab_patrol"] == (w - 336, 4, 84, 44)
    assert rects["tab_recipe"] == (w - 246, 4, 84, 44)
    ui.render()
    assert any(r[:4] == (w - 472, 4, 112, 44)
               and r[4] == board_ui.CARD_LIGHT for r in ui._canvas.rects)
    voice_text = [t for t in ui._canvas.texts if t[2] == "语音"]
    assert voice_text and voice_text[0][3] == board_ui.BLUE
    # 有记录页时：巡检/烹饪/记录三 Tab，语音按钮仍在原位、仍为轻量样式
    ui.audit_path = "/tmp/audit.jsonl"
    rects2 = ui.button_rects()
    assert rects2["voice_btn"] == (w - 472, 4, 112, 44)
    assert rects2["tab_audit"] == (w - 216, 4, 54, 44)
    # 语音模式激活：按钮保持原位，仅高亮、不带 ON 角标
    ui.omni_state = "active"
    ui.omni_status = "正在听你说…"
    rects3 = ui.button_rects()
    assert rects3["voice_btn"] == (w - 472, 4, 112, 44)
    assert {"tab_patrol", "tab_recipe", "tab_audit", "omni_stop"} <= set(rects3)
    ui.render()
    assert any(r[:4] == (w - 472, 4, 112, 44)
               and r[4] == board_ui.ACCENT for r in ui._canvas.rects)
    assert not any(t[2] == "ON" for t in ui._canvas.texts)
