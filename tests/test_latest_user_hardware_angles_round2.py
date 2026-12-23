#!/usr/bin/env python3
"""当前最新用户使用 case · 第二轮六角度真硬件声学回环（dev mode）。

承接 `test_latest_user_hardware_angles.py`（N1-N6），本轮专挑新近功能与
口令歧义、时间/故障边界，不与第一轮或现有 H/C/E/F/G 套件重复：

  P1 用户时序/厨房时序：做菜第 1 步真语音「暂停计时」→ 冻结剩余 →
       真语音「我回来了」不得误恢复 → 真语音「恢复计时」按剩余继续 →
       暂停期间不响、恢复后按剩余秒数只响一次；事件/审计完整
  P2 用户时序/语义边界：真语音裸「暂停」只停播不暂停计时；裸「继续」
       只推进下一步不恢复计时；第 1 步计时仍按原锚点响一次，第 2 步正常
  P3 场景/故事/用户旅程：连续真语音「换一道类似的」5 次轮换耗尽 →
       第 6 次诚实拒绝且不污染审计 → 真语音「换一道」仍走普通换菜；
       全程零推荐/VLM/识别模型调用
  P4 场景/故事/厨房时序：mock 视觉核验判定「画面不一致」并写审计/提示，
       真语音「下一步」仍由用户主导推进（不卡死、不被视觉否决）；视觉只在
       状态变化的步骤触发，不每个 tick 重复跑模型
  P5 用户时序/系统时序：跨夜断电（cook_saved_at 25 小时前）真语音查询
       「上次做到哪了」给出保守“先确认食材和火候”提示、不静默作废；
       真语音「继续做」恢复并记录 stale/age_bucket，快照文件保留
  P6 系统时序/故障注入：异步视觉 mock 抛异常时主循环不崩，错误转结构化
       visual_verify/error 并写审计；用户真语音「下一步」继续推进；
       不重复调用远端模型（除确定性 mock）

链路：用户口述 → macOS `say` → Mac mini Speakers → 空气 → UGREEN USB 麦克风
→ 真 SenseVoiceSmall ONNX ASR → ZaoLing 主循环。
VLM 识别、推荐、视觉核对等其余模型全部确定性 mock；不调用远端服务。
"""
from __future__ import annotations

import json
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import (  # noqa: E402
    audit_log, board_ui, continuity, cooking, interaction,
)
from test_current_hardware_angles import acoustic  # noqa: E402,F401
from test_hardware_dev_angles import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)
from test_latest_user_hardware_angles import (  # noqa: E402
    DISH_POTATO, DISH_TOMATO_EGG, _audit_action_count, _drive, _say,
)

REAL_NAME = "西红柿炒鸡蛋"


def _real_recipe() -> dict:
    return next(dict(r) for r in cooking.load_recipes()
                if r.get("name") == REAL_NAME)


def _has_event(tmp_path, event: str, **fields) -> bool:
    for e in _events(tmp_path):
        if e.get("event") != event:
            continue
        if all(e.get(k) == v for k, v in fields.items()):
            return True
    return False


def _run_loop(tmp_path, ui, *, live_fn, done, extra=None, timeout=15.0, q=None):
    q = q if q is not None else queue.Queue()
    spoken: list[str] = []
    t0 = time.time()

    def _done():
        return time.time() - t0 > timeout or done(ui, spoken, q)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True}, need_exit=_done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live_fn, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            **(extra or {}),
        ),
    )
    return spoken, q


