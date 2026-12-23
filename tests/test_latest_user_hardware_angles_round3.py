#!/usr/bin/env python3
"""当前最新用户使用 case · 第三轮六角度真硬件声学回环（dev mode）。

承接 N1-N6 / P1-P6，本轮专测第九轮「计时加时 / 再等一会儿」与真实厨房
时间线交集，不与前两轮或现有单测重复：

  Q1 用户时序/厨房时序：运行中真语音「再等4秒」真实顺延墙钟截止时刻；
       原到期点后仍不响，到加时后才只响一次；事件/审计/屏显有效秒数完整
  Q2 厨房时序/系统时序：第1步计时响后真语音「再等3秒」snooze 重新等待；
       紧接着真语音「下一步」进第2步，加时/snooze 不继承到下一步
  Q3 厨房时序/用户旅程：无计时步骤真语音「再等3秒」临时建 ad hoc 计时；
       只在本步响、不改菜谱；下一步再真语音「再等2秒」各自独立计时
  Q4 用户旅程/系统时序：做菜中途切去巡检页，后台计时仍按真实墙钟响；
       巡检页真语音「下一步」只记 voice_heard 不执行、不污染做菜会话；
       回烹饪页再真语音「下一步」才推进第2步
  Q5 用户时序/系统时序：加时后断电重启，快照不持久化加时；等待超过原
       计时后真语音「继续做」恢复，按原始 3 秒重新计满而非继承旧加时
  Q6 语义边界/用户时序：真语音「不要加时」否定、「再等31分钟」超长拒绝、
       「再等一会儿」模糊澄清，三者都不改动计时；原 5 秒计时按时只响一次

真实硬件链路：macOS `say` → Mac mini Speakers → UGREEN USB 麦克风 →
真 SenseVoiceSmall ONNX ASR。VLM/推荐/视觉核对等其余模型全部确定性 mock。
"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import audit_log, board_ui, continuity, cooking, interaction  # noqa: E402
from test_current_hardware_angles import acoustic  # noqa: E402,F401
from test_hardware_dev_angles import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)
from test_latest_user_hardware_angles import (  # noqa: E402
    _audit_action_count, _drive, _say,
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


def _events_of(tmp_path, event: str) -> list[dict]:
    return [e for e in _events(tmp_path) if e.get("event") == event]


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


def _start_recipe_ui(dish: dict, ingredients: list[str] | None = None):
    ui, touch = _make_ui()
    _recipe_ready(ui, [dish], ingredients=ingredients or ["西红柿", "鸡蛋"])
    touch.events = _press(ui.button_rects()["recipe_step"])
    return ui, touch


# ══════════════════════════════════════════════════════════════════════
# Q1 · 用户时序/厨房时序：运行中真语音加时，真实墙钟顺延且只响一次
# ══════════════════════════════════════════════════════════════════════
def test_q1_running_extend_real_asr_extends_wall_deadline_once(tmp_path, acoustic):
    ext_h = _say(acoustic, "再等4秒", "q1_extend")
    assert interaction.is_timer_extend_request(ext_h) is True, ext_h
    assert cooking.parse_command(ext_h) == ("extend_timer", 4), ext_h

    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 4, "say": "该翻面了"}]
    ui, _touch = _start_recipe_ui(dish)
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "phase": 0, "ext_seen_at": 0.0,
          "checkpoint_at": 0.0, "fired_at_checkpoint": None,
          "fired_at": 0.0}

    def live():
        now = time.time()
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = now
        if (st["started_at"] and st["phase"] == 0
                and now - st["started_at"] >= 0.65):
            q.put(ext_h)
            st["phase"] = 1
        if (st["phase"] == 1
                and _has_event(tmp_path, "cook_timer_extend", text=ext_h, ok=True)):
            st["ext_seen_at"] = now
            st["phase"] = 2
        # 原 4 秒到期点后检查：加时已生效，不能提前在原到点响
        if (st["phase"] == 2 and st["checkpoint_at"] == 0.0
                and now - st["started_at"] >= 4.8):
            st["checkpoint_at"] = now
            st["fired_at_checkpoint"] = bool(
                ui.cook is not None and 1 in ui.cook._fired)
        if (ui.cook is not None and 1 in ui.cook._fired
                and st["fired_at"] == 0.0):
            st["fired_at"] = now
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=16.0,
        done=lambda u, s, qq: (
            st["phase"] == 2 and u.cook is not None
            and 1 in u.cook._fired and any("该翻面了" in x for x in s)),
    )
    assert st["phase"] == 2 and st["fired_at"] > 0, st
    assert st["checkpoint_at"] > 0 and st["fired_at_checkpoint"] is False, (
        f"timer 在原 4 秒到期点提前响了：{st}")
    elapsed = st["fired_at"] - st["started_at"]
    assert 6.8 <= elapsed <= 10.5, (
        f"加时后应按原4秒+加时4秒=约8秒响，实际 {elapsed:.2f}s")

    ev = _events(tmp_path)
    ext_ev = [e for e in ev if e.get("event") == "cook_timer_extend"]
    assert len(ext_ev) == 1 and ext_ev[0]["ok"] is True, ext_ev
    assert ext_ev[0]["text"] == ext_h
    assert ext_ev[0]["reason"] == "extended_running", ext_ev[0]
    assert ext_ev[0]["added_sec"] == 4 and ext_ev[0]["remaining"] is not None
    assert 5.5 <= float(ext_ev[0]["remaining"]) <= 8.0, ext_ev[0]
    timer_ev = _events_of(tmp_path, "cook_timer")
    assert len(timer_ev) == 1 and timer_ev[0]["fired"] == [1], timer_ev
    assert ui.cook is not None and ui.cook._fired == {1}
    assert ui.cook._timer_sec(ui.cook.timers[0]) == 8.0
    assert any("再加4秒" in x and "到点我叫你" in x for x in spoken), spoken
    assert any("计时到了" in x and "8秒" in x and "该翻面了" in x
               for x in spoken), spoken
    audit_path = tmp_path / "audit.jsonl"
    audits = audit_log.read_audit(audit_path)
    ext_audits = [a for a in audits if a.get("kind") == "cook"
                  and a.get("action") == "timer_extend"]
    assert len(ext_audits) == 1 and ext_audits[0]["meta"].get("added_sec") == 4.0
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# Q2 · 厨房时序/系统时序：响后 snooze 重新等待；下一步不继承 snooze
# ══════════════════════════════════════════════════════════════════════
def test_q2_fired_snooze_then_next_step_fresh_timer_real_asr(tmp_path, acoustic):
    snooze_h = _say(acoustic, "再等3秒", "q2_snooze")
    next_h = _say(acoustic, "下一步", "q2_next")
    assert cooking.parse_command(snooze_h) == ("extend_timer", 3), snooze_h
    assert cooking.parse_command(next_h) == ("next", None), next_h

    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 3, "say": "该翻面了"},
                      {"at": 2, "sec": 4, "say": "该收汁了"}]
    ui, _touch = _start_recipe_ui(dish)
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "phase": 0, "first_fire_at": 0.0,
          "snooze_sent_at": 0.0, "snooze_seen_at": 0.0, "early_refire": False,
          "second_fire_at": 0.0, "next_sent_at": 0.0, "step2_fire_at": 0.0}

    def live():
        now = time.time()
        timers = _events_of(tmp_path, "cook_timer")
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = now
        if (st["phase"] == 0 and len(timers) >= 1
                and ui.cook is not None and 1 in ui.cook._fired):
            st["first_fire_at"] = now
            st["phase"] = 1
            st["first_seen_at"] = now
        if (st["phase"] == 1 and now - st["first_seen_at"] >= 0.35):
            q.put(snooze_h)
            st["snooze_sent_at"] = now
            st["phase"] = 2
        if (st["phase"] == 2
                and _has_event(tmp_path, "cook_timer_extend",
                               text=snooze_h, ok=True)):
            st["snooze_seen_at"] = now
            st["phase"] = 3
        if (st["phase"] == 3 and len(timers) >= 2
                and ui.cook is not None and 1 in ui.cook._fired):
            if now - st["snooze_seen_at"] < 2.35:
                st["early_refire"] = True
            st["second_fire_at"] = now
            st["phase"] = 4
        if (st["phase"] == 4 and now - st["second_fire_at"] >= 0.35):
            q.put(next_h)
            st["next_sent_at"] = now
            st["phase"] = 5
        if (st["phase"] == 5 and len(timers) >= 3
                and ui.cook is not None and 2 in ui.cook._fired):
            st["step2_fire_at"] = now
            st["phase"] = 6
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=24.0,
        done=lambda u, s, qq: (
            st["phase"] == 6 and u.cook is not None and u.cook.idx == 2
            and any("第2步" in x for x in s)
            and any("该收汁了" in x for x in s)),
    )
    assert st["phase"] == 6 and st["first_fire_at"] > 0, st
    assert 2.3 <= st["first_fire_at"] - st["started_at"] <= 4.4, st
    assert st["snooze_seen_at"] > st["first_fire_at"]
    assert not st["early_refire"], f"snooze 3秒尚未到就重复响：{st}"
    snooze_wait = st["second_fire_at"] - st["snooze_seen_at"]
    assert 2.3 <= snooze_wait <= 4.4, f"snooze 应按3秒重新等待，实际 {snooze_wait:.2f}s"
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook._fired == {1, 2}
    step2_wait = st["step2_fire_at"] - st["next_sent_at"]
    assert 3.4 <= step2_wait <= 5.5, (
        f"下一步第2步应按原始4秒计满，不被上一步 snooze 污染，实际 {step2_wait:.2f}s")
    assert ui.cook._timer_sec(next(t for t in ui.cook.timers if t["at"] == 1)) == 3.0
    assert ui.cook._timer_sec(next(t for t in ui.cook.timers if t["at"] == 2)) == 4.0

    ev = _events(tmp_path)
    timer_ev = [e for e in ev if e.get("event") == "cook_timer"]
    assert [e["fired"] for e in timer_ev] == [[1], [1], [2]], timer_ev
    ext_ev = [e for e in ev if e.get("event") == "cook_timer_extend"]
    assert len(ext_ev) == 1 and ext_ev[0]["ok"] is True, ext_ev
    assert ext_ev[0]["reason"] == "snoozed_fired", ext_ev[0]
    assert ext_ev[0]["added_sec"] == 3
    assert any("再等3秒" in x and "到点我再叫你" in x for x in spoken), spoken
    assert sum(1 for x in spoken if "该翻面了" in x) == 2, spoken
    assert any("第2步" in x and "该收汁了" in x for x in spoken), spoken
    audit_path = tmp_path / "audit.jsonl"
    assert _audit_action_count(audit_path, "cook", "timer_extend") == 1
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# Q3 · 厨房时序/用户旅程：无计时步骤临时 ad hoc 计时，只作用于本步
# ══════════════════════════════════════════════════════════════════════
def test_q3_ad_hoc_timers_on_no_timer_steps_real_asr(tmp_path, acoustic):
    wait1_h = _say(acoustic, "再等3秒", "q3_wait1")
    next_h = _say(acoustic, "下一步", "q3_next")
    wait2_h = _say(acoustic, "再等2秒", "q3_wait2")
    assert cooking.parse_command(wait1_h) == ("extend_timer", 3), wait1_h
    assert cooking.parse_command(wait2_h) == ("extend_timer", 2), wait2_h
    assert cooking.parse_command(next_h) == ("next", None), next_h

    dish = _real_recipe()
    dish["timers"] = []
    ui, _touch = _start_recipe_ui(dish)
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "phase": 0, "wait1_sent_at": 0.0,
          "fire1_at": 0.0, "next_sent_at": 0.0, "step2_view": "unset",
          "wait2_sent_at": 0.0, "fire2_at": 0.0}

    def live():
        now = time.time()
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = now
        if (st["started_at"] and st["phase"] == 0
                and now - st["started_at"] >= 0.45):
            q.put(wait1_h)
            st["wait1_sent_at"] = now
            st["phase"] = 1
        if (st["phase"] == 1 and _has_event(
                tmp_path, "cook_timer_extend", text=wait1_h, ok=True)):
            st["phase"] = 2
        if (st["phase"] == 2 and len(_events_of(tmp_path, "cook_timer")) >= 1
                and ui.cook is not None and 1 in ui.cook._fired):
            st["fire1_at"] = now
            st["phase"] = 3
        if (st["phase"] == 3 and now - st["fire1_at"] >= 0.35):
            q.put(next_h)
            st["next_sent_at"] = now
            st["phase"] = 4
        if (st["phase"] == 4 and ui.cook is not None and ui.cook.idx == 2
                and st["step2_view"] == "unset"):
            st["step2_view"] = ui.cook.timer_view()
            st["phase"] = 5
            st["step2_at"] = now
        if (st["phase"] == 5 and now - st["step2_at"] >= 0.40):
            q.put(wait2_h)
            st["wait2_sent_at"] = now
            st["phase"] = 6
        if (st["phase"] == 6 and _has_event(
                tmp_path, "cook_timer_extend", text=wait2_h, ok=True)):
            st["phase"] = 7
        if (st["phase"] == 7 and len(_events_of(tmp_path, "cook_timer")) >= 2
                and ui.cook is not None and 2 in ui.cook._fired):
            st["fire2_at"] = now
            st["phase"] = 8
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=18.0,
        done=lambda u, s, qq: (
            st["phase"] == 8 and u.cook is not None and u.cook.idx == 2
            and sum(1 for x in s if "临时加时" in x) >= 2),
    )
    assert st["phase"] == 8 and st["fire1_at"] > 0 and st["fire2_at"] > 0, st
    assert st["step2_view"] is None, (
        f"进入无计时第2步不应继承第1步临时计时：{st['step2_view']}")
    wait1 = st["fire1_at"] - st["wait1_sent_at"]
    wait2 = st["fire2_at"] - st["wait2_sent_at"]
    assert 2.3 <= wait1 <= 4.4, f"临时3秒计时应在约3秒响，实际 {wait1:.2f}s"
    assert 1.4 <= wait2 <= 3.4, f"临时2秒计时应在约2秒响，实际 {wait2:.2f}s"

    timer_ev = _events_of(tmp_path, "cook_timer")
    assert [e["fired"] for e in timer_ev] == [[1], [2]], timer_ev
    ext_ev = _events_of(tmp_path, "cook_timer_extend")
    assert len(ext_ev) == 2, ext_ev
    assert [e["ok"] for e in ext_ev] == [True, True]
    assert [e["reason"] for e in ext_ev] == ["ad_hoc", "ad_hoc"]
    assert [e["added_sec"] for e in ext_ev] == [3, 2]
    assert ui.dishes[0]["timers"] == [] and ui.cook.dish["timers"] == []
    assert len(ui.cook.timers) == 2 and all(
        "临时" in str(t.get("say", "")) for t in ui.cook.timers)
    assert any("原本没设计时" in x and "临时计3秒" in x for x in spoken), spoken
    assert any("原本没设计时" in x and "临时计2秒" in x for x in spoken), spoken
    assert sum(1 for x in spoken if "临时加时" in x) == 2, spoken
    audit_path = tmp_path / "audit.jsonl"
    audits = [a for a in audit_log.read_audit(audit_path)
              if a.get("kind") == "cook" and a.get("action") == "timer_extend"]
    assert len(audits) == 2
    assert [a["meta"].get("added_sec") for a in audits] == [3.0, 2.0]
    assert all(a["meta"].get("ad_hoc") is True for a in audits)
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# Q4 · 用户旅程/系统时序：切去巡检页后台仍计时；巡检页口令不污染会话
# ══════════════════════════════════════════════════════════════════════
def test_q4_leave_recipe_timer_background_and_patrol_voice_isolated_real_asr(
        tmp_path, acoustic):
    next_h = _say(acoustic, "下一步", "q4_next")
    assert cooking.parse_command(next_h) == ("next", None), next_h

    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 4, "say": "该翻面了"}]
    ui, _touch = _start_recipe_ui(dish)
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "patrol_at": 0.0, "patrol_voice_at": 0.0,
          "patrol_checked": False, "idx_after_patrol_voice": None,
          "voice_heard_patrol": 0, "cmds_at_check": 0, "fired_at": 0.0,
          "page_at_fire": "", "idx_at_fire": None, "returned_at": 0.0}

    def live():
        now = time.time()
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = now
        if (st["started_at"] and st["patrol_at"] == 0.0
                and now - st["started_at"] >= 0.30):
            ui.page = "patrol"
            st["patrol_at"] = now
        if (st["patrol_at"] and st["patrol_voice_at"] == 0.0
                and now - st["patrol_at"] >= 0.25):
            q.put(next_h)
            st["patrol_voice_at"] = now
        if (st["patrol_voice_at"] and not st["patrol_checked"]
                and now - st["patrol_voice_at"] >= 0.55):
            st["patrol_checked"] = True
            st["idx_after_patrol_voice"] = ui.cook.idx if ui.cook else 0
            st["voice_heard_patrol"] = sum(
                1 for e in _events_of(tmp_path, "voice_heard")
                if e.get("text") == next_h)
            st["cmds_at_check"] = len(_events_of(tmp_path, "voice_cook_cmd"))
        if (ui.cook is not None and 1 in ui.cook._fired
                and st["fired_at"] == 0.0):
            st["fired_at"] = now
            st["page_at_fire"] = ui.page
            st["idx_at_fire"] = ui.cook.idx
        if (st["fired_at"] and st["returned_at"] == 0.0
                and now - st["fired_at"] >= 0.35):
            ui.page = "recipe"
            st["returned_at"] = now
            q.put(next_h)
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=15.0,
        done=lambda u, s, qq: (
            st["returned_at"] > 0 and u.cook is not None and u.cook.idx == 2
            and any("第2步" in x for x in s)),
    )
    assert st["patrol_checked"] is True, st
    assert st["idx_after_patrol_voice"] == 1, (
        f"巡检页口令不应推进做菜会话：{st}")
    assert st["voice_heard_patrol"] == 1, st
    assert st["cmds_at_check"] == 0, (
        f"巡检页朗读的「下一步」不应写入 voice_cook_cmd：{st}")
    assert st["fired_at"] > 0 and st["page_at_fire"] == "patrol", st
    assert st["idx_at_fire"] == 1
    elapsed = st["fired_at"] - st["started_at"]
    assert 3.2 <= elapsed <= 5.5, f"巡检页后台计时应按约4秒响，实际 {elapsed:.2f}s"
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook._fired == {1}
    timer_ev = _events_of(tmp_path, "cook_timer")
    assert len(timer_ev) == 1 and timer_ev[0]["fired"] == [1], timer_ev
    cmds = _events_of(tmp_path, "voice_cook_cmd")
    assert len(cmds) == 1 and cmds[0]["text"] == next_h and cmds[0]["idx"] == 2
    assert any("该翻面了" in x for x in spoken), spoken
    assert any("第2步" in x for x in spoken), spoken
    assert audit_log.verify_audit_chain(tmp_path / "audit.jsonl")["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# Q5 · 用户时序/系统时序：加时不落盘，断电重启续做按原始时长重挂
# ══════════════════════════════════════════════════════════════════════
def test_q5_extend_not_persisted_restart_rearms_original_duration_real_asr(
        tmp_path, acoustic):
    ext_h = _say(acoustic, "再等8秒", "q5_extend")
    cont_h = _say(acoustic, "继续做", "q5_continue")
    assert cooking.parse_command(ext_h) == ("extend_timer", 8), ext_h
    assert continuity.is_resume_request(cont_h) is True, cont_h

    resume_path = tmp_path / "resume.json"
    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 3, "say": "该翻面了"}]
    ui1, _touch = _start_recipe_ui(dish)
    _drive(
        tmp_path, ui1, [ext_h], extra={"resume_path": str(resume_path)},
        expect_end=lambda s, u, q: (
            _has_event(tmp_path, "cook_timer_extend", text=ext_h, ok=True)
            and any("再加8秒" in x for x in s)),
        timeout=8.0,
    )
    assert ui1.cook is not None and ui1.cook.idx == 1
    assert 1 not in ui1.cook._fired
    ext_ev = _events_of(tmp_path, "cook_timer_extend")
    assert len(ext_ev) == 1 and ext_ev[0]["ok"] is True
    assert ext_ev[0]["reason"] == "extended_running"
    assert ext_ev[0]["added_sec"] == 8
    saved = continuity.load_resume(str(resume_path))
    assert saved and saved.get("cook"), "退出时未落盘未完做菜快照"
    snap = saved["cook"].get("snapshot") or {}
    assert snap.get("idx") == 1 and snap.get("name") == REAL_NAME
    assert "extra" not in " ".join(snap.keys()).lower(), snap
    assert "override" not in " ".join(snap.keys()).lower(), snap

    # 模拟关机等待：超过原计时 3 秒（旧锚点已过期），但远未到旧加时 11 秒
    time.sleep(3.4)

    ui2, _ = _make_ui()
    ui2.page = "recipe"
    st = {"saw_no_cook": False, "restored_at": 0.0, "fired_at": 0.0}

    def live2():
        now = time.time()
        if ui2.cook is None and st["restored_at"] == 0.0:
            st["saw_no_cook"] = True
        if (ui2.cook is not None and ui2.cook.idx == 1
                and st["restored_at"] == 0.0):
            st["restored_at"] = now
        if (ui2.cook is not None and 1 in ui2.cook._fired
                and st["fired_at"] == 0.0):
            st["fired_at"] = now

    events_before = len(_events(tmp_path))
    spoken2, _, _ = _drive(
        tmp_path, ui2, [cont_h], extra={"resume_path": str(resume_path)},
        on_live=lambda _st, _q: live2(),
        expect_end=lambda s, u, q: (
            u.cook is not None and 1 in u.cook._fired
            and any("该翻面了" in x for x in s)),
        timeout=12.0,
    )
    new_ev = _events(tmp_path)[events_before:]
    assert st["saw_no_cook"], "重启后不应自动开做，须等真语音「继续做」"
    assert st["restored_at"] > 0 and st["fired_at"] > 0, st
    fresh = st["fired_at"] - st["restored_at"]
    assert 2.4 <= fresh <= 4.6, (
        f"续做应按原始3秒重新计满，不能继承断电前加时（实际 {fresh:.2f}s）")
    loaded = [e for e in new_ev if e.get("event") == "resume_loaded"]
    assert loaded and loaded[0]["has_cook"] is True and loaded[0]["idx"] == 1
    resumes = [e for e in new_ev if e.get("event") == "resume_continue"]
    assert resumes and resumes[-1]["ok"] is True
    assert resumes[-1]["timer_rearmed"] is True
    new_timers = [e for e in new_ev if e.get("event") == "cook_timer"]
    assert len(new_timers) == 1 and new_timers[0]["fired"] == [1], new_timers
    assert ui2.cook is not None and ui2.cook.idx == 1
    assert ui2.cook._fired == {1}
    assert ui2.cook._timer_sec(ui2.cook.timers[0]) == 3.0
    assert any("接着做" in x for x in spoken2), spoken2
    assert any("该翻面了" in x for x in spoken2), spoken2
    audit_path = tmp_path / "audit.jsonl"
    assert _audit_action_count(audit_path, "cook", "resume") == 1
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True


# ══════════════════════════════════════════════════════════════════════
# Q6 · 语义边界/用户时序：否定/超长/模糊都不改计时，原计时只响一次
# ══════════════════════════════════════════════════════════════════════
def test_q6_negated_too_long_vague_do_not_touch_timer_real_asr(tmp_path, acoustic):
    neg_h = _say(acoustic, "不要加时", "q6_neg")
    long_h = _say(acoustic, "再等31分钟", "q6_long")
    vague_h = _say(acoustic, "再等一会儿", "q6_vague")
    assert cooking.parse_command(neg_h) == ("negated", None), neg_h
    assert cooking.parse_command(long_h) == ("extend_timer", 1860), long_h
    assert cooking.parse_command(vague_h) == ("extend_timer", None), vague_h
    assert interaction.is_timer_extend_request(neg_h) is False
    assert interaction.is_timer_extend_request(long_h) is True
    assert interaction.is_timer_extend_request(vague_h) is True

    dish = _real_recipe()
    dish["timers"] = [{"at": 1, "sec": 5, "say": "该翻面了"}]
    ui, _touch = _start_recipe_ui(dish)
    q: queue.Queue = queue.Queue()
    st = {"started_at": 0.0, "phase": 0, "sent_at": 0.0,
          "sec_after_neg": None, "sec_after_long": None,
          "sec_after_vague": None, "fired_at": 0.0}

    def live():
        now = time.time()
        if ui.cook is not None and ui.cook.idx == 1 and st["started_at"] == 0.0:
            st["started_at"] = now
        if (st["started_at"] and st["phase"] == 0
                and now - st["started_at"] >= 0.45):
            q.put(neg_h)
            st["sent_at"] = now
            st["phase"] = 1
        if (st["phase"] == 1
                and _has_event(tmp_path, "voice_cook_cmd", text=neg_h)
                and now - st["sent_at"] >= 0.25):
            st["sec_after_neg"] = ui.cook._timer_sec(ui.cook.timers[0])
            q.put(long_h)
            st["sent_at"] = now
            st["phase"] = 2
        if (st["phase"] == 2
                and _has_event(tmp_path, "cook_timer_extend",
                               text=long_h, ok=False)
                and now - st["sent_at"] >= 0.25):
            st["sec_after_long"] = ui.cook._timer_sec(ui.cook.timers[0])
            q.put(vague_h)
            st["sent_at"] = now
            st["phase"] = 3
        if (st["phase"] == 3
                and _has_event(tmp_path, "cook_timer_extend",
                               text=vague_h, ok=False)
                and now - st["sent_at"] >= 0.25):
            st["sec_after_vague"] = ui.cook._timer_sec(ui.cook.timers[0])
            st["phase"] = 4
        if (ui.cook is not None and 1 in ui.cook._fired
                and st["fired_at"] == 0.0):
            st["fired_at"] = now
        return None

    spoken, _q = _run_loop(
        tmp_path, ui, live_fn=live, q=q, timeout=15.0,
        done=lambda u, s, qq: (
            st["phase"] == 4 and u.cook is not None
            and 1 in u.cook._fired and any("该翻面了" in x for x in s)),
    )
    assert st["phase"] == 4 and st["fired_at"] > 0, st
    assert st["sec_after_neg"] == 5.0, st
    assert st["sec_after_long"] == 5.0, st
    assert st["sec_after_vague"] == 5.0, st
    elapsed = st["fired_at"] - st["started_at"]
    assert 4.3 <= elapsed <= 7.5, (
        f"三种无效加时不得改变原5秒计时，实际 {elapsed:.2f}s")
    assert ui.cook is not None and ui.cook._fired == {1}
    assert ui.cook._extra_sec == {} and ui.cook._timer_override == {}
    assert ui.cook._timer_sec(ui.cook.timers[0]) == 5.0

    ev = _events(tmp_path)
    ext_ev = [e for e in ev if e.get("event") == "cook_timer_extend"]
    assert len(ext_ev) == 2, ext_ev
    assert all(e["ok"] is False for e in ext_ev), ext_ev
    assert [e["reason"] for e in ext_ev] == ["too_long", "need_duration"], ext_ev
    timer_ev = [e for e in ev if e.get("event") == "cook_timer"]
    assert len(timer_ev) == 1 and timer_ev[0]["fired"] == [1], timer_ev
    cmds = [e for e in ev if e.get("event") == "voice_cook_cmd"]
    assert any(e.get("text") == neg_h for e in cmds), cmds
    assert not any(e.get("timer_extended") for e in cmds), cmds
    assert any("计时先不动" in x for x in spoken), spoken
    assert any("最多加30分钟" in x for x in spoken), spoken
    assert any("要再等多久" in x for x in spoken), spoken
    assert sum(1 for x in spoken if "第1步的计时到了" in x) == 1, spoken
    assert any("5秒" in x and "该翻面了" in x for x in spoken), spoken
    audit_path = tmp_path / "audit.jsonl"
    assert _audit_action_count(audit_path, "cook", "timer_extend") == 0
    assert audit_log.verify_audit_chain(audit_path)["ok"] is True