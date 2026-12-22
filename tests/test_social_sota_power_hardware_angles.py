#!/usr/bin/env python3
"""当前用户使用场景 · 第四轮六角度真硬件声学回环（F1-F6，dev mode）。

前三轮 C/D/E 覆盖了基础闭环、社交化表层与音色/异步播报；本轮盯 2026-12-22 新上线的
**SOTA 交互内核（复述/可解释推荐/停止播报）＋社交关系内核（感谢/完成态/审计记忆回访）
＋闲时省电睡眠（真语音唤醒）**，用真实物理声学链路验证：

  F1 用户时序/厨房时序：真语音「下一步」后连问两次「刚才说什么了」——
       两次都复述第 2 步（复述回复不覆盖原话），步骤不推进；再「下一步」仍走到第 3 步
  F2 用户旅程/可解释推荐：真语音「为什么推荐这个」给出确定性 used/missing/mins 解释，
       不改食材池/推荐索引/不自动开做；真语音「第一个」仍能正常开做
  F3 系统时序/用户控制：真实播报卡在声卡时，真语音「别说了」清空未播队列（第 1 步不补播）、
       调用可中断 sink.stop()、只给屏上反馈不再 TTS；做菜状态不变且「下一步」仍能到第 2 步
  F4 用户旅程/完成态社交：真语音两步做完 → 完成语音含辛苦/明天回访钩子 + 屏上开饭提示条；
       完成后真语音「谢谢」走 done 社交回应，不重复记账/不重新触发完成态
  F5 跨天故事/关系连续性：审计里有上次 cook/done「清蒸鱼」时，真语音切入菜谱会自然提起
       「上次做了…」；只有 cook/start 或 patrol 记录时绝不编造记忆
  F6 系统时序/省电唤醒：真实休眠（背光 0）中保持 ASR，真语音「今晚吃什么」一次唤醒并执行切页

真实硬件：macOS `say -v Tingting` → Mac mini Speakers → 空气 → UGREEN USB MIC-CM564 →
真 SenseVoice ASR；其余 VLM/推荐 LLM/手机补图/MiniCPM-o 全部确定性 mock。
缺失硬件/模型自动 skip；关闭用 `KITCHEN_TEST_HARDWARE=0`。

运行：
  KITCHEN_DEV_MIMIC=0 KITCHEN_TEST_HARDWARE=1 pytest tests/test_social_sota_power_hardware_angles.py -q
"""
from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import board_ui, interaction, social  # noqa: E402
from kitchen.cooking import parse_command  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import (classify_mode_command,  # noqa: E402
                                classify_recipe_choice)

from test_hardware_dev_angles import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)
from test_current_hardware_angles import DISH_TOFU, acoustic  # noqa: E402
from test_power_sleep import _make_ui as _make_power_ui  # noqa: E402


def _sink_events(tmp_path: Path) -> list[dict]:
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    import json
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _audit_rows(tmp_path: Path) -> list[dict]:
    p = tmp_path / "audit.jsonl"
    return audit_mod.read_audit(p) if p.exists() else []