# ══════════════════════════════════════════════════════════════════════
# P1 · 用户时序/厨房时序：真语音暂停/我回来了/恢复，冻结剩余秒数
# ══════════════════════════════════════════════════════════════════════
def test_p1_voice_pause_wake_does_not_resume_then_resume_remaining_real_asr(tmp_path, acoustic):
    pause_h = _say(acoustic, "暂停计时", "p1_pause")
    wake_h = _say(acoustic, "我回来了", "p1_wake")
    resume_h = _say(acoustic, "恢复计时", "p1_resume")
    assert interaction.is_timer_pause_request(pause_h) is True
    assert interaction.is_timer_resume_request(wake_h) is False
    assert interaction.is_timer_resume_request(resume_h) is True

    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 4, "say": "该翻面了"}]
    ui, touch = _make_ui()
    _recipe_ready(ui, [dish], ingredients=["西红柿", "鸡蛋"])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "phase": 0, "pause_at": 0.0, "wake_at": 0.0,
          "resume_at": 0.0, "paused_after_wake": None, "rem_before_resume": 0.0,
          "fired_at": 0.0, "fired_before_resume": False, "fired_at_first": 0.0}

    def live():
        if ui.cook is not None and 1 in ui.cook._fired and st["resume_at"] == 0.0:
            st["fired_before_resume"] = True
            st["fired_at_first"] = time.time()
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = time.time()
        now = time.time()
        if (st["started_at"] and st["phase"] == 0
                and now - st["started_at"] >= 0.9):
            q.put(pause_h)
            st["pause_at"] = now
            st["phase"] = 1
        if (st["phase"] == 1 and _has_event(tmp_path, "cook_timer_pause", ok=True)
                and now - st["pause_at"] >= 0.7):
            q.put(wake_h)
            st["wake_at"] = now
            st["phase"] = 2
        if st["phase"] == 2 and now - st["wake_at"] >= 0.7:
            view = ui.cook.timer_view() if ui.cook is not None else {}
            st["paused_after_wake"] = view.get("state") == "paused"
            st["rem_before_resume"] = float(view.get("remaining") or 0.0)
            q.put(resume_h)
            st["resume_at"] = now
            st["phase"] = 3
        if (st["phase"] == 3 and ui.cook is not None
                and 1 in ui.cook._fired and st["fired_at"] == 0.0):
            st["fired_at"] = now
        return None

    def _done(u, sp, qq):
        ok = (st["phase"] == 3 and u.cook is not None
              and 1 in u.cook._fired and any("该翻面了" in x for x in sp))
        if ok and st["fired_at"] == 0.0:
            st["fired_at"] = time.time()
        return ok

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=16.0, done=_done,
    )
    assert st["phase"] == 3 and not st["fired_before_resume"], st
    assert st["paused_after_wake"] is True, "「我回来了」不能误恢复暂停中的计时"
    assert 2.0 <= st["rem_before_resume"] <= 3.9, st
    assert st["fired_at"] - st["resume_at"] >= 2.0, st
    assert ui.cook is not None and ui.cook._fired == {1}
    ev = _events(tmp_path)
    pause_ev = [e for e in ev if e.get("event") == "cook_timer_pause"]
    assert len(pause_ev) == 1 and pause_ev[0]["ok"] is True
    assert pause_ev[0]["reason"] == "paused"
    assert 2.0 <= float(pause_ev[0]["remaining"]) <= 3.9, pause_ev[0]
    resume_ev = [e for e in ev if e.get("event") == "cook_timer_resume"]
    assert len(resume_ev) == 1 and resume_ev[0]["ok"] is True
    assert resume_ev[0]["reason"] == "resumed"
    assert 2.0 <= float(resume_ev[0]["remaining"]) <= 3.9, resume_ev[0]
    timer_ev = [e for e in ev if e.get("event") == "cook_timer"]
    assert len(timer_ev) == 1 and timer_ev[0]["fired"] == [1]
    assert any("暂停" in x for x in spoken), spoken
    assert any("继续计时" in x or "接着走" in x for x in spoken), spoken
    assert any("计时到了" in x and "该翻面了" in x for x in spoken), spoken
    audits = audit_log.read_audit(tmp_path / "audit.jsonl")
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True
    assert sum(1 for a in audits if a.get("kind") == "cook"
               and a.get("action") == "timer_pause") == 1
    assert sum(1 for a in audits if a.get("kind") == "cook"
               and a.get("action") == "timer_resume") == 1


