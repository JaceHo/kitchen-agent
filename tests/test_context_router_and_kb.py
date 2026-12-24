#!/usr/bin/env python3
"""上下文路由 + L1.5 可检索常识库 + 日志回放评测回归。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import context_router, culinary_tips  # noqa: E402
from scripts.eval_voice_router import replay  # noqa: E402

RIB = {"name": "冬瓜排骨汤", "steps": ["排骨焯水", "加姜片热水炖30分钟"]}


def test_truncated_and_elliptical_step_questions_escalate():
    for text in ("呃，排骨焯水用什。", "排骨焯水的水。", "这个水用什么水？"):
        d = context_router.decide(text, step="排骨焯水", dish="冬瓜排骨汤",
                                  in_dialog_window=True)
        assert d["escalate"] is True, (text, d)
        assert d["step_overlap"] is True, (text, d)
        assert d["asr_conf_source"] == "proxy"


def test_noise_samples_never_escalate():
    for text in ("I.", "嗯。", "13。", "本案些。", "发问。", "吧。"):
        d = context_router.decide(text, step="排骨焯水", dish="冬瓜排骨汤",
                                  in_dialog_window=True)
        assert d["escalate"] is False, (text, d)
    for text in ("I.", "嗯。", "13。", "吧。"):
        d = context_router.decide(text, step="排骨焯水", dish="冬瓜排骨汤",
                                  in_dialog_window=True)
        assert d["noise_like"] is True, (text, d)


def test_off_context_fragment_low_score_and_not_directed_blocks_escalate():
    d = context_router.decide("你能看到我的在。", step="排骨焯水",
                              dish="冬瓜排骨汤", in_dialog_window=True)
    assert d["escalate"] is False and d["score"] < 0.55
    d2 = context_router.decide("排骨焯水用什。", step="排骨焯水",
                               dish="冬瓜排骨汤", in_dialog_window=False,
                               manual=False)
    assert d2["escalate"] is False


def test_provided_asr_confidence_changes_score_and_manual_directed():
    hi = context_router.decide("这个能定时吗？", step="排骨焯水",
                               dish="冬瓜排骨汤", confidence=0.95,
                               in_dialog_window=True)
    lo = context_router.decide("这个能定时吗？", step="排骨焯水",
                               dish="冬瓜排骨汤", confidence=0.1,
                               in_dialog_window=True)
    assert hi["escalate"] is True and hi["asr_conf_source"] == "provided"
    assert lo["escalate"] is False and lo["score"] < hi["score"]
    manual = context_router.decide("排骨焯水用什。", step="排骨焯水",
                                   in_dialog_window=False, manual=True)
    assert manual["escalate"] is True


def test_kb_is_searchable_and_covers_common_kitchen_topics():
    assert culinary_tips.kb_size() >= 25
    cases = [
        ("排骨焯水", "排骨焯水放什么？", "姜片"),
        ("炒青菜", "炒青菜怎么炒才不发黄？", "大火"),
        ("煎鱼", "煎鱼怎么不破皮？", "擦干水分"),
        ("炒豆角", "豆角要炒到什么样才安全？", "炒熟焖透"),
        ("蒸米饭", "米饭放多少水？", "1:1.2"),
        ("煮饺子", "煮饺子怎么不破？", "点一点凉水"),
    ]
    for step, text, expect in cases:
        ans = culinary_tips.answer_step_tip(
            text, {"name": step, "steps": [step]}, 1, False)
        assert ans and ans.get("source") == "kb", (text, ans)
        assert expect in ans["voice"], (text, ans)
        assert "没听懂" not in ans["voice"]


def test_kb_does_not_hijack_unrelated_or_duration_questions():
    recipe = {"name": "冬瓜排骨汤", "steps": ["排骨焯水"]}
    assert culinary_tips.answer_step_tip("今天天气怎么样", recipe, 1) is None
    assert culinary_tips.answer_step_tip("排骨焯水要多久？", recipe, 1) is None


def test_duration_anchor_handles_truncated_duration_question():
    recipe = {"name": "辣炒鱿鱼", "steps": ["将料酒、水和姜放入主锅，煮沸", "加入鱿鱼，烹煮"]}
    assert culinary_tips.is_step_duration_question(
        "你你这需要多做多久？", recipe, 2, False) is True


def test_replay_eval_runs_on_real_like_events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    evs = [
        {"ts": 1.0, "event": "recipe_start", "dish": "冬瓜排骨汤"},
        {"ts": 1.1, "event": "resume_saved", "dish": "冬瓜排骨汤", "idx": 1},
        {"ts": 2.0, "event": "voice_cook_cmd", "text": "呃，排骨焯水用什。",
         "source": "ambient", "idx": 1, "done": False},
        {"ts": 3.0, "event": "voice_cook_cmd", "text": "嗯，这一步需要多久？",
         "source": "ambient", "idx": 1, "done": False, "qa": True,
         "intent": "step_time"},
        {"ts": 4.0, "event": "voice_cook_cmd", "text": "I.",
         "source": "ambient", "idx": 1, "done": False},
        {"ts": 5.0, "event": "voice_cook_cmd", "text": "这个能定时吗？",
         "source": "ambient", "idx": 1, "done": False},
        {"ts": 6.0, "event": "voice_ignored_noise", "text": "I.",
         "source": "ambient", "idx": 1, "done": False},
    ]
    p.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in evs),
                 encoding="utf-8")
    report = replay(str(p))
    assert report["summary_all"]["samples"] == 5
    assert report["summary_all"]["answer_rate"] == 1.0
    assert report["summary_all"]["false_escalation_rate"] == 0.0
    assert report["summary_all"]["repair_rate"] == 1.0
    assert report["summary_all"]["latency_ms"]["p50"] >= 0.0

def test_ui_context_only_truncated_question_auto_escalates_omni(tmp_path):
    """非正则枚举、但上下文路由判断为问句的截短输入（is_open_question=False）
    在烹饪对话窗里手动提问且 L1/L2/L1.5 未命中时，直接升级 Omni 而不反问。"""
    import queue
    import time
    from kitchen import board_ui, recipe_qa
    sys.path.insert(0, str(ROOT / "tests"))
    import test_recipe_voice_sota_p0_p1 as fx

    text = "这个能定时吗？"
    assert recipe_qa.is_open_question(text) is False
    ui, touch = fx._make_ui()
    fx._recipe_ready(ui)
    ui.omni_available = True
    touch.events = fx._press(ui.button_rects()["recipe_step"])
    spoken, started = [], []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 21, "mode": "inline"}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            touch.events.extend(fx._press(ui.button_rects()["voice_btn"]))
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        return bool(started)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **fx._base_kwargs(
            tmp_path, live_frame_fn=live,
            listen_fn=lambda on_tick=None: text,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, f"上下文截短问句应自动升级 Omni; events={fx._events(tmp_path)}; spoken={spoken}"
    evs = fx._events(tmp_path)
    req = [e for e in evs if e["event"] == "voice_ai_request"]
    assert req and req[0].get("trigger") == "context_auto", req
    assert req[0].get("route_escalate") is True
    assert not any("没听懂" in s for s in spoken), spoken


def test_anchored_cooking_question_escalates_after_dialog_window():
    """烹饪模式中 30s 接力窗过期，带当前步骤锚定的问句仍应升级 Omni；
    无步骤/菜名锚定的闲聊与噪声仍不升级。"""
    step = "生核桃仁摆入平盘摊开，微波炉高火烘30秒翻面再10秒至熟透，晾凉变脆"
    for text in ("在翻那微波炉不是封闭的吗？这在。",
                 "封闭的吗？可再停下来取出来再翻面。"):
        d = context_router.decide(text, step=step, dish="琥珀核桃仁",
                                  in_dialog_window=False, cooking_mode=True)
        assert d["escalate"] is True and d["anchored_escalate"] is True, (text, d)
        assert "anchored_cooking_question" in d["reasons"]
    # 非问句碎片 / 噪声 / 无锚定闲聊不升级
    for text in ("微波炉30秒。", "微波炉30秒再翻面，微波炉不是。", "I."):
        d = context_router.decide(text, step=step, dish="琥珀核桃仁",
                                  in_dialog_window=False, cooking_mode=True)
        assert d["escalate"] is False, (text, d)
    d = context_router.decide("这个能定时吗？", step=step, dish="琥珀核桃仁",
                              in_dialog_window=False, cooking_mode=True)
    assert d["escalate"] is False and d["anchored_escalate"] is False


def test_ui_ambient_anchored_question_escalates_without_dialog_window(tmp_path):
    import queue
    import time
    from kitchen import board_ui, recipe_qa
    sys.path.insert(0, str(ROOT / "tests"))
    import test_recipe_voice_sota_p0_p1 as fx

    text = "下锅不是要先热锅吗？"
    assert recipe_qa.is_open_question(text) is False
    ui, touch = fx._make_ui()
    fx._recipe_ready(ui)
    ui.omni_available = True
    touch.events = fx._press(ui.button_rects()["recipe_step"])
    q = queue.Queue()
    spoken, started = [], []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": True, "session_id": 22, "mode": "inline"}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            ui.cook_voice_until = 0.0
            q.put(text)
            state["sent"] = True
        return None

    def done():
        if time.time() - state["t0"] > 8.0:
            return True
        return bool(started)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **fx._base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, f"环境声中的步骤锚定问句应升级 Omni; events={fx._events(tmp_path)}"
    req = [e for e in fx._events(tmp_path) if e["event"] == "voice_ai_request"]
    assert req and req[0].get("trigger") == "context_auto", req
    assert "anchored_cooking_question" in str(req[0].get("route_reasons") or ""), req
    assert not any("没听懂" in s for s in spoken), spoken


def test_ui_context_auto_handoff_is_suppressed_stays_in_zaoling(tmp_path):
    """环境噪声误触发的 context_auto 即使 Omni 失败返回 handoff，也不能把
    前屏切到预装 MiniCPM-o 应用；留在灶灵 UI 并记 omni_handoff_suppressed。"""
    import time
    from kitchen import board_ui
    sys.path.insert(0, str(ROOT / "tests"))
    import test_recipe_voice_sota_p0_p1 as fx

    ui, touch = fx._make_ui()
    fx._recipe_ready(ui)
    ui.omni_available = True
    touch.events = fx._press(ui.button_rects()["recipe_step"])
    started, spoken = [], []
    state = {"sent": False, "t0": time.time()}

    def start_fn(ctx):
        started.append(dict(ctx))
        return {"ok": False, "handoff": "map_omni_cam2",
                "reason": "InvalidStatus: HTTP 404"}

    def live():
        if ui.cook is not None and ui.cook_step and not state["sent"]:
            touch.events.extend(fx._press(ui.button_rects()["voice_btn"]))
            state["sent"] = True
        return None

    def done():
        return time.time() - state["t0"] > 8.0 or bool(started)

    rep = board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **fx._base_kwargs(
            tmp_path, live_frame_fn=live,
            listen_fn=lambda on_tick=None: "土地对住在阶价的意味着啥伤。",
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=lambda: None,
        ),
    )
    assert started, f"应触发自动升级; events={fx._events(tmp_path)}"
    assert not (isinstance(rep, dict) and rep.get("handoff_app")), rep
    evs = fx._events(tmp_path)
    assert any(e["event"] == "omni_handoff_suppressed"
               and e.get("trigger") == "voice_auto" for e in evs), evs
    assert not any(e["event"] == "omni_fallback_handoff" for e in evs), evs