# ══════════════════════════════════════════════════════════════════════
# F1 · 复述不覆盖原话 + 不改做菜步骤（用户时序 / 厨房时序）
# ══════════════════════════════════════════════════════════════════════
def test_f1_recap_twice_keeps_step_memory_and_next_still_advances(
        tmp_path, acoustic):
    next_utt = acoustic.roundtrip("下一步", tag="f1_next")
    recap_utt = acoustic.roundtrip("刚才说什么了", tag="f1_recap")
    assert parse_command(next_utt["text"])[0] == "next", next_utt
    assert interaction.is_recap_request(recap_utt["text"]), recap_utt

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TOFU)], ["豆腐"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    expected_step2 = DISH_TOFU["steps"][1]
    track = {"stage": 0, "t0": time.time(), "first_next_at": 0.0,
             "step2_voice": "", "ledger1": None, "ledger2": None,
             "timed_out": False}

    def live():
        st = track["stage"]
        if st == 0:
            touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            track["stage"] = 1
        elif (st == 1 and ui.cook is not None and ui.cook.idx == 1
              and any("第1步" in s for s in spoken)):
            track["first_next_at"] = time.time()
            q.put(next_utt["text"])
            track["stage"] = 2
        elif (st == 2 and ui.cook is not None and ui.cook.idx == 2
              and any("第2步" in s for s in spoken)):
            track["step2_voice"] = next(s for s in spoken if "第2步" in s)
            q.put(recap_utt["text"])
            track["stage"] = 3
        elif (st == 3
              and sum(1 for s in spoken if "刚才我说的是" in s) >= 1):
            track["ledger1"] = ui.dialogue_ledger.last()
            # 第二次问「刚才说什么」：若复述被记入账本，会复述出复述本身
            q.put(recap_utt["text"])
            track["stage"] = 4
        elif (st == 4
              and sum(1 for s in spoken if "刚才我说的是" in s) >= 2):
            track["ledger2"] = ui.dialogue_ledger.last()
            # 等过 CookSession 1.2s 同指令防抖窗，再发真实「下一步」
            if time.time() - track["first_next_at"] >= 1.35:
                q.put(next_utt["text"])
                track["stage"] = 5
        elif (st == 5 and ui.cook is not None and ui.cook.idx == 3
              and any("第3步" in s for s in spoken)):
            track["stage"] = 6
        return None

    def done():
        if track["stage"] == 6:
            return True
        if time.time() - track["t0"] > 15.0:
            track["timed_out"] = True
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )

    assert track["timed_out"] is False, track
    recaps = [s for s in spoken if "刚才我说的是" in s]
    assert len(recaps) >= 2, spoken
    assert all(expected_step2 in s for s in recaps[:2]), recaps[:2]
    assert all("刚才我说的是：「刚才我说的是" not in s for s in recaps[:2]), \
        recaps[:2]
    assert track["step2_voice"] == f"第2步，{expected_step2}"
    assert track["ledger1"] and expected_step2 in track["ledger1"]["text"]
    assert track["ledger2"] and expected_step2 in track["ledger2"]["text"]
    assert "刚才我说的是" not in track["ledger2"]["text"]

    assert ui.cook is not None and ui.cook.idx == 3 and not ui.cook.done
    assert "第3/3步" in ui.recipe_status

    ev = _sink_events(tmp_path)
    recap_ev = [e for e in ev if e["event"] == "voice_recap"]
    assert len(recap_ev) == 2, recap_ev
    assert all(e["found"] is True and e["from_source"] == "tts"
               and e["source"] == "ambient" for e in recap_ev), recap_ev
    assert recap_ev[0]["text"] == recap_utt["text"]
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [e["idx"] for e in cmds] == [2, 3], cmds
    assert all(not e.get("deduped") for e in cmds), cmds
    assert not any(recap_utt["text"] in str(e.get("text", "")) for e in cmds), cmds
    assert not any(e["event"] == "voice_empty" for e in ev), ev