# ══════════════════════════════════════════════════════════════════════
# P2 · 用户时序/语义边界：裸「暂停」只停播，裸「继续」只下一步
# ══════════════════════════════════════════════════════════════════════
def test_p2_bare_pause_stops_speech_not_timer_and_bare_continue_nexts_real_asr(tmp_path, acoustic):
    stop_h = _say(acoustic, "暂停", "p2_stop")
    cont_h = _say(acoustic, "继续", "p2_continue")
    assert interaction.is_stop_request(stop_h) is True
    assert interaction.is_timer_pause_request(stop_h) is False
    assert interaction.is_timer_resume_request(cont_h) is False
    assert cooking.parse_command(cont_h)[0] == "next", cooking.parse_command(cont_h)

    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 4, "say": "该翻面了"}]
    ui, touch = _make_ui()
    _recipe_ready(ui, [dish], ingredients=["西红柿", "鸡蛋"])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "phase": 0, "stop_at": 0.0,
          "state_after_stop": None, "fired_at": 0.0, "cont_at": 0.0}

    def live():
        now = time.time()
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = now
        if (st["started_at"] and st["phase"] == 0
                and now - st["started_at"] >= 0.45):
            q.put(stop_h)
            st["stop_at"] = now
            st["phase"] = 1
        if (st["phase"] == 1 and st["state_after_stop"] is None
                and _has_event(tmp_path, "voice_stop", text=stop_h)
                and now - st["stop_at"] >= 0.25):
            st["state_after_stop"] = ui.cook.timer_view().get("state")
        if (ui.cook is not None and 1 in ui.cook._fired
                and st["fired_at"] == 0.0):
            st["fired_at"] = now
        if (st["fired_at"] and st["phase"] == 1
                and now - st["fired_at"] >= 0.35):
            q.put(cont_h)
            st["cont_at"] = now
            st["phase"] = 2
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=15.0,
        done=lambda u, sp, qq: (
            st["phase"] == 2 and u.cook is not None and u.cook.idx == 2
            and any("第2步" in x for x in sp)),
    )
    assert st["phase"] == 2 and st["state_after_stop"] == "running", st
    assert st["fired_at"] > 0 and st["fired_at"] - st["started_at"] >= 3.5, st
    assert ui.cook is not None and ui.cook.idx == 2 and not ui.cook.done
    assert ui.cook_step == ui.dishes[0]["steps"][1]
    ev = _events(tmp_path)
    stop_ev = [e for e in ev if e.get("event") == "voice_stop"]
    assert len(stop_ev) == 1 and stop_ev[0]["text"] == stop_h
    assert not any(e.get("event") == "cook_timer_pause" for e in ev), \
        "裸「暂停」不能被当成计时暂停"
    assert not any(e.get("event") == "cook_timer_resume" for e in ev), \
        "裸「继续」不能被当成恢复计时"
    assert len([e for e in ev if e.get("event") == "cook_timer"]) == 1
    cmd = [e for e in ev if e.get("event") == "voice_cook_cmd"]
    assert cmd and cmd[-1]["text"] == cont_h and cmd[-1]["idx"] == 2, cmd
    assert any("该翻面了" in x for x in spoken), spoken
    assert any("第2步" in x for x in spoken), spoken
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# P3 · 场景/故事/用户旅程：相似换菜 5 次轮换耗尽，旧「换一道」仍可用
# ══════════════════════════════════════════════════════════════════════
def test_p3_similar_rotation_exhausts_then_legacy_change_real_asr(tmp_path, acoustic):
    similar_h = _say(acoustic, "换一道类似的", "p3_similar")
    change_h = _say(acoustic, "换一道", "p3_change")
    from kitchen.voice_flow import is_similar_dish_command, is_change_dish_command
    assert is_similar_dish_command(similar_h) is True
    assert is_change_dish_command(change_h) is True
    assert is_similar_dish_command(change_h) is False

    live = tmp_path / "live.jpg"
    live.write_bytes(b"jpeg-frame")
    ui, _ = _make_ui()
    ui.page = "recipe"
    ui.set_recipe(["西红柿", "鸡蛋"],
                  [dict(DISH_TOMATO_EGG), dict(DISH_POTATO)], frame=str(live))
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    rec_calls: list[list[str]] = []
    recog_calls: list[str] = []
    extra = dict(
        recognize_fn=lambda p: (recog_calls.append(str(p)) or {"ingredients": []}),
        recommend_fn=lambda names: (rec_calls.append(list(names)) or {"dishes": []}),
    )
    spoken, _, _ = _drive(
        tmp_path, ui, [similar_h] * 6, extra=extra,
        expect_end=lambda s, u, q: (
            len(s) >= 6 and "没有更多类似" in s[-1]),
    )
    assert ui.similar_steps == 5, ui.similar_steps
    assert sum(1 for x in spoken[:5] if "换成" in x) == 5, spoken
    assert "没有更多类似" in spoken[5], spoken
    spoken_ch, _, _ = _drive(
        tmp_path, ui, [change_h], extra=extra,
        expect_end=lambda s, u, q: any("换到酸辣土豆丝" in x for x in s),
    )
    assert "换到酸辣土豆丝" in spoken_ch[-1], spoken_ch
    assert ui.dish_idx == 1 and ui.dishes[1]["name"] == "酸辣土豆丝"
    assert not rec_calls and not recog_calls, (rec_calls, recog_calls)
    ev = _events(tmp_path)
    sim_ev = [e for e in ev if e.get("event") == "recipe_similar_dish"]
    assert sum(1 for e in sim_ev if e.get("ok") is True) == 5
    assert sum(1 for e in sim_ev if e.get("reason") == "exhausted") == 1
    sw_ev = [e for e in ev if e.get("event") == "recipe_switch_dish"]
    assert len(sw_ev) == 1 and sw_ev[0]["dish"] == "酸辣土豆丝"
    assert sw_ev[0]["text"] == change_h
    audit_path = tmp_path / "audit.jsonl"
    assert _audit_action_count(audit_path, "select", "similar_dish") == 5
    assert _audit_action_count(audit_path, "select", "switch_dish") == 1
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# P4 · 场景/故事/厨房时序：视觉判不一致 ≠ 否决用户真语音「下一步」
# ══════════════════════════════════════════════════════════════════════
def test_p4_visual_mismatch_warns_but_voice_next_still_advances_once_per_step(tmp_path, acoustic):
    next_h = _say(acoustic, "下一步", "p4_next")
    live = tmp_path / "live.jpg"
    live.write_bytes(b"jpeg-frame")
    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.set_recipe(["西红柿", "鸡蛋"], [_real_recipe()], frame=str(live))
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    vis_calls: list[dict] = []
    recog_calls: list[str] = []
    rec_calls: list[list[str]] = []

    def visual_verify(frame, payload=None, **_kw):
        vis_calls.append(dict(payload or {}))
        return {"matches": "no", "confidence": "高",
                "observation": "画面像汤，不像当前步骤",
                "hint": "画面与步骤不符"}

    extra = dict(
        recognize_fn=lambda p: (recog_calls.append(str(p)) or {"ingredients": []}),
        recommend_fn=lambda names: (rec_calls.append(list(names)) or {"dishes": []}),
        visual_verify_fn=visual_verify, visual_verify_async=False,
        step_verify_min_interval=0.0,
    )
    st = {"sent": False, "sent_at": 0.0}

    def live_fn():
        now = time.time()
        ready = any(e.get("event") == "visual_verify" and e.get("matches") == "no"
                    for e in _events(tmp_path))
        if ui.cook is not None and ui.cook.idx == 1 and not st["sent"] and ready:
            q.put(next_h)
            st["sent"] = True
            st["sent_at"] = now
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live_fn, q=q, extra=extra, timeout=12.0,
        done=lambda u, sp, qq: (
            st["sent"] and u.cook is not None and u.cook.idx == 2
            and any("第2步" in x for x in sp)
            and sum(1 for e in _events(tmp_path)
                    if e.get("event") == "visual_verify") >= 2
            and time.time() - st["sent_at"] > 0.6),
    )
    assert ui.cook is not None and ui.cook.idx == 2 and not ui.cook.done
    assert ui.cook_step == ui.dishes[0]["steps"][1]
    assert any("第2步" in x for x in spoken), spoken
    assert not rec_calls and not recog_calls
    assert len(vis_calls) == 2, vis_calls
    ev = _events(tmp_path)
    vv = [e for e in ev if e.get("event") == "visual_verify"]
    assert len(vv) == 2, vv
    assert all(e["status"] == "checked" and e["matches"] == "no" for e in vv)
    assert all(e["reason"] == "step_change" for e in vv)
    assert "画面核对" in (getattr(ui, "notice", "") or ""), ui.notice
    audit_path = tmp_path / "audit.jsonl"
    audits = [a for a in audit_log.read_audit(audit_path)
              if a.get("kind") == "cook" and a.get("action") == "verify"]
    assert len(audits) == 2 and all(a["meta"].get("matches") == "no"
                                    for a in audits), audits
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# P5 · 用户时序/系统时序：跨夜续做先确认提示 + 真语音继续不静默作废
# ══════════════════════════════════════════════════════════════════════
def test_p5_stale_overnight_resume_hint_and_continue_real_asr(tmp_path, acoustic):
    status_h = _say(acoustic, "上次做到哪了", "p5_status")
    cont_h = _say(acoustic, "继续做", "p5_continue")
    assert continuity.is_resume_status_query(status_h) is True
    assert continuity.is_resume_request(cont_h) is True

    dish = _real_recipe()
    ui0, _ = _make_ui()
    _recipe_ready(ui0, [dish], ingredients=["西红柿", "鸡蛋"])
    cook = cooking.CookSession(dish, {"voice": lambda m: None})
    cook.start(now=100.0)
    cook.next(now=101.0)
    stale_ts = time.time() - 25 * 3600
    state = continuity.build_state(
        preferences={"tags": [], "ingredients": []},
        cook=cook, dish=dish, dishes=[dish], dish_idx=0,
        pool=ui0.pool.snapshot(), ingredients=ui0.pool.active_names(),
        recipe_confirmed=True)
    state["saved_at"] = stale_ts
    state["cook_saved_at"] = stale_ts
    resume_path = tmp_path / "resume.json"
    assert continuity.save_resume(resume_path, state) is True
    loaded = continuity.load_resume(resume_path)
    assert loaded and loaded["cook_saved_at"] > 0
    assert continuity.resume_age(loaded)["stale"] is True
    assert continuity.resume_age(loaded)["bucket"] == "days"
    resume_bytes = resume_path.read_bytes()

    ui2, _ = _make_ui()
    ui2.page = "recipe"
    events_before = len(_events(tmp_path))
    spoken, _, _ = _drive(
        tmp_path, ui2, [status_h, cont_h],
        extra={"resume_path": str(resume_path)},
        expect_end=lambda s, u, q: (
            u.cook is not None and u.cook.idx == 1
            and any("接着做" in x for x in s)),
    )
    assert any("先确认食材和火候" in x and "做到「西红柿炒鸡蛋」" in x
               and "继续做" in x for x in spoken), spoken
    assert any("先确认食材和火候" in x and "接着做「西红柿炒鸡蛋」" in x
               for x in spoken), spoken
    assert ui2.cook is not None and ui2.cook.idx == 1
    assert ui2.resume_offer is None
    # 不静默作废：原快照仍在；续做后重新落盘为真实当前进度
    assert resume_path.is_file() and resume_bytes
    assert continuity.load_resume(resume_path)["cook"] is not None
    ev = _events(tmp_path)[events_before:]
    loaded_ev = [e for e in ev if e.get("event") == "resume_loaded"]
    assert loaded_ev and loaded_ev[0]["has_cook"] is True
    assert loaded_ev[0]["stale"] is True
    assert loaded_ev[0]["age_bucket"] == "days"
    cont_ev = [e for e in ev if e.get("event") == "resume_continue"]
    assert cont_ev and cont_ev[-1]["ok"] is True
    assert cont_ev[-1]["stale"] is True and cont_ev[-1]["age_bucket"] == "days"
    assert cont_ev[-1]["text"] == cont_h
    audits = audit_log.read_audit(tmp_path / "audit.jsonl")
    resume_a = [a for a in audits if a.get("kind") == "cook"
                and a.get("action") == "resume"]
    assert resume_a and resume_a[-1]["meta"].get("stale") is True
    assert resume_a[-1]["meta"].get("age_bucket") == "days"
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# P6 · 系统时序/故障注入：视觉 mock 抛异常不阻断真语音下一步
# ══════════════════════════════════════════════════════════════════════
def test_p6_visual_exception_async_does_not_block_voice_next_real_asr(tmp_path, acoustic):
    next_h = _say(acoustic, "下一步", "p6_next")
    live = tmp_path / "live.jpg"
    live.write_bytes(b"jpeg-frame")
    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.set_recipe(["西红柿", "鸡蛋"], [_real_recipe()], frame=str(live))
    ui.set_live_frame(str(live), now=1.0)
    ui.render()
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    vis_calls: list[dict] = []
    recog_calls: list[str] = []
    rec_calls: list[list[str]] = []

    def visual_verify(frame, payload=None, **_kw):
        vis_calls.append(dict(payload or {}))
        raise RuntimeError("mock visual backend down")

    extra = dict(
        recognize_fn=lambda p: (recog_calls.append(str(p)) or {"ingredients": []}),
        recommend_fn=lambda names: (rec_calls.append(list(names)) or {"dishes": []}),
        visual_verify_fn=visual_verify, visual_verify_async=True,
        step_verify_min_interval=0.0,
    )
    st = {"sent": False, "sent_at": 0.0}

    def live_fn():
        now = time.time()
        has_error = _has_event(tmp_path, "visual_verify", status="error")
        if ui.cook is not None and ui.cook.idx == 1 and not st["sent"] and has_error:
            q.put(next_h)
            st["sent"] = True
            st["sent_at"] = now
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live_fn, q=q, extra=extra, timeout=12.0,
        done=lambda u, sp, qq: (
            st["sent"] and u.cook is not None and u.cook.idx == 2
            and any("第2步" in x for x in sp)
            and time.time() - st["sent_at"] >= 0.6),
    )
    assert ui.cook is not None and ui.cook.idx == 2 and not ui.cook.done
    assert any("第2步" in x for x in spoken), spoken
    assert 1 <= len(vis_calls) <= 2, vis_calls
    assert not rec_calls and not recog_calls
    ev = _events(tmp_path)
    vv = [e for e in ev if e.get("event") == "visual_verify"]
    assert any(e.get("status") == "error" and e.get("matches") == "unknown"
               for e in vv), vv
    assert any(e.get("status") == "skipped" for e in vv) or len(vis_calls) >= 1
    audit_path = tmp_path / "audit.jsonl"
    audits = [a for a in audit_log.read_audit(audit_path)
              if a.get("kind") == "cook" and a.get("action") == "verify"]
    assert audits and any(a["meta"].get("status") == "error" for a in audits), audits
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True
