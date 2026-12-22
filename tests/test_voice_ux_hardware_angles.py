#!/usr/bin/env python3
"""当前用户使用场景 · 第三轮六角度真硬件声学回环（E1-E6，dev mode）。

链路与 C/D 一致：macOS `say -v Tingting` 造声 → Mac mini Speakers → 空气 →
UGREEN USB MIC-CM564 → 真 SenseVoice ASR；其余 VLM/推荐 LLM/手机补图/MiniCPM-o
全部确定性 mock。本轮盯的是 2026-12-21 先后上线的：

  E1 系统时序/音色：分模式播报异步队列按「入队时目标模式」捕获，切页后不串音色
  E2 巡检异常/用户确认：断网判定失败不得假报 safe，必须屏显转人工；确认后可语音离开
  E3 厨房×系统时序：慢巡检危险告警期间用户已切回菜谱，安全告警仍固定男声且不丢
  E4 完成态边界：真语音做完 → 完成后再喊「下一步」不重复记账；「换到第1步」可复活重做
  E5 手机补图时序：收图失败保持等待 → 真语音纠错 → 收图并入 → 真语音确认推荐
  E6 语音交互边界：已推荐后 ambient 食材闲聊不改池；改食材 + 手动语音才入池并回确认

运行：
  KITCHEN_DEV_MIMIC=0 KITCHEN_TEST_HARDWARE=1 pytest tests/test_voice_ux_hardware_angles.py -q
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
from kitchen import board_ui  # noqa: E402
from kitchen.ingredient_pool import parse_spoken_ingredients  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import (classify_mode_command,  # noqa: E402
                                classify_recipe_choice)

from test_hardware_dev_angles import (  # noqa: E402
    _base_kwargs, _events, _make_ui, _press, _recipe_ready,
)
from test_current_hardware_angles import (  # noqa: E402
    DISH_TIMER_A, DISH_TOFU, DISH_TOMATO_TOFU, _canvas_text, acoustic,
)


def _audit_rows(tmp_path: Path) -> list[dict]:
    p = tmp_path / "audit.jsonl"
    if not p.exists():
        return []
    return audit_mod.read_audit(p)


def test_e1_async_voice_profile_modes_do_not_cross_after_page_switch(
        tmp_path, acoustic):
    to_recipe = acoustic.roundtrip("今晚吃什么", tag="e1_recipe")
    to_patrol = acoustic.roundtrip("开始巡检", tag="e1_patrol")
    assert classify_mode_command(to_recipe["text"]) == "recipe", to_recipe
    assert classify_mode_command(to_patrol["text"]) == "patrol", to_patrol

    ui, _touch = _make_ui()
    ui.page = "patrol"
    q: queue.Queue = queue.Queue()
    calls: list[tuple[str | None, str]] = []
    first_started = threading.Event()
    release_first = threading.Event()
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0,
             "page_at_second_call": None}

    def callout(msg, mode=None):
        calls.append((mode, msg))
        if len(calls) == 2:
            track["page_at_second_call"] = ui.page
        if len(calls) == 1:
            first_started.set()
            release_first.wait(5.0)
        return True

    callout.accepts_mode = True  # 与 build_sinks 的 voice_callout 契约一致

    def has_event(name, **match):
        return any(e["event"] == name and all(
            e.get(k) == v for k, v in match.items()) for e in _events(tmp_path))

    def live():
        st = track["stage"]
        if st == 0 and time.time() - track["t0"] >= 0.15:
            q.put(to_recipe["text"])
            track["stage"] = 1
        elif st == 1 and first_started.is_set() and ui.page == "recipe":
            # 第一条女声播报还卡在声卡里，用户已说「开始巡检」切回巡检
            q.put(to_patrol["text"])
            track["stage"] = 2
        elif (st == 2 and ui.page == "patrol"
              and has_event("voice_mode_switch", target="patrol")):
            track["step_at"] = time.time()
            track["stage"] = 3
        elif st == 3 and time.time() - track["step_at"] >= 0.15:
            # 巡检播报入队（男声）后、真正播出来前，又立刻说「今晚吃什么」
            q.put(to_recipe["text"])
            track["stage"] = 4
        elif (st == 4 and ui.page == "recipe"
              and len([e for e in _events(tmp_path)
                       if e["event"] == "voice_mode_switch"]) >= 3):
            track["page_before_release"] = ui.page
            release_first.set()
            track["stage"] = 5
        elif st == 5 and len(calls) >= 3:
            track["step_at"] = time.time()
            track["stage"] = 6
        elif st == 6 and time.time() - track["step_at"] >= 0.3:
            track["stage"] = 7
        return None

    def done():
        return time.time() - track["t0"] > 20.0 or track["stage"] == 7

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
        ),
    )
    release_first.set()
    assert track["stage"] == 7, track
    assert len(calls) == 3, calls
    assert [m for m, _ in calls] == ["recipe", "patrol", "recipe"], calls
    assert "已进入烹饪模式" in calls[0][1]
    assert "回到巡检模式" in calls[1][1]
    assert "已进入烹饪模式" in calls[2][1]
    # 第二条（巡检男声）真正执行时页面已经被第三次切回菜谱；仍必须是 patrol 音色
    assert track["page_before_release"] == "recipe"
    assert track["page_at_second_call"] == "recipe", track
    modes = [e for e in _events(tmp_path) if e["event"] == "voice_mode_switch"]
    assert [(m["target"], m["changed"]) for m in modes] == [
        ("recipe", True), ("patrol", True), ("recipe", True)], modes


def test_e2_offline_unknown_never_safe_manual_ack_then_voice_leave(
        tmp_path, acoustic):
    to_recipe = acoustic.roundtrip("菜谱模式", tag="e2_recipe")
    assert classify_mode_command(to_recipe["text"]) == "recipe", to_recipe

    ui, touch = _make_ui()
    ui.page = "patrol"
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    pushed: list[str] = []
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0}

    def fail(frame_path):
        return {"scene": "", "hazards": [], "normal": False,
                "summary": "判定失败（URLError）", "confidence": "未知"}

    def live():
        st = track["stage"]
        if st == 0 and ui.risk == "unknown" and ui.alert:
            track["alert"] = ui.alert
            track["canvas"] = _canvas_text(ui)
            track["voice_before_ack"] = list(spoken)
            track["push_before_ack"] = list(pushed)
            track["ack_rect"] = ui.button_rects()["ack"]
            touch.events.extend(_press(track["ack_rect"]))
            track["stage"] = 1
        elif (st == 1 and ui.acknowledged and ui.alert is None
              and any(e["event"] == "ack" for e in _events(tmp_path))):
            track["risk_after_ack"] = ui.risk
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["step_at"] >= 0.2:
            q.put(to_recipe["text"])
            track["stage"] = 3
        elif (st == 3 and ui.page == "recipe"
              and any("已进入烹饪模式" in s for s in spoken)):
            track["risk_after_leave"] = ui.risk
            track["step_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and time.time() - track["step_at"] >= 0.35:
            track["stage"] = 5
        return None

    def done():
        return time.time() - track["t0"] > 20.0 or track["stage"] == 5

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), fail,
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            targets=[{"id": "stove", "label": "灶台"},
                     {"id": "counter", "label": "台面"}],
            state=KitchenState(mode="away"),
            sinks={"screen_alert": lambda m: True,
                   "manual_confirm": lambda m: True,
                   "voice_callout": spoken.append,
                   "push": pushed.append,
                   "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 5, track
    assert "转人工" in track["alert"] and "未知" in track["alert"], track["alert"]
    assert "待判定" in track["canvas"], track["canvas"]
    assert "我在这里" in track["canvas"], track["canvas"]
    assert track["voice_before_ack"] == [], \
        f"unknown 不得假报 safe 或冒充危险播报：{track['voice_before_ack']}"
    assert track["push_before_ack"] == [], track["push_before_ack"]
    assert track["risk_after_ack"] == "unknown"
    assert track["risk_after_leave"] == "unknown"
    assert ui.page == "recipe" and ui.acknowledged and ui.alert is None
    assert any("已进入烹饪模式" in s for s in spoken), spoken
    ev = _events(tmp_path)
    assert any(e["event"] == "ack" for e in ev), ev
    assert any(e["event"] == "voice_mode_switch" and e.get("target") == "recipe"
               for e in ev), ev
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = _audit_rows(tmp_path)
    assert any(r["kind"] == "patrol" and r["action"] == "round"
               and r["meta"].get("risk") == "unknown" for r in rows), rows
    assert any(r["kind"] == "patrol" and r["action"] == "ack" for r in rows), rows


def test_e3_patrol_alert_stays_male_when_page_already_back_to_recipe(
        tmp_path, acoustic):
    to_patrol = acoustic.roundtrip("开始巡检", tag="e3_patrol")
    to_recipe = acoustic.roundtrip("菜谱模式", tag="e3_recipe")
    assert classify_mode_command(to_patrol["text"]) == "patrol", to_patrol
    assert classify_mode_command(to_recipe["text"]) == "recipe", to_recipe

    ui, touch = _make_ui()
    ui.page = "recipe"
    _recipe_ready(ui, [dict(DISH_TIMER_A)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    calls: list[tuple[str | None, str]] = []
    pushed: list[str] = []
    started, release = threading.Event(), threading.Event()
    analyze_calls: list[str] = []
    now = time.time()
    state0 = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                          away_since=now - 120, updated_ts=now, last_risk="safe")
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0,
             "page_when_alert": ""}

    def callout(msg, mode=None):
        calls.append((mode, msg))
        return True

    callout.accepts_mode = True

    def analyze(path):
        analyze_calls.append(path)
        started.set()
        release.wait(5.0)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "画面正常", "confidence": "高", "person_present": False}

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            q.put(to_patrol["text"])
            track["stage"] = 1
        elif st == 1 and ui.page == "patrol" and started.is_set():
            # VLM 还在跑，用户已经切回菜谱继续做菜
            q.put(to_recipe["text"])
            track["stage"] = 2
        elif (st == 2 and ui.page == "recipe"
              and any("回到烹饪模式" in m for _, m in calls)):
            track["recipe_mode_calls"] = [
                (mode, m) for mode, m in calls if "回到烹饪模式" in m]
            track["step_at"] = time.time()
            release.set()
            track["stage"] = 3
        elif st == 3 and ui.risk == "danger" and ui.alert:
            track["page_when_alert"] = ui.page
            timer_ok = any("计时到了" in m for _, m in calls)
            alert_ok = any("风险danger" in m and "离开厨房" in m for _, m in calls)
            push_ok = any("风险danger" in m and "离开厨房" in m for m in pushed)
            if timer_ok and alert_ok and push_ok:
                track["step_at"] = time.time()
                track["stage"] = 4
        elif st == 4 and time.time() - track["step_at"] >= 0.35:
            track["stage"] = 5
        return None

    def done():
        return time.time() - track["t0"] > 25.0 or track["stage"] == 5

    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            state=state0, mode="away",
            targets=[{"id": "stove", "label": "灶台"},
                     {"id": "person", "label": "人在场"}],
            sinks={"screen_alert": lambda m: True,
                   "manual_confirm": lambda m: True,
                   "voice_callout": callout,
                   "push": pushed.append,
                   "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 5, track
    assert len(analyze_calls) == 1, analyze_calls
    assert track["page_when_alert"] == "recipe", track
    assert ui.page == "recipe"
    assert ui.cook is not None and ui.cook.idx == 1 and ui.cook_step == "下锅"
    # 回菜谱的口播按烹饪女声，巡检告警固定男声，即使告警落地时页面已是 recipe
    recipe_calls = track.get("recipe_mode_calls") or []
    assert recipe_calls and all(mode == "recipe" for mode, _ in recipe_calls), recipe_calls
    patrol_calls = [(mode, m) for mode, m in calls if "回到巡检模式" in m]
    assert patrol_calls and all(mode == "patrol" for mode, _ in patrol_calls), patrol_calls
    alert_calls = [(mode, m) for mode, m in calls
                   if "风险danger" in m and "离开厨房" in m]
    assert alert_calls and all(mode == "patrol" for mode, _ in alert_calls), alert_calls
    assert any("风险danger" in m and "离开厨房" in m for m in pushed), pushed
    timer_msgs = [m for _, m in calls if "计时到了" in m]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], calls
    ev = _events(tmp_path)
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [(m["target"], m["changed"]) for m in modes] == [
        ("patrol", True), ("recipe", True)], modes
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events


def test_e4_voice_done_is_idempotent_and_rewind_revives_step_one(
        tmp_path, acoustic):
    nxt = acoustic.roundtrip("下一步", tag="e4_next")
    rewind = acoustic.roundtrip("换到第1步", tag="e4_rewind")
    from kitchen.cooking import parse_command
    assert parse_command(nxt["text"])[0] == "next", nxt
    assert parse_command(rewind["text"]) == ("switch", 1), rewind

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TOFU)], ingredients=["豆腐"])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0}

    def cmd_count():
        return sum(1 for e in _events(tmp_path) if e["event"] == "voice_cook_cmd")

    def audit_done_count():
        return sum(1 for r in _audit_rows(tmp_path)
                   if r["kind"] == "cook" and r["action"] == "done")

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            q.put(nxt["text"])
            track["step_at"] = time.time()
            track["stage"] = 1
        elif st == 1 and ui.cook is not None and ui.cook.idx == 2 \
                and time.time() - track["step_at"] >= 1.35:
            q.put(nxt["text"])
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and ui.cook is not None and ui.cook.idx == 3 \
                and time.time() - track["step_at"] >= 1.35:
            q.put(nxt["text"])
            track["step_at"] = time.time()
            track["stage"] = 3
        elif st == 3 and ui.cook is not None and ui.cook.done \
                and any("做好了" in s for s in spoken):
            track["done_step"] = ui.cook_step
            track["done_audits_before"] = audit_done_count()
            track["rows_before_extra"] = len(_audit_rows(tmp_path))
            track["step_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and time.time() - track["step_at"] >= 1.35:
            q.put(nxt["text"])
            track["step_at"] = time.time()
            track["stage"] = 5
        elif st == 5 and cmd_count() >= 4 \
                and time.time() - track["step_at"] >= 0.35:
            track["after_extra_done"] = ui.cook.done
            track["after_extra_step"] = ui.cook_step
            track["done_audits_after"] = audit_done_count()
            track["rows_after_extra"] = len(_audit_rows(tmp_path))
            q.put(rewind["text"])
            track["step_at"] = time.time()
            track["stage"] = 6
        elif st == 6 and ui.cook is not None and not ui.cook.done \
                and ui.cook.idx == 1:
            track["rewound_step"] = ui.cook_step
            track["step_at"] = time.time()
            track["stage"] = 7
        elif st == 7 and time.time() - track["step_at"] >= 0.4:
            track["stage"] = 8
        return None

    def done():
        return time.time() - track["t0"] > 30.0 or track["stage"] == 8

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 8, track
    assert "做好了" in track["done_step"], track["done_step"]
    assert track["done_audits_before"] == 1
    assert track["after_extra_done"] is True
    assert "做好了" in track["after_extra_step"]
    assert track["done_audits_after"] == 1, "完成后复读下一步不得重复记完成"
    assert track["rows_after_extra"] == track["rows_before_extra"]
    assert ui.cook is not None and not ui.cook.done and ui.cook.idx == 1
    assert ui.cook_step == "豆腐切块"
    assert track["rewound_step"] == "豆腐切块"
    assert any("第2步，热锅煎香" in s for s in spoken), spoken
    assert any("第3步，调味出锅" in s for s in spoken), spoken
    assert any("第1步，豆腐切块" in s for s in spoken[-6:]), spoken
    ev = _events(tmp_path)
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [e["text"] for e in cmds] == [nxt["text"]] * 4 + [rewind["text"]], cmds
    assert not any(e.get("deduped") for e in cmds), cmds
    assert not any(e["event"] == "cook_timer" for e in ev), ev
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = _audit_rows(tmp_path)
    assert sum(1 for r in rows if r["kind"] == "cook"
               and r["action"] == "done") == 1
    steps = [r for r in rows if r["kind"] == "cook" and r["action"] == "step"]
    assert steps and steps[-1]["meta"].get("text") == rewind["text"]
    assert steps[-1]["meta"].get("idx") == 1


def test_e5_phone_upload_retry_voice_correct_then_confirm_recommend(
        tmp_path, acoustic):
    correction = acoustic.roundtrip("没有青椒，还有豆腐", tag="e5_correct")
    confirm = acoustic.roundtrip("确认看推荐", tag="e5_confirm")
    assert parse_spoken_ingredients(correction["text"]) == ["豆腐"], correction
    assert classify_recipe_choice(confirm["text"], [])[0] == "confirm", confirm

    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.add_ingredients(["青椒"], "camera")
    assert ui.pool_confirm and not ui.recipe_confirmed
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    requests: list[tuple] = []
    collects: list[list[str]] = []
    recommends: list[list[str]] = []
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0}

    def request_upload(reason, dishes):
        requests.append((reason, list(dishes)))

    def collect_upload(base):
        collects.append(list(base))
        if len(collects) == 1:
            return {"recognized": [], "sources": 1, "failed": 1}
        return {"recognized": ["鸡蛋"], "sources": 1, "failed": 0}

    def recommend(names):
        recommends.append(list(names))
        return {"dishes": [dict(DISH_TOFU)], "message": ""}

    def has_event(name, **match):
        return any(e["event"] == name and all(
            e.get(k) == v for k, v in match.items()) for e in _events(tmp_path))

    def live():
        st = track["stage"]
        if st == 0 and time.time() - track["t0"] >= 0.15:
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            track["stage"] = 1
        elif st == 1 and ui.upload_waiting \
                and has_event("upload_requested"):
            track["post_request_status"] = ui.recipe_status
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            track["stage"] = 2
        elif st == 2 and len(collects) == 1 \
                and has_event("upload_merge_failed"):
            track["waiting_after_fail"] = ui.upload_waiting
            track["status_after_fail"] = ui.recipe_status
            track["step_at"] = time.time()
            track["stage"] = 3
        elif st == 3 and time.time() - track["step_at"] >= 0.15:
            q.put(correction["text"])
            track["stage"] = 4
        elif (st == 4 and ui.pool.is_excluded("青椒")
              and "豆腐" in ui.pool.active_names()
              and has_event("voice_added")):
            track["waiting_after_voice"] = ui.upload_waiting
            track["active_after_voice"] = list(ui.pool.active_names())
            track["step_at"] = time.time()
            track["stage"] = 5
        elif st == 5 and time.time() - track["step_at"] >= 0.2:
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            track["stage"] = 6
        elif st == 6 and len(collects) == 2 \
                and has_event("upload_merged"):
            track["waiting_after_merge"] = ui.upload_waiting
            track["active_after_merge"] = list(ui.pool.active_names())
            track["status_after_merge"] = ui.recipe_status
            track["step_at"] = time.time()
            track["stage"] = 7
        elif st == 7 and time.time() - track["step_at"] >= 0.2:
            q.put(confirm["text"])
            track["stage"] = 8
        elif st == 8 and recommends and ui.dishes:
            track["recommend_input"] = list(recommends[0])
            track["waiting_after_confirm"] = ui.upload_waiting
            track["step_at"] = time.time()
            track["stage"] = 9
        elif st == 9 and time.time() - track["step_at"] >= 0.35:
            track["stage"] = 10
        return None

    def done():
        return time.time() - track["t0"] > 25.0 or track["stage"] == 10

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            request_upload_fn=request_upload,
            collect_upload_fn=collect_upload,
            recommend_fn=recommend,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 10, track
    assert len(requests) == 1 and requests[0][1] == []
    assert "1 样" in requests[0][0], requests
    assert collects == [["青椒"], ["豆腐"]], collects
    assert track["waiting_after_fail"] is True
    assert "没看清" in track["status_after_fail"]
    assert track["waiting_after_voice"] is True
    assert track["active_after_voice"] == ["豆腐"]
    assert track["waiting_after_merge"] is False
    assert "手机图并入" in track["status_after_merge"]
    assert track["active_after_merge"] == ["豆腐", "鸡蛋"]
    assert set(track["recommend_input"]) == {"豆腐", "鸡蛋"}
    assert "青椒" not in track["recommend_input"]
    assert track["waiting_after_confirm"] is False
    assert ui.dishes and ui.recipe_confirmed and not ui.pool_confirm
    assert ui.cook is None
    assert any("已确认" in s or "可以做" in s for s in spoken), spoken
    ev = _events(tmp_path)
    for need in ("upload_requested", "upload_merge_failed", "upload_merged",
                 "pool_confirmed"):
        assert any(e["event"] == need for e in ev), (need, ev)
    merged = next(e for e in ev if e["event"] == "upload_merged")
    assert merged.get("sources") == 1 and merged.get("recognized") == ["鸡蛋"]
    confirmed = next(e for e in ev if e["event"] == "pool_confirmed")
    assert confirmed.get("source") == "voice" and confirmed.get("trigger") == confirm["text"]
    assert not any(e["event"] == "recipe_start" for e in ev)
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = _audit_rows(tmp_path)
    assert any(r["kind"] == "pool" and r["action"] == "add"
               and r["meta"].get("source") == "phone" for r in rows), rows
    assert any(r["kind"] == "pool" and r["action"] == "confirm"
               and r["meta"].get("via") == "voice" for r in rows), rows


def test_e6_ambient_chatter_ignored_manual_voice_edits_pool_then_recommend(
        tmp_path, acoustic):
    add = acoustic.roundtrip("还有土豆", tag="e6_add")
    confirm = acoustic.roundtrip("确认看推荐", tag="e6_confirm")
    assert parse_spoken_ingredients(add["text"]) == ["土豆"], add
    assert classify_recipe_choice(confirm["text"], [])[0] == "confirm", confirm

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TOMATO_TOFU), dict(DISH_TOFU)], ingredients=["鸡蛋"])
    assert ui.dishes and ui.recipe_confirmed and not ui.pool_confirm
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    recommends: list[list[str]] = []
    listen_calls: list[int] = []
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0}

    def recommend(names):
        recommends.append(list(names))
        return {"dishes": [dict(DISH_TOFU)], "message": ""}

    def listen(on_tick=None):
        listen_calls.append(1)
        if on_tick:
            on_tick("正在听…")
        return add["text"]

    def has_event(name, **match):
        return any(e["event"] == name and all(
            e.get(k) == v for k, v in match.items()) for e in _events(tmp_path))

    def live():
        st = track["stage"]
        if st == 0 and time.time() - track["t0"] >= 0.15:
            q.put(add["text"])
            track["stage"] = 1
        elif (st == 1 and has_event("voice_heard", text=add["text"])
              and time.time() - track["t0"] >= 0.45):
            track["pool_after_ambient"] = list(ui.pool.all_names())
            track["dishes_after_ambient"] = len(ui.dishes)
            track["confirmed_after_ambient"] = ui.recipe_confirmed
            track["events_after_ambient"] = [e["event"] for e in _events(tmp_path)]
            touch.events.extend(_press(ui.button_rects()["recipe_edit_pool"]))
            track["step_at"] = time.time()
            track["stage"] = 2
        elif (st == 2 and ui.pool_confirm and not ui.dishes
              and not ui.recipe_confirmed
              and time.time() - track["step_at"] >= 0.15):
            touch.events.extend(_press(ui.button_rects()["recipe_voice_btn"]))
            track["stage"] = 3
        elif (st == 3 and listen_calls
              and has_event("voice_added", source="voice")
              and "土豆" in ui.pool.active_names()):
            track["pool_after_manual"] = list(ui.pool.active_names())
            track["sources_potato"] = ui.pool.sources_of("土豆")
            track["step_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and time.time() - track["step_at"] >= 0.2:
            q.put(confirm["text"])
            track["stage"] = 5
        elif st == 5 and recommends and ui.dishes:
            track["recommend_input"] = list(recommends[0])
            track["step_at"] = time.time()
            track["stage"] = 6
        elif st == 6 and time.time() - track["step_at"] >= 0.35:
            track["stage"] = 7
        return None

    def done():
        return time.time() - track["t0"] > 25.0 or track["stage"] == 7

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            recommend_fn=recommend, listen_fn=listen,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 7, track
    assert track["pool_after_ambient"] == ["鸡蛋"]
    assert track["dishes_after_ambient"] == 2
    assert track["confirmed_after_ambient"] is True
    assert "voice_added" not in track["events_after_ambient"]
    assert track["pool_after_manual"] == ["鸡蛋", "土豆"]
    assert track["sources_potato"] == ["voice"]
    assert set(track["recommend_input"]) == {"鸡蛋", "土豆"}
    assert ui.dishes and ui.recipe_confirmed and not ui.pool_confirm
    assert ui.cook is None
    assert len(listen_calls) == 1
    ev = _events(tmp_path)
    assert any(e["event"] == "voice_heard" and e.get("text") == add["text"]
               and e.get("source") == "ambient" for e in ev), ev
    added = [e for e in ev if e["event"] == "voice_added"]
    assert len(added) == 1 and added[0].get("source") == "voice", added
    confirmed = next(e for e in ev if e["event"] == "pool_confirmed")
    assert confirmed.get("source") == "voice" and confirmed.get("trigger") == confirm["text"]
    assert not any(e["event"] == "recipe_start" for e in ev)
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = _audit_rows(tmp_path)
    assert any(r["kind"] == "pool" and r["action"] == "add"
               and r["meta"].get("source") == "voice"
               and "土豆" in r["title"] + r["summary"] for r in rows), rows