# ══════════════════════════════════════════════════════════════════════
# F2 · 可解释推荐不改池/不改菜 + 之后仍能正常开做（用户旅程）
# ══════════════════════════════════════════════════════════════════════
def test_f2_explain_recommendation_real_voice_then_choice_still_starts(
        tmp_path, acoustic):
    why_utt = acoustic.roundtrip("为什么推荐这个", tag="f2_why")
    pick_utt = acoustic.roundtrip("第一个", tag="f2_pick")
    assert interaction.is_reason_request(why_utt["text"]), why_utt
    dish = dict(DISH_TOFU)
    dish.update({"used": ["豆腐"], "missing": [], "mins": 6})
    assert classify_recipe_choice(pick_utt["text"], [dish["name"]]) == (
        "choose", 0), pick_utt

    ui, touch = _make_ui()
    _recipe_ready(ui, [dish], ["豆腐"])
    before = (list(ui.pool.all_names()), ui.dish_idx, len(ui.dishes),
              ui.cook is None)
    q: queue.Queue = queue.Queue()
    track = {"stage": 0, "t0": time.time(), "timed_out": False,
             "after_why": None, "status_after_why": "", "spoken_why": ""}
    spoken: list[str] = []

    def live():
        st = track["stage"]
        if st == 0:
            q.put(why_utt["text"])
            track["stage"] = 1
        elif (st == 1
              and any(e["event"] == "recipe_why" for e in _sink_events(tmp_path))
              and any("推荐「" in s for s in spoken)):
            track["after_why"] = (
                list(ui.pool.all_names()), ui.dish_idx, len(ui.dishes),
                ui.cook is None)
            track["status_after_why"] = ui.recipe_status
            track["spoken_why"] = next(s for s in spoken if "推荐「" in s)
            q.put(pick_utt["text"])
            track["stage"] = 2
        elif (st == 2 and ui.cook is not None and ui.cook.idx == 1
              and any("第1步" in s for s in spoken)):
            track["stage"] = 3
        return None

    def done():
        if track["stage"] == 3:
            return True
        if time.time() - track["t0"] > 15.0:
            track["timed_out"] = True
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )

    assert track["timed_out"] is False, track
    assert track["after_why"] == before, (track["after_why"], before)
    expected = "推荐「清炒豆腐」，用上了豆腐，食材齐全，约6分钟。"
    assert track["status_after_why"] == expected, track["status_after_why"]
    assert track["spoken_why"] == expected, track["spoken_why"]
    # 解释没有偷跑开做；随后真实「第一个」才进入第 1 步
    assert ui.cook is not None and ui.cook.idx == 1
    assert any("第1步" in s for s in spoken), spoken
    ev = _sink_events(tmp_path)
    why = [e for e in ev if e["event"] == "recipe_why"]
    assert len(why) == 1 and why[0]["dish"] == "清炒豆腐" \
        and why[0]["idx"] == 0 and why[0]["source"] == "ambient", why
    sel = [e for e in ev if e["event"] == "voice_select"]
    assert sel and sel[0]["idx"] == 0 and sel[0]["dish"] == "清炒豆腐", sel
    assert not any(e["event"] == "voice_cook_cmd"
                   and "为什么" in str(e.get("text", "")) for e in ev), ev


# ══════════════════════════════════════════════════════════════════════
# F3 · 停止播报清未播队列 + sink.stop 钩子 + 不误伤做菜（系统时序）
# ══════════════════════════════════════════════════════════════════════
def test_f3_stop_request_clears_queued_step_and_keeps_cooking_state(
        tmp_path, acoustic):
    stop_utt = acoustic.roundtrip("别说了", tag="f3_stop")
    next_utt = acoustic.roundtrip("下一步", tag="f3_next")
    assert interaction.is_stop_request(stop_utt["text"]), stop_utt
    assert parse_command(next_utt["text"])[0] == "next", next_utt

    calls: list[tuple[str | None, str]] = []
    first_started = threading.Event()
    release_first = threading.Event()
    sink = {"stopped": 0}

    def callout(msg, mode=None):
        calls.append((mode, str(msg)))
        if len(calls) == 1:
            first_started.set()
            release_first.wait(8.0)
        return True

    callout.accepts_mode = True
    callout.stop = lambda: sink.__setitem__("stopped", sink["stopped"] + 1)

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TOFU)], ["豆腐"])
    q: queue.Queue = queue.Queue()
    track = {"stage": 0, "t0": time.time(), "timed_out": False,
             "idx_before_stop": 0, "idx_after_stop": 0,
             "status_after_stop": "", "calls_after_stop": -1,
             "stop_at": 0.0, "send_next_at": 0.0}

    def live():
        st = track["stage"]
        if st == 0:
            touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            track["stage"] = 1
        elif (st == 1 and first_started.is_set()
              and ui.cook is not None and ui.cook.idx == 1):
            # 第 1 步播报还在队列里，真实用户已喊“别说了”
            track["idx_before_stop"] = ui.cook.idx
            q.put(stop_utt["text"])
            track["stage"] = 2
        elif (st == 2
              and any(e["event"] == "voice_stop"
                      for e in _sink_events(tmp_path))):
            track["idx_after_stop"] = ui.cook.idx
            track["status_after_stop"] = ui.recipe_status
            track["calls_after_stop"] = len(calls)
            track["stop_at"] = time.time()
            release_first.set()
            track["stage"] = 3
        elif st == 3 and time.time() - track["stop_at"] >= 0.8:
            # 留够 voice_out 线程 0.35s 尾音退避；被清的步骤不得补播
            track["calls_after_drain"] = len(calls)
            track["send_next_at"] = time.time()
            q.put(next_utt["text"])
            track["stage"] = 4
        elif (st == 4 and ui.cook is not None and ui.cook.idx == 2
              and len(calls) >= 2 and "第2步" in calls[-1][1]):
            track["stage"] = 5
        return None

    def done():
        if track["stage"] == 5:
            return True
        if time.time() - track["t0"] > 15.0:
            track["timed_out"] = True
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
        ),
    )
    release_first.set()

    assert track["timed_out"] is False, track
    assert track["idx_before_stop"] == 1
    assert track["idx_after_stop"] == 1
    assert track["status_after_stop"] == "好，后面的先不播了。"
    assert track["calls_after_stop"] == 1
    assert track["calls_after_drain"] == 1, calls
    assert sink["stopped"] == 1, sink
    assert ui.cook is not None and ui.cook.idx == 2 and not ui.cook.done
    assert calls[0][0] == "recipe" and "今晚做清炒豆腐" in calls[0][1], calls
    assert calls[1][0] == "recipe" and "第2步" in calls[1][1], calls
    assert "第1步" not in calls[1][1], calls
    assert all("后面的先不播了" not in msg for _, msg in calls), calls
    ev = _sink_events(tmp_path)
    stop_ev = [e for e in ev if e["event"] == "voice_stop"]
    assert len(stop_ev) == 1, stop_ev
    assert stop_ev[0]["cleared"] >= 1
    assert stop_ev[0]["sink_stopped"] is True
    assert stop_ev[0]["text"] == stop_utt["text"]
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert len(cmds) == 1 and cmds[0]["idx"] == 2, cmds
    assert not any(e["event"] == "voice_empty" for e in ev), ev


# ══════════════════════════════════════════════════════════════════════
# F4 · 完成态家人式语音/提示条 + 完成后真语音「谢谢」（用户旅程）
# ══════════════════════════════════════════════════════════════════════
def test_f4_completion_social_reward_and_thanks_after_done(
        tmp_path, acoustic):
    next_utt = acoustic.roundtrip("下一步", tag="f4_next")
    thanks_utt = acoustic.roundtrip("谢谢", tag="f4_thanks")
    assert parse_command(next_utt["text"])[0] == "next", next_utt
    assert social.is_social_ack(thanks_utt["text"]), thanks_utt

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TOFU)], ["豆腐"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "timed_out": False,
             "first_next_at": 0.0, "second_next_at": 0.0,
             "notice_at_done": "", "status_at_done": "", "audit_at_done": 0,
             "final_status": "", "audit_after_thanks": -1}

    def live():
        st = track["stage"]
        if st == 0:
            touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            track["stage"] = 1
        elif (st == 1 and ui.cook is not None and ui.cook.idx == 1
              and any("第1步" in s for s in spoken)):
            track["first_next_at"] = time.time()
            q.put(next_utt["text"])
            track["stage"] = 2
        elif (st == 2 and ui.cook is not None and ui.cook.idx == 2
              and any("第2步" in s for s in spoken)):
            if time.time() - track["first_next_at"] >= 1.35:
                track["second_next_at"] = time.time()
                q.put(next_utt["text"])
                track["stage"] = 3
        elif (st == 3 and ui.cook is not None and ui.cook.idx == 3
              and any("第3步" in s for s in spoken)):
            if time.time() - track["second_next_at"] >= 1.35:
                q.put(next_utt["text"])
                track["stage"] = 4
        elif (st == 4 and ui.cook is not None and ui.cook.done
              and any("今天也辛苦啦" in s for s in spoken)):
            track["notice_at_done"] = ui.notice
            track["status_at_done"] = ui.recipe_status
            track["audit_at_done"] = len(_audit_rows(tmp_path))
            q.put(thanks_utt["text"])
            track["stage"] = 5
        elif (st == 5 and any("不客气" in s for s in spoken)
              and any("下一顿" in s for s in spoken)):
            track["final_status"] = ui.recipe_status
            track["audit_after_thanks"] = len(_audit_rows(tmp_path))
            track["stage"] = 6
        return None

    def done():
        if track["stage"] == 6:
            return True
        if time.time() - track["t0"] > 18.0:
            track["timed_out"] = True
            return True
        return False

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )

    assert track["timed_out"] is False, track
    complete = [s for s in spoken if "做好了，趁热吃" in s]
    assert len(complete) == 1, complete
    assert "今天也辛苦啦" in complete[0] and "明天想吃什么" in complete[0], complete
    assert track["notice_at_done"] == board_ui.COOK_DONE_NOTICE
    assert "开饭啦" in track["notice_at_done"] and "辛苦啦" in track["notice_at_done"]
    assert track["status_at_done"] == "完成 · 开饭啦"
    assert ui.cook is not None and ui.cook.done and ui.cook.idx == 3
    assert track["final_status"] == "完成 · 开饭啦"
    assert track["audit_after_thanks"] == track["audit_at_done"], (
        track["audit_at_done"], track["audit_after_thanks"])
    assert sum(1 for s in spoken if "今天也辛苦啦" in s) == 1, spoken
    ack = [s for s in spoken if "不客气" in s]
    assert ack and "下一顿" in ack[-1], ack

    ev = _sink_events(tmp_path)
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [e["idx"] for e in cmds] == [2, 3, 3], cmds
    assert cmds[-1]["done"] is True and not cmds[-1].get("deduped"), cmds
    social_ev = [e for e in ev if e["event"] == "voice_social"]
    assert len(social_ev) == 1 and social_ev[0]["context"] == "cook_done" \
        and social_ev[0]["text"] == thanks_utt["text"], social_ev
    assert not any(e["event"] == "voice_cook_cmd"
                   and e["text"] == thanks_utt["text"] for e in ev), ev
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    done_rows = [r for r in _audit_rows(tmp_path)
                 if r.get("kind") == "cook" and r.get("action") == "done"]
    assert len(done_rows) == 1 and done_rows[0]["meta"].get("dish") == "清炒豆腐"


# ══════════════════════════════════════════════════════════════════════
# F5 · 跨天审计记忆回访 + 无记录不编造（故事 / 关系连续性）
# ══════════════════════════════════════════════════════════════════════
def test_f5_audit_memory_continuity_on_real_voice_switch_and_no_fabrication(
        tmp_path, acoustic):
    recipe_utt = acoustic.roundtrip("菜谱模式", tag="f5_recipe")
    assert classify_mode_command(recipe_utt["text"]) == "recipe", recipe_utt

    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    log.record("cook", "start", meta={"dish": "旧菜"}, ts=10)
    log.record("cook", "done", title="做好了 · 番茄炒蛋",
               meta={"dish": "番茄炒蛋"}, ts=20)
    log.record("cook", "done", title="做好了 · 清蒸鱼",
               meta={"dish": "清蒸鱼"}, ts=30)
    log.record("patrol", "done", title="巡检完成",
               meta={"dish": "不算"}, ts=40)

    ui, _touch = _make_ui()
    ui.page = "patrol"
    q: queue.Queue = queue.Queue()
    q.put(recipe_utt["text"])
    spoken: list[str] = []
    t0 = time.time()

    def done():
        return (time.time() - t0 > 6.0
                or (ui.page == "recipe"
                    and any("已进入菜谱模式" in s for s in spoken)))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, voice_queue=q, live_interval=0,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert ui.page == "recipe"
    assert "上次做了「清蒸鱼」" in ui.recipe_status, ui.recipe_status
    assert "今天想换一道吗" in ui.recipe_status
    assert "放食材到镜头下" in ui.recipe_status
    assert any("清蒸鱼" in s and "已进入菜谱模式" in s for s in spoken), spoken
    assert not ui.pool.active_names() and not ui.dishes and ui.cook is None
    assert audit_mod.verify_audit_chain(tmp_path / "audit.jsonl")["ok"]
    ev = _events(tmp_path)
    mode = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert mode and mode[0]["target"] == "recipe" and mode[0]["source"] == "ambient"

    # 负向护栏：只有 cook/start 或 patrol 记录时，绝不编造「上次做了…」
    empty = tmp_path / "no_memory"
    empty.mkdir()
    log2 = audit_mod.AuditLog(empty / "audit.jsonl")
    log2.record("cook", "start", meta={"dish": "旧菜"}, ts=10)
    log2.record("patrol", "done", title="巡检完成",
                meta={"dish": "不算"}, ts=20)
    ui2, _touch2 = _make_ui()
    ui2.page = "patrol"
    q2: queue.Queue = queue.Queue()
    q2.put(recipe_utt["text"])
    spoken2: list[str] = []
    t1 = time.time()

    def done2():
        return (time.time() - t1 > 6.0
                or (ui2.page == "recipe"
                    and any("已进入菜谱模式" in s for s in spoken2)))

    board_ui.run_ui_loop(
        ui2, lambda t: "", lambda p: {"normal": True},
        need_exit=done2,
        **_base_kwargs(
            empty, voice_queue=q2, live_interval=0,
            sinks={"voice_callout": spoken2.append, "log_only": lambda m: None},
        ),
    )
    assert ui2.page == "recipe"
    assert ui2.recipe_status == \
        "已进入菜谱模式 · 放食材到镜头下，或直接说还有哪些食材"
    joined = ui2.recipe_status + " " + " ".join(spoken2)
    assert "上次做了" not in joined and "清蒸鱼" not in joined, joined
    assert "旧菜" not in joined and "不算" not in joined, joined


# ══════════════════════════════════════════════════════════════════════
# F6 · 省电熄屏中保持 ASR，真语音一次唤醒并执行口令（系统时序）
# ══════════════════════════════════════════════════════════════════════
def test_f6_power_sleep_voice_wake_restores_screen_and_runs_command(
        tmp_path, acoustic):
    ui, disp, _touch = _make_power_ui()
    ui.page = "patrol"
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    eco: list[bool] = []
    track = {"t0": time.time(), "sleep_seen": False, "sleep_backlight": None,
             "recognized": "", "error": "", "timed_out": False}
    frame = tmp_path / "cam.jpg"
    frame.write_bytes(b"fakejpeg")

    def analyze(_path):
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "画面正常", "confidence": "高",
                "person_present": True}

    def voice_watcher():
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if ui.power_state == "sleep" and disp.get_backlight() == 0.0:
                track["sleep_seen"] = True
                track["sleep_backlight"] = disp.get_backlight()
                time.sleep(0.15)
                try:
                    res = acoustic.roundtrip("今晚吃什么", tag="f6_wake")
                    track["recognized"] = res["text"]
                    q.put(res["text"])
                except Exception as e:  # noqa: BLE001
                    track["error"] = f"{type(e).__name__}: {e}"
                return
            time.sleep(0.02)

    watcher = threading.Thread(target=voice_watcher, name="test-f6-voice-wake",
                               daemon=True)
    watcher.start()

    def done():
        if time.time() - track["t0"] > 16.0:
            track["timed_out"] = True
            return True
        return (bool(track["recognized"])
                and ui.page == "recipe"
                and ui.power_state == "active"
                and disp.get_backlight() == 61.5
                and any("已进入菜谱模式" in s for s in spoken))

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        need_exit=done,
        **_base_kwargs(
            tmp_path, voice_queue=q, live_interval=0,
            targets=[{"id": "stove", "label": "灶台"},
                     {"id": "sink", "label": "水槽"},
                     {"id": "person", "label": "人在场"}],
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            idle_dim_sec=0.45, idle_sleep_sec=0.95,
            eco_preview_fn=eco.append,
        ),
    )
    watcher.join(timeout=2.0)

    assert track["error"] == "", track
    assert track["timed_out"] is False, track
    assert track["sleep_seen"] is True, track
    assert track["sleep_backlight"] == 0.0
    assert "今晚吃什么" in track["recognized"], track
    assert classify_mode_command(track["recognized"]) == "recipe"
    assert ui.power_state == "active"
    assert disp.get_backlight() == 61.5
    assert ui.page == "recipe"
    assert "已进入菜谱模式" in ui.recipe_status or "今晚吃什么" in ui.recipe_status
    assert any("已进入菜谱模式" in s for s in spoken), spoken
    assert True in eco and False in eco, eco

    ev = _events(tmp_path)
    sleeps = [e for e in ev if e["event"] == "power_sleep"]
    dims = [e for e in ev if e["event"] == "power_dim"]
    wakes = [e for e in ev if e["event"] == "power_wake"]
    assert dims and dims[0]["backlight"] == 25.0, dims
    assert sleeps and sleeps[0]["backlight"] == 0.0, sleeps
    assert sleeps[0]["audio_paused"] is False and sleeps[0]["asr_wake"] is True
    voice_wakes = [w for w in wakes if w["reason"] == "voice"]
    assert voice_wakes, wakes
    assert voice_wakes[0]["from_state"] == "sleep", voice_wakes
    assert voice_wakes[0]["backlight"] == 61.5, voice_wakes
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert any(e["target"] == "recipe" and e["source"] == "ambient"
               for e in modes), modes