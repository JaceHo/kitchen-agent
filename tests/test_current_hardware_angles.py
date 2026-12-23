#!/usr/bin/env python3
"""当前用户使用场景 · 六角度真硬件声学回环（dev mode：Mac mini 扬声器 + USB 麦克风 + SenseVoice）。

在 `test_ui_voice_omni_angles.py`（全 fake）与 `test_hardware_dev_angles.py`（H1-H6 基础声学回环）
之后，把 **当前菜谱语音闭环/Omni/换步纠错** 放进真实物理声学链路：

  用户口述 ──播放──▶ Mac mini 扬声器 ──空气──▶ UGREEN USB 麦克风 ──▶ 真 SenseVoice ASR

- **真实硬件**：macOS `say -v Tingting` 造人声 → `scripts/dev_audio_loop.py` 播到
  `Mac mini Speakers`，从 `UGREEN USB MIC-CM564` 录音 → 真 SenseVoice 转写；
- **其余模型全部确定性 mimic**：VLM 识别 / 菜谱推荐 LLM / 手机补图 / MiniCPM-o 都不调用远端；
- 六个刁钻角度（现在的用户使用 case）：
  C1 场景/故事：摄像头 mock + 手机补图 mock + 真口述纠错「没有青椒，还有豆腐」→
              真语音「确认看推荐」→ mock 推荐 → 真语音报菜名自动开做第 1 步
  C2 用户时序/厨房时序：真 ASR「做到哪一步了 / 重复 / 换到第2步 / 换到第1步」；
              第 1 步计时到点后换到第 2 步再换回第 1 步重做，必须从此刻重新计满，
              不能立刻补响；到点再响一次，防抖不吞不同指令
  C3 厨房时序/自回声：板子口播里真的带「下一步」三个字（Mac 扬声器→USB 麦已转写证实），
              播报期间监听必须 pause，绝不把自己的话当用户口令；恢复后真人说「下一步」只走一步
  C4 用户旅程/系统时序：做菜中真语音切巡检 → mock 慢巡检 + 危险告警语音/推送不丢 +
              巡检页上做菜计时照常到点一次 + 巡检中问 AI 被拦 + 真语音切回菜谱步骤不丢不重响
  C5 用户×系统时序：真语音问「还要多久」→ 确定性 mock MiniCPM-o 带菜谱上下文回答；
              全屏问答期间旧语音/计时全让路，退出后补响计时一次，真语音「下一步」才生效
  C6 系统时序/收尾：做菜中真语音「换一道」只换推荐绝不自动开做，旧菜计时彻底失效；
              真语音「开始做」自动开做新菜，新计时只响一次，审计哈希链完整

缺失硬件/模型时整文件自动 skip（不伪装通过）；关闭用 `KITCHEN_TEST_HARDWARE=0`。
运行：
  KITCHEN_DEV_MIMIC=0 KITCHEN_TEST_HARDWARE=1 pytest tests/test_current_hardware_angles.py -q
"""
from __future__ import annotations

import fcntl
import os
import queue
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import board_ui, local_voice, settings  # noqa: E402
from kitchen.voice_flow import (classify_mode_command,  # noqa: E402
                                classify_recipe_choice,
                                is_change_dish_command)

# 复用 H1-H6 已验证的声学回环夹具与 fake maix / UI 驱动辅助
from test_hardware_dev_angles import (  # noqa: E402
    AcousticLoop, LOCK_PATH, MIC, SPEAKER,
    _base_kwargs, _events, _img, _list_devices,
    _make_ui, _press, _recipe_ready,
)

DISH_TOMATO_TOFU = {
    "name": "西红柿鸡蛋豆腐汤", "mins": 10,
    "needs": ["西红柿", "鸡蛋", "豆腐"], "missing": [],
    "steps": ["西红柿切块", "豆腐切丁", "下锅煮开出锅"],
}
DISH_TOFU = {
    "name": "清炒豆腐", "mins": 6,
    "needs": ["豆腐"], "missing": [],
    "steps": ["豆腐切块", "热锅煎香", "调味出锅"],
}
DISH_TIMER_A = {
    "name": "计时回锅肉", "mins": 8,
    "needs": ["鸡蛋"], "missing": [],
    "steps": ["下锅", "炒匀", "装盘"],
    "timers": [{"at": 1, "sec": 2, "say": "该翻面了"}],
}
DISH_TIMER_B = {
    "name": "计时菜B", "mins": 8,
    "needs": ["鸡蛋"], "missing": [],
    "steps": ["切菜", "下锅", "出锅"],
    "timers": [{"at": 1, "sec": 2, "say": "该收汁了"}],
}


@pytest.fixture()
def acoustic(tmp_path, monkeypatch):
    if (os.environ.get("KITCHEN_TEST_HARDWARE") or "1").strip() == "0":
        pytest.skip("KITCHEN_TEST_HARDWARE=0：跳过硬件声学回环")
    if (os.environ.get("KITCHEN_ENV") or "dev").strip().lower() != "dev":
        pytest.skip("仅 KITCHEN_ENV=dev 允许 Mac 本机声学回环")
    if settings.profile() != "dev":
        pytest.skip("仅 dev profile 允许 Mac 本机声学回环")
    for tool in ("say", "afconvert"):
        if shutil.which(tool) is None:
            pytest.skip(f"缺 macOS {tool} 命令，跳过硬回环")
    cfg = local_voice.voice_config()
    if not cfg.python.exists():
        pytest.skip(f"缺 voice-venv：{cfg.python}")
    ok, detail = local_voice.sensevoice_status(cfg)
    if not ok:
        pytest.skip(f"SenseVoice 未就绪：{detail}")
    helper = ROOT / "scripts" / "dev_audio_loop.py"
    if not helper.exists():
        pytest.skip("缺 scripts/dev_audio_loop.py")
    info = _list_devices(cfg.python, helper)
    devs = info.get("devices") or []
    has_out = any(d["name"] == SPEAKER and d["max_output_channels"] > 0 for d in devs)
    has_in = any(d["name"] == MIC and d["max_input_channels"] > 0 for d in devs)
    if not has_out or not has_in:
        pytest.skip(f"缺声学硬件：speaker({SPEAKER})={has_out} mic({MIC})={has_in}；"
                    f"可用={[d['name'] for d in devs]}")
    lock_fd = open(LOCK_PATH, "w")
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        monkeypatch.setenv("KITCHEN_ENV", "dev")
        monkeypatch.setenv("KITCHEN_AI_DIR", str(tmp_path / "ai"))
        monkeypatch.setenv("KITCHEN_VOICE_AUTOSTART", "0")
        monkeypatch.setenv("KITCHEN_VOICE_INPUT_DEVICE", MIC)
        monkeypatch.setenv("KITCHEN_VOICE_OUTPUT_DEVICE", SPEAKER)
        monkeypatch.setenv("KITCHEN_VOICE_LOG_DIR", str(tmp_path / "voice-logs"))
        monkeypatch.delenv("KITCHEN_VOICE_WAV", raising=False)
        monkeypatch.delenv("KITCHEN_VOICE_SERVICE_URL", raising=False)
        local_voice._get_worker("asr", cfg).start(timeout=60.0)
        yield AcousticLoop(tmp_path, cfg.python, helper)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            lock_fd.close()


# ══════════════════════════════════════════════════════════════════════
# 纯单测（不需要声学硬件）：换菜短语不能被数字正则误判成切步
# ══════════════════════════════════════════════════════════════════════
def test_change_dish_phrases_are_not_misread_as_step_switch():
    from kitchen.cooking import parse_command
    for phrase in ("换一道。", "换一道", "换一个", "换一道菜", "下一道", "换个别的"):
        assert is_change_dish_command(phrase), (phrase, parse_command(phrase))
    for phrase in ("换到第2步", "换第2步", "换到第二步", "换到第1步"):
        assert not is_change_dish_command(phrase), phrase


# ══════════════════════════════════════════════════════════════════════
# C1 · 场景/故事：多源识别 + 真口述纠错 + 真语音确认 + 报菜名自动开做
# ══════════════════════════════════════════════════════════════════════
def test_c1_story_multisource_voice_correction_confirm_and_select_autostart(tmp_path, acoustic):
    live_wav = acoustic.utterance("没有青椒，还有豆腐")
    confirm = acoustic.roundtrip("确认看推荐", tag="c1_confirm")
    choose = acoustic.roundtrip("就做清炒豆腐", tag="c1_choose")
    assert classify_recipe_choice(confirm["text"], [])[0] == "confirm", confirm
    assert classify_recipe_choice(choose["text"], ["西红柿鸡蛋豆腐汤", "清炒豆腐"]) == (
        "choose", 1), choose

    ui, touch = _make_ui()
    ui.page = "recipe"
    img = _img(tmp_path / "cam.jpg", (190, 40, 30))
    spoken: list[str] = []
    rec_calls: list[list[str]] = []
    cam_calls: list[str] = []
    upload_calls: list[list[str]] = []
    upload_requests: list[tuple] = []
    track = {"stage": 0, "t0": time.time(), "listens": 0}
    voice = local_voice.LocalVoiceInput(seconds=4.0, preload=True)
    assert voice.ready, f"SenseVoice 未就绪：{voice.error}"
    play_errors: list[str] = []

    def listen_fn(on_tick=None):
        track["listens"] += 1
        n = track["listens"]
        if n == 1:
            # 第一次点「随口说」：真 USB 麦录音，同时 Mac 扬声器播用户的话
            def _speak_user():
                time.sleep(0.45)
                try:
                    acoustic.play(live_wav)
                except Exception as e:  # noqa: BLE001
                    play_errors.append(f"{type(e).__name__}: {e}")
            th = threading.Thread(target=_speak_user, name="test-c1-user-voice",
                                  daemon=True)
            th.start()
            try:
                return voice.listen(on_tick=on_tick)
            finally:
                th.join(timeout=8.0)
        if n == 2:
            return confirm["text"]
        if n == 3:
            return choose["text"]
        raise AssertionError(f"多余的语音采集：{n}")

    def recognize(path):
        cam_calls.append(path)
        return {"ingredients": ["青椒", "西红柿"], "notes": ""}

    def request_upload(reason, dishes):
        upload_requests.append((reason, list(dishes)))

    def collect_upload(base):
        upload_calls.append(list(base))
        return {"recognized": ["鸡蛋"], "sources": 1, "failed": 0}

    def recommend(names):
        rec_calls.append(list(names))
        return {"dishes": [dict(DISH_TOMATO_TOFU), dict(DISH_TOFU)], "message": ""}

    def live():
        st = track["stage"]
        if st == 0:
            track["stage"] = 1
            return img
        if st == 1 and ui.pool_confirm and all(
                x in ui.pool.all_names() for x in ("青椒", "西红柿")):
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            track["stage"] = 2
        elif st == 2 and "鸡蛋" in ui.pool.all_names():
            touch.events.extend(_press(ui.button_rects()["recipe_voice_btn"]))
            track["stage"] = 3
        elif (st == 3 and ui.pool.is_excluded("青椒")
              and "豆腐" in ui.pool.active_names()):
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            track["stage"] = 4
        elif st == 4 and ui.dishes and ui.recipe_confirmed and rec_calls:
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            track["stage"] = 5
        elif st == 5 and ui.cook is not None and ui.cook_step:
            track["stage"] = 6
        return None

    def done():
        return (time.time() - track["t0"] > 25.0 or
                (track["stage"] == 6 and
                 any("清炒豆腐" in s or "第1步" in s for s in spoken)))

    try:
        board_ui.run_ui_loop(
            ui, lambda t: img, lambda p: {"normal": True},
            need_exit=done,
            **_base_kwargs(
                tmp_path, live_frame_fn=live,
                sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
                recognize_fn=recognize, recommend_fn=recommend,
                request_upload_fn=request_upload, collect_upload_fn=collect_upload,
                listen_fn=listen_fn,
            ),
        )
    finally:
        voice.close()

    assert not play_errors, play_errors
    assert track["stage"] == 6, f"流程没走完：stage={track['stage']}"
    assert cam_calls == [img]
    assert upload_requests and upload_calls
    assert rec_calls, "真语音确认后必须调用一次 mock 推荐"
    assert sorted(rec_calls[0]) == sorted(["西红柿", "鸡蛋", "豆腐"]), rec_calls
    assert "青椒" not in rec_calls[0], "口述「没有青椒」后不能再把青椒送去推荐"
    assert ui.pool.is_excluded("青椒")
    assert ui.pool.sources_of("西红柿") == ["camera"]
    assert ui.pool.sources_of("鸡蛋") == ["phone"]
    assert ui.pool.sources_of("豆腐") == ["voice"]
    assert ui.recipe_confirmed and ui.dishes
    assert ui.dish_idx == 1 and ui.dishes[1]["name"] == "清炒豆腐"
    assert ui.cook is not None and ui.cook.idx == 1
    assert ui.cook_step == DISH_TOFU["steps"][0]
    ev = _events(tmp_path)
    assert any(e["event"] == "voice_removed" and "青椒" in e["ingredients"]
               for e in ev), ev
    assert any(e["event"] == "voice_added" and "豆腐" in e["ingredients"]
               and e.get("source") == "voice" for e in ev), ev
    assert any(e["event"] == "voice_select" and e.get("dish") == "清炒豆腐"
               and e.get("idx") == 1 for e in ev), ev
    assert any(e["event"] == "recipe_start" and e.get("dish") == "清炒豆腐"
               and e.get("via") == "voice" for e in ev), ev
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = audit_mod.read_audit(audit_path)
    assert any(r["kind"] == "select" and r["action"] == "choose"
               and "清炒豆腐" in r["title"] for r in rows), rows
    assert any(r["kind"] == "cook" and r["action"] == "start"
               and "清炒豆腐" in r["title"] and r["meta"].get("via") == "voice"
               for r in rows), rows


# ══════════════════════════════════════════════════════════════════════
# C2 · 用户时序/厨房时序：真 ASR 过程追问 + 换步纠错 + 计时重新锚定
# ══════════════════════════════════════════════════════════════════════
def test_c2_real_asr_status_repeat_switch_rearms_timer_from_now(tmp_path, acoustic):
    status = acoustic.roundtrip("做到哪一步了", tag="c2_status")
    repeat = acoustic.roundtrip("重复", tag="c2_repeat")
    to2 = acoustic.roundtrip("换到第2步", tag="c2_to2")
    to1 = acoustic.roundtrip("换到第1步", tag="c2_to1")
    assert "做到哪一步" in status["text"], status
    assert "重复" in repeat["text"], repeat
    assert "第二步" in to2["text"] or "第2步" in to2["text"], to2
    assert "第一步" in to1["text"] or "第1步" in to1["text"], to1
    from kitchen.cooking import parse_command
    assert parse_command(status["text"])[0] == "status"
    assert parse_command(repeat["text"])[0] == "repeat"
    assert parse_command(to2["text"]) == ("switch", 2)
    assert parse_command(to1["text"]) == ("switch", 1)

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TIMER_A)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "first_fire_at": 0.0,
             "switched2_at": 0.0, "rearmed_at": 0.0, "timer_seen_at": 0.0,
             "early_after_rearm": False}

    def callout(msg):
        spoken.append(msg)

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            q.put(status["text"])
            q.put(repeat["text"])
            track["stage"] = 1
        elif st == 1 and ui.cook is not None and 1 in ui.cook._fired:
            # 第 1 步计时第一次到点（正常响）→ 用户换到第 2 步
            track["first_fire_at"] = time.time()
            q.put(to2["text"])
            track["stage"] = 2
        elif st == 2 and ui.cook is not None and ui.cook.idx == 2:
            if not track["switched2_at"]:
                track["switched2_at"] = time.time()
            if time.time() - track["switched2_at"] >= 0.5:
                # 换回第 1 步重做：带计时的步必须从此刻重新计满，不能立刻补响
                q.put(to1["text"])
                track["stage"] = 3
        elif (st == 3 and ui.cook is not None and ui.cook.idx == 1
              and ui.cook_step == "下锅"):
            if not track["rearmed_at"]:
                track["rearmed_at"] = time.time()
            # switch 回第 1 步会先 discard(1)，排空后再到点才算第二次真到点
            track["stage"] = 4
        elif st == 4 and 1 in ui.cook._fired:
            elapsed = time.time() - track["rearmed_at"]
            if elapsed < 1.5:
                track["early_after_rearm"] = True
            track["timer_seen_at"] = time.time()
            track["stage"] = 5
        return None

    def done():
        if time.time() - track["t0"] > 25.0:
            return True
        timer_msgs = [s for s in spoken if "计时到了" in s]
        return (track["stage"] == 5 and len(timer_msgs) >= 2 and
                time.time() - track["timer_seen_at"] > 0.35)

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 5, track
    assert not track["early_after_rearm"], "换回第1步后计时必须从此刻重新计满，不能立刻响"
    assert track["timer_seen_at"] - track["rearmed_at"] >= 1.5, track
    assert track["first_fire_at"] < track["switched2_at"]
    assert ui.cook is not None and ui.cook.idx == 1 and ui.cook_step == "下锅"
    assert ui.cook._fired == {1}
    assert any("做到第1步" in s and "当前：下锅" in s for s in spoken), spoken
    assert any("重复一遍：第1步，下锅" in s for s in spoken), spoken
    assert any("第2步，炒匀" in s for s in spoken), spoken
    assert sum(1 for s in spoken if "第1步，下锅" in s) >= 2, spoken
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 2, spoken
    assert all("计时回锅肉" in s and "该翻面了" in s for s in timer_msgs), timer_msgs
    ev = _events(tmp_path)
    cmds = [e["text"] for e in ev if e["event"] == "voice_cook_cmd"]
    assert cmds == [status["text"], repeat["text"], to2["text"], to1["text"]], cmds
    assert not any(e.get("deduped") for e in ev if e["event"] == "voice_cook_cmd"), ev
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert [e["fired"] for e in timer_events] == [[1], [1]], timer_events


# ══════════════════════════════════════════════════════════════════════
# C3 · 厨房时序/自回声：播报里的「下一步」不能触发自己；真人再喊只走一步
# ══════════════════════════════════════════════════════════════════════
def test_c3_speaker_tts_command_echo_is_paused_then_real_next_advances_once(tmp_path, acoustic):
    status = acoustic.roundtrip("做到哪一步了", tag="c3_status")
    nxt = acoustic.roundtrip("下一步", tag="c3_next")
    assert "做到哪一步" in status["text"], status
    assert "下一步" in nxt["text"], nxt

    ui, touch = _make_ui()
    _recipe_ready(ui, [{
        "name": "清炒时蔬", "mins": 6, "needs": ["鸡蛋"], "missing": [],
        "steps": ["下锅", "炒匀", "装盘"],
    }])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    trace: list[tuple] = []
    listener = {"paused": False}
    echo = {"heard": "", "paused_during_play": None, "done": False}
    echo_done = threading.Event()
    echo_resumed = threading.Event()
    track = {"stage": 0, "t0": time.time(), "status_sent": False,
             "echo_done_at": 0.0, "next_sent": False, "next_sent_at": 0.0}

    def callout(msg):
        trace.append(("speak_start", msg))
        if "下一步：" in msg:
            heard = acoustic.roundtrip(msg, tag="c3_tts_echo")
            echo["heard"] = heard["text"]
            echo["paused_during_play"] = listener["paused"]
            # 模拟常驻监听：只有未 pause 时才会把这句话投回语音队列
            if not listener["paused"]:
                q.put(heard["text"])
            echo["done"] = True
            echo_done.set()
        spoken.append(msg)
        trace.append(("speak_end", msg))

    def watch_pause():
        listener["paused"] = True
        trace.append(("pause", ""))

    def watch_resume():
        listener["paused"] = False
        trace.append(("resume", ""))
        if echo["done"]:
            echo_resumed.set()

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            q.put(status["text"])
            track["status_sent"] = True
            track["stage"] = 1
        elif st == 1 and echo_done.is_set() and echo_resumed.is_set():
            track["echo_done_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["echo_done_at"] >= 0.7:
            q.put(nxt["text"])
            track["next_sent"] = True
            track["next_sent_at"] = time.time()
            track["stage"] = 3
        elif (st == 3 and ui.cook is not None and ui.cook.idx == 2
              and time.time() - track["next_sent_at"] >= 0.7):
            track["stage"] = 4
        return None

    def done():
        return time.time() - track["t0"] > 25.0 or track["stage"] == 4

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            watch_pause_fn=watch_pause, watch_resume_fn=watch_resume,
        ),
    )
    assert track["stage"] == 4, track
    assert echo["done"], "带「下一步」的板子口播没有通过真实声学链路播出"
    assert ("下一步" in echo["heard"]) or ("炒匀" in echo["heard"]), echo
    assert echo["paused_during_play"] is True
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook_step == "炒匀"
    assert not ui.cook.done
    # 板子自己的播报序列：pause → speak_start(含下一步) → speak_end → resume
    idx = next(i for i, x in enumerate(trace)
               if x[0] == "speak_start" and "下一步：" in x[1])
    assert trace[idx - 1] == ("pause", ""), trace
    end = next(i for i in range(idx + 1, len(trace)) if trace[i][0] == "speak_end")
    assert trace[end + 1] == ("resume", ""), trace
    ev = _events(tmp_path)
    cmds = [e["text"] for e in ev if e["event"] == "voice_cook_cmd"]
    assert cmds == [status["text"], nxt["text"]], (
        f"自回声不能进 cook 指令；真人「下一步」只能生效一次：{cmds}")
    assert sum(1 for e in ev if e["event"] == "voice_cook_cmd") == 2


# ══════════════════════════════════════════════════════════════════════
# C4 · 用户旅程/系统时序：做菜中真语音切巡检 + 慢巡检危险告警 + 计时不丢
# ══════════════════════════════════════════════════════════════════════
def test_c4_voice_patrol_switch_mid_cook_keeps_timer_and_danger_alert(tmp_path, acoustic):
    to_patrol = acoustic.roundtrip("开始巡检", tag="c4_patrol")
    to_recipe = acoustic.roundtrip("菜谱模式", tag="c4_recipe")
    assert classify_mode_command(to_patrol["text"]) == "patrol", to_patrol
    assert classify_mode_command(to_recipe["text"]) == "recipe", to_recipe

    ui, touch = _make_ui()
    ui.page = "recipe"
    ui.omni_available = True
    _recipe_ready(ui, [dict(DISH_TIMER_A)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    voice_calls: list[str] = []
    push_calls: list[str] = []
    spoken: list[str] = []
    listen_calls: list[str] = []
    started, release = threading.Event(), threading.Event()
    analyze_calls: list[str] = []
    now = time.time()
    state0 = settings_state = None
    from kitchen.state import KitchenState
    state0 = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                          away_since=now - 120, updated_ts=now, last_risk="safe")
    track = {"stage": 0, "t0": time.time(), "patrol_queued": False,
             "omni_clicked": False, "voice_clicked": False,
             "recipe_back_at": 0.0}

    def analyze(path):
        analyze_calls.append(path)
        started.set()
        release.wait(5.0)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "画面正常", "confidence": "高", "person_present": False}

    def listen_fn(on_tick=None):
        listen_calls.append("voice_btn")
        return to_recipe["text"]

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            q.put(to_patrol["text"])
            track["patrol_queued"] = True
            track["stage"] = 1
        elif st == 1 and ui.page == "patrol" and started.is_set():
            if not track["omni_clicked"]:
                q.put("问AI")
                track["omni_clicked"] = True
            blocked = any(e["event"] == "omni_blocked" for e in _events(tmp_path))
            timer_spoken = any("计时到了" in s for s in voice_calls)
            if blocked and timer_spoken:
                release.set()
                track["stage"] = 2
        elif st == 2 and ui.page == "patrol" and ui.risk == "danger":
            alert_spoken = any("风险danger" in s for s in voice_calls)
            alert_pushed = any("风险danger" in s for s in push_calls)
            if alert_spoken and alert_pushed and not track["voice_clicked"]:
                touch.events.extend(_press(ui.button_rects()["voice_btn"]))
                track["voice_clicked"] = True
                track["stage"] = 3
        elif st == 3 and ui.page == "recipe":
            track["recipe_back_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and time.time() - track["recipe_back_at"] >= 0.6:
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
            state=state0, mode="away", omni_available=True,
            targets=[{"id": "stove", "label": "灶台"},
                     {"id": "person", "label": "人在场"}],
            sinks={"screen_alert": ui.alert_sink,
                   "voice_callout": voice_calls.append,
                   "push": push_calls.append,
                   "manual_confirm": ui.alert_sink,
                   "log_only": lambda m: None},
            listen_fn=listen_fn,
        ),
    )
    assert track["stage"] == 5, track
    assert len(analyze_calls) == 1, analyze_calls
    assert listen_calls == ["voice_btn"], listen_calls
    assert ui.page == "recipe"
    assert ui.cook is not None and ui.cook.idx == 1 and ui.cook_step == "下锅"
    assert ui.risk == "danger" and ui.alert
    timer_msgs = [s for s in voice_calls if "计时到了" in s]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], voice_calls
    alert_voice = [s for s in voice_calls if "风险danger" in s]
    alert_push = [s for s in push_calls if "风险danger" in s]
    assert alert_voice and "离开厨房" in alert_voice[0], voice_calls
    assert alert_push and "离开厨房" in alert_push[0], push_calls
    ev = _events(tmp_path)
    blocked = [e for e in ev if e["event"] == "omni_blocked"]
    assert blocked and blocked[0]["reason"] == "patrol_running"
    assert not any(e["event"] == "omni_start" for e in ev)
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [(m["target"], m.get("source")) for m in modes] == [
        ("patrol", "ambient"), ("recipe", "voice_btn")], modes
    assert modes[1]["text"] == to_recipe["text"]
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events


# ══════════════════════════════════════════════════════════════════════
# C5 · 用户×系统时序：真语音问 Omni（mock MiniCPM-o）；全屏让路，退出补响
# ══════════════════════════════════════════════════════════════════════
def test_c5_real_voice_omni_mock_pauses_timer_and_restores_once(tmp_path, acoustic):
    question = acoustic.roundtrip("为什么先下锅", tag="c5_question")
    nxt = acoustic.roundtrip("下一步", tag="c5_next")
    patrol = acoustic.roundtrip("开始巡检", tag="c5_patrol")
    assert "为什么" in question["text"], question
    assert "下一步" in nxt["text"], nxt
    assert classify_mode_command(patrol["text"]) == "patrol", patrol

    ui, touch = _make_ui()
    _recipe_ready(ui, [{
        "name": "计时菜A", "mins": 5, "needs": ["鸡蛋"], "missing": [],
        "steps": ["下锅", "炒匀", "装盘"],
        "timers": [{"at": 1, "sec": 2, "say": "该翻面了"}],
    }])
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    trace: list[tuple] = []
    started_ctx: dict = {}
    stopped: list[str] = []
    state = {"stage": 0, "t0": time.time(), "two_at": 0.0,
             "omni_active_at": 0.0, "stop_at": 0.0, "sent_old": False,
             "timer_during_omni": False, "cmds_during_omni": 0,
             "mode_during_omni": False, "next_sent": False,
             "next_sent_at": 0.0, "reply": ""}

    def callout(msg):
        trace.append(("speak", msg))
        spoken.append(msg)

    def watch_pause():
        trace.append(("pause", ""))

    def watch_resume():
        trace.append(("resume", ""))

    def start_fn(ctx):
        started_ctx.update({k: v for k, v in ctx.items() if k != "on_event"})
        sid = 71
        ctx["on_event"](sid, "ready", {})
        reply = (f"你问「{question['text']}」：{ctx.get('dish')}第1步先按要求做，"
                 "按当前步骤来，约还要两分钟。")
        ctx["on_event"](sid, "text", {"text": reply})
        return {"ok": True, "mode": "inline", "session_id": sid}

    def stop_fn():
        stopped.append(ui.omni_state)

    def live():
        st = state["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1 and len(spoken) >= 2:
            state["two_at"] = time.time()
            state["stage"] = 1
        elif st == 1 and time.time() - state["two_at"] >= 0.5:
            # 单入口：点一下「语音」直接问开放问题 → 自动进入全屏 Omni
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            state["stage"] = 2
        elif st == 2 and ui.omni_state == "active" and ui.omni_reply:
            state["reply"] = ui.omni_reply
            state["omni_active_at"] = time.time()
            if ui.cook is not None:
                ui.cook._t0 = time.time() - 10.0
            q.put(nxt["text"])
            q.put(patrol["text"])
            state["sent_old"] = True
            state["stage"] = 3
        elif st == 3:
            if any("计时到了" in s for s in spoken):
                state["timer_during_omni"] = True
            ev = _events(tmp_path)
            state["cmds_during_omni"] = sum(
                1 for e in ev if e["event"] == "voice_cook_cmd")
            state["mode_during_omni"] = any(
                e["event"] == "voice_mode_switch" for e in ev)
            if time.time() - state["omni_active_at"] >= 0.7:
                touch.events.extend(_press(ui.button_rects()["omni_stop"]))
                state["stage"] = 4
        elif st == 4 and not ui.omni_state:
            state["stop_at"] = time.time()
            state["stage"] = 5
        elif st == 5:
            if any("计时到了" in s for s in spoken):
                state["stage"] = 6
        elif st == 6 and not state["next_sent"] and time.time() - state["stop_at"] >= 0.4:
            q.put(nxt["text"])
            state["next_sent"] = True
            state["next_sent_at"] = time.time()
            state["stage"] = 7
        elif (st == 7 and ui.cook is not None and ui.cook.idx == 2
              and time.time() - state["next_sent_at"] >= 0.7):
            state["stage"] = 8
        return None

    def done():
        return time.time() - state["t0"] > 25.0 or state["stage"] == 8

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            listen_fn=lambda on_tick=None: question["text"],
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=stop_fn,
            watch_pause_fn=watch_pause, watch_resume_fn=watch_resume,
        ),
    )
    assert state["stage"] == 8, state
    assert started_ctx.get("page") == "recipe"
    assert started_ctx.get("dish") == "计时菜A"
    assert started_ctx.get("step") == "下锅"
    assert started_ctx.get("ingredients") == ["鸡蛋"]
    assert started_ctx.get("initial_question") == question["text"]
    assert "为什么" in state["reply"] and "两分钟" in state["reply"] \
        and "计时菜A" in state["reply"], state["reply"]
    assert stopped == ["active"], stopped
    assert not state["timer_during_omni"], "Omni 全屏期间计时器不能抢答"
    assert state["cmds_during_omni"] == 0, "Omni 期间旧语音必须被丢弃"
    assert not state["mode_during_omni"], "Omni 期间不能被旧语音切页"
    assert ui.page == "recipe"
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook_step == "炒匀"
    assert not ui.cook.done
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], spoken
    idx = next(i for i, x in enumerate(trace) if x == ("speak", timer_msgs[0]))
    assert trace[idx - 1] == ("pause", "") and trace[idx + 1] == ("resume", ""), trace
    ev = _events(tmp_path)
    names = [e["event"] for e in ev]
    assert "omni_start" in names and "omni_ready" in names and "omni_stop" in names
    assert any(e["event"] == "omni_text" for e in ev)
    assert not any(e["event"] == "voice_mode_switch" for e in ev)
    cmds = [e["text"] for e in ev if e["event"] == "voice_cook_cmd"]
    assert cmds == [nxt["text"]], f"旧语音应丢弃，退出后的「下一步」只生效一次：{cmds}"
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events


# ══════════════════════════════════════════════════════════════════════
# C6 · 系统时序/收尾：做菜中真语音换一道不自动开做，旧计时失效，新菜重开
# ══════════════════════════════════════════════════════════════════════
def test_c6_voice_change_dish_mid_cook_drops_old_timer_then_start_new(tmp_path, acoustic):
    change = acoustic.roundtrip("下一道菜", tag="c6_change")
    start = acoustic.roundtrip("开始做", tag="c6_start")
    assert is_change_dish_command(change["text"]), change
    assert classify_recipe_choice(start["text"], ["计时回锅肉", "计时菜B"]) == (
        "start", None), start

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TIMER_A), dict(DISH_TIMER_B)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    spoken: list[str] = []
    listen_calls: list[int] = []
    track = {"stage": 0, "t0": time.time(), "old_cook": None,
             "switched_at": 0.0, "switch_snapshot": None,
             "new_cook": None, "timer_at": 0.0}

    def listen_fn(on_tick=None):
        listen_calls.append(len(listen_calls) + 1)
        return change["text"] if len(listen_calls) == 1 else start["text"]

    def callout(msg):
        spoken.append(msg)

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            track["old_cook"] = ui.cook
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            track["stage"] = 1
        elif st == 1 and ui.cook is None and ui.dishes and ui.dish_idx == 1:
            track["switched_at"] = time.time()
            # 旧会话已经被丢弃；把它的计时拨到过点，绝不能借旧对象再响
            track["old_cook"]._t0 = time.time() - 10.0
            track["switch_snapshot"] = {
                "cook": ui.cook, "dish_idx": ui.dish_idx,
                "starts": sum(1 for e in _events(tmp_path)
                              if e["event"] == "recipe_start"),
            }
            track["stage"] = 2
        elif st == 2 and time.time() - track["switched_at"] >= 0.6:
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            track["stage"] = 3
        elif (st == 3 and ui.cook is not None and ui.cook.idx == 1
              and ui.dishes[ui.dish_idx]["name"] == "计时菜B"):
            track["new_cook"] = ui.cook
            ui.cook._t0 = time.time() - 10.0
            track["stage"] = 4
        elif st == 4:
            timer = [s for s in spoken if "计时到了" in s and "计时菜B" in s]
            if timer:
                track["timer_at"] = time.time()
                track["stage"] = 5
        return None

    def done():
        return (time.time() - track["t0"] > 25.0 or
                (track["stage"] == 5 and time.time() - track["timer_at"] > 0.35))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            listen_fn=listen_fn,
        ),
    )
    assert track["stage"] == 5, track
    assert listen_calls == [1, 2], listen_calls
    snap = track["switch_snapshot"]
    assert snap["cook"] is None, "做菜中「换一道」只换推荐，不得自动开做"
    assert snap["dish_idx"] == 1 and snap["starts"] == 1
    assert not any("该翻面了" in s for s in spoken), spoken
    assert track["new_cook"] is not None and track["new_cook"] is not track["old_cook"]
    assert ui.cook is track["new_cook"]
    assert ui.dish_idx == 1 and ui.dishes[1]["name"] == "计时菜B"
    assert ui.cook.idx == 1 and ui.cook_step == "切菜"
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "计时菜B" in timer_msgs[0] \
        and "该收汁了" in timer_msgs[0], spoken
    ev = _events(tmp_path)
    assert any(e["event"] == "recipe_switch_dish" and e.get("dish") == "计时菜B"
               and e.get("idx") == 1 for e in ev), ev
    starts = [e for e in ev if e["event"] == "recipe_start"]
    assert [e["dish"] for e in starts] == ["计时回锅肉", "计时菜B"], starts
    assert starts[1].get("via") == "voice", starts
    assert any(e["event"] == "voice_select" and e.get("dish") == "计时菜B"
               and e.get("idx") == 1 for e in ev), ev
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = audit_mod.read_audit(audit_path)
    assert any(r["kind"] == "select" and r["action"] == "switch_dish"
               and "计时菜B" in r["title"] for r in rows), rows
    assert any(r["kind"] == "select" and r["action"] == "choose"
               and "计时菜B" in r["title"] for r in rows), rows
    assert any(r["kind"] == "cook" and r["action"] == "start"
               and "计时菜B" in r["title"] and r["meta"].get("via") == "voice"
               for r in rows), rows

# ══════════════════════════════════════════════════════════════════════
# D1-D6 · 第二轮当前用户刁钻角度（模式切换社交反馈/做菜中插话/口误/
# 计时承诺/Omni 掉线恢复/巡检 only-output 与回菜谱续做）
# ══════════════════════════════════════════════════════════════════════
def _canvas_text(ui) -> str:
    disp = getattr(ui, "_disp", None)
    last = getattr(disp, "last", None) if disp is not None else None
    return "".join(str(t[2]) for t in (getattr(last, "texts", None) or []))


def test_d1_real_voice_mode_switch_has_synced_speech_and_screen_notice(
        tmp_path, acoustic):
    to_recipe = acoustic.roundtrip("今晚吃什么", tag="d1_recipe")
    to_patrol = acoustic.roundtrip("开始巡检", tag="d1_patrol")
    assert classify_mode_command(to_recipe["text"]) == "recipe", to_recipe
    assert classify_mode_command(to_patrol["text"]) == "patrol", to_patrol

    ui, _touch = _make_ui()
    ui.page = "patrol"
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0}

    def live():
        st = track["stage"]
        if st == 0 and time.time() - track["t0"] >= 0.2:
            q.put(to_recipe["text"])
            track["stage"] = 1
        elif (st == 1 and ui.page == "recipe"
              and any("已进入烹饪模式" in s for s in spoken)):
            track["recipe_notice"] = ui.notice
            track["recipe_canvas"] = _canvas_text(ui)
            track["recipe_spoken"] = list(spoken)
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["step_at"] >= 0.35:
            q.put(to_patrol["text"])
            track["stage"] = 3
        elif (st == 3 and ui.page == "patrol"
              and any("回到巡检模式" in s for s in spoken)):
            track["patrol_notice"] = ui.notice
            track["patrol_canvas"] = _canvas_text(ui)
            track["patrol_spoken"] = list(spoken)
            track["step_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and time.time() - track["step_at"] >= 0.35:
            # 已在巡检模式又喊一次：也要有自然确认与屏显，不静默/不误清状态
            q.put(to_patrol["text"])
            track["stage"] = 5
        elif (st == 5 and any("我就在巡检模式呢" in s for s in spoken)):
            track["same_notice"] = ui.notice
            track["same_canvas"] = _canvas_text(ui)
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
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 7, track
    assert ui.page == "patrol"
    assert ui.cook is None and not ui.dishes and ui.pool.all_names() == []

    rec = "".join(track["recipe_spoken"])
    assert "已进入烹饪模式" in rec and "做啥" in rec and "食材" in rec, rec
    assert "已切到烹饪模式" in track["recipe_notice"]
    assert "已切到烹饪模式" in track["recipe_canvas"]
    assert "镜头" in track["recipe_canvas"]

    pat = "".join(track["patrol_spoken"])
    assert "回到巡检模式" in pat and "灶台" in pat and "水槽" in pat, pat
    assert "已回到巡检模式" in track["patrol_notice"]
    assert "已回到巡检模式" in track["patrol_canvas"]

    assert "我就在巡检模式呢" in "".join(spoken)
    assert "就在巡检模式" in track["same_notice"]
    assert "就在巡检模式" in track["same_canvas"]

    ev = _events(tmp_path)
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [(m.get("target"), m.get("changed"), m.get("from_page")) for m in modes] == [
        ("recipe", True, "patrol"),
        ("patrol", True, "recipe"),
        ("patrol", False, "patrol"),
    ], modes


def test_d2_cooking_tonight_eat_reports_progress_without_resetting_step_or_timer(
        tmp_path, acoustic):
    ask = acoustic.roundtrip("今晚吃什么", tag="d2_ask")
    assert classify_mode_command(ask["text"]) == "recipe", ask

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TIMER_A)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "sent_at": 0.0,
             "fired_at": 0.0, "step_at": 0.0}

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            track["sent_at"] = time.time()
            q.put(ask["text"])
            track["stage"] = 1
        elif (st == 1 and any("做到第1步" in s and "下锅" in s for s in spoken)):
            track["notice_after_ask"] = ui.notice
            track["canvas_after_ask"] = _canvas_text(ui)
            track["recipe_status_after_ask"] = ui.recipe_status
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and any("计时到了" in s for s in spoken):
            track["fired_at"] = time.time()
            track["step_at"] = time.time()
            track["stage"] = 3
        elif st == 3 and time.time() - track["step_at"] >= 0.5:
            track["stage"] = 4
        return None

    def done():
        return time.time() - track["t0"] > 20.0 or track["stage"] == 4

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 4, track
    assert ui.page == "recipe"
    assert ui.cook is not None and ui.cook.idx == 1 and ui.cook_step == "下锅"
    assert ui.cook._fired == {1}
    assert "做到第1步" in track["recipe_status_after_ask"] \
        and "下锅" in track["recipe_status_after_ask"]
    assert track["notice_after_ask"] == "", \
        f"做菜中问「今晚吃什么」不该被模式提示条遮住：{track['notice_after_ask']}"
    assert "烹饪模式" not in track["canvas_after_ask"] and "菜谱模式" not in track["canvas_after_ask"], track["canvas_after_ask"]
    assert "做到第1步" in track["canvas_after_ask"], track["canvas_after_ask"]
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], spoken
    assert 1.5 <= track["fired_at"] - track["sent_at"] <= 3.2, track
    ev = _events(tmp_path)
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert len(modes) == 1 and modes[0].get("changed") is False \
        and modes[0].get("target") == "recipe", modes
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events
    starts = [e for e in ev if e["event"] == "recipe_start"]
    assert len(starts) == 1, f"点开始教学仅一次 recipe_start，插话不得再开做：{starts}"
    assert not any(e["event"] == "voice_cook_cmd" for e in ev)


def test_d3_reject_and_out_of_range_choice_never_start_then_ordinal_starts(
        tmp_path, acoustic):
    reject = acoustic.roundtrip("不要第一个", tag="d3_reject")
    third = acoustic.roundtrip("第三个", tag="d3_third")
    first = acoustic.roundtrip("第一个", tag="d3_first")
    names = [DISH_TOMATO_TOFU["name"], DISH_TOFU["name"]]
    assert classify_recipe_choice(reject["text"], names) == ("reject", 0), reject
    assert classify_recipe_choice(third["text"], names) == ("choose", 2), third
    assert classify_recipe_choice(first["text"], names) == ("choose", 0), first

    ui, _touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TOMATO_TOFU), dict(DISH_TOFU)], ingredients=["鸡蛋"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0}

    def has_event(name):
        return any(e["event"] == name for e in _events(tmp_path))

    def live():
        st = track["stage"]
        if st == 0 and time.time() - track["t0"] >= 0.15:
            q.put(reject["text"])
            track["stage"] = 1
        elif (st == 1 and has_event("voice_select_rejected")
              and any("不做" in s and DISH_TOMATO_TOFU["name"] in s for s in spoken)):
            track["cook_after_reject"] = ui.cook is not None
            track["idx_after_reject"] = ui.dish_idx
            track["confirmed_after_reject"] = ui.recipe_confirmed
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["step_at"] >= 0.3:
            q.put(third["text"])
            track["stage"] = 3
        elif (st == 3 and has_event("voice_select_out_of_range")
              and any("只有 2 道菜" in s for s in spoken)):
            track["cook_after_oor"] = ui.cook is not None
            track["idx_after_oor"] = ui.dish_idx
            track["step_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and time.time() - track["step_at"] >= 0.3:
            q.put(first["text"])
            track["stage"] = 5
        elif (st == 5 and ui.cook is not None and ui.cook.idx == 1
              and has_event("voice_select")):
            track["selected"] = ui.dishes[ui.dish_idx]["name"]
            track["step"] = ui.cook_step
            track["step_at"] = time.time()
            track["stage"] = 6
        elif st == 6 and time.time() - track["step_at"] >= 0.45:
            track["stage"] = 7
        return None

    def done():
        return time.time() - track["t0"] > 20.0 or track["stage"] == 7

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 7, track
    assert track["cook_after_reject"] is False
    assert track["idx_after_reject"] == 0
    assert track["confirmed_after_reject"] is True
    assert track["cook_after_oor"] is False
    assert track["idx_after_oor"] == 0
    assert track["selected"] == DISH_TOMATO_TOFU["name"]
    assert track["step"] == "西红柿切块"
    assert ui.cook is not None and ui.cook.idx == 1

    ev = _events(tmp_path)
    rejected = [e for e in ev if e["event"] == "voice_select_rejected"]
    assert len(rejected) == 1 and rejected[0].get("idx") == 0 \
        and rejected[0].get("dish") == DISH_TOMATO_TOFU["name"], rejected
    oor = [e for e in ev if e["event"] == "voice_select_out_of_range"]
    assert len(oor) == 1 and oor[0].get("count") == 2 and oor[0].get("text") == third["text"], oor
    selects = [e for e in ev if e["event"] == "voice_select"]
    assert len(selects) == 1 and selects[0].get("dish") == DISH_TOMATO_TOFU["name"] \
        and selects[0].get("idx") == 0, selects
    starts = [e for e in ev if e["event"] == "recipe_start"]
    assert len(starts) == 1 and starts[0].get("via") == "voice", starts

    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = audit_mod.read_audit(audit_path)
    choose_rows = [r for r in rows if r["kind"] == "select"
                   and r["action"] == "choose"]
    start_rows = [r for r in rows if r["kind"] == "cook"
                  and r["action"] == "start"]
    assert len(choose_rows) == 1 and len(start_rows) == 1
    assert choose_rows[0]["meta"].get("dish") == DISH_TOMATO_TOFU["name"]
    assert start_rows[0]["meta"].get("via") == "voice"


def test_d4_status_and_repeat_do_not_postpone_timer_or_change_step(
        tmp_path, acoustic):
    status = acoustic.roundtrip("做到哪一步了", tag="d4_status")
    repeat = acoustic.roundtrip("重复", tag="d4_repeat")
    from kitchen.cooking import parse_command
    assert parse_command(status["text"])[0] == "status", status
    assert parse_command(repeat["text"])[0] == "repeat", repeat

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TIMER_A)])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[tuple[float, str]] = []
    track = {"stage": 0, "t0": time.time(), "queued_at": 0.0,
             "fired_at": 0.0, "step_at": 0.0}

    def callout(msg):
        spoken.append((time.time(), msg))

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            track["t0_clock"] = ui.cook._t0
            track["queued_at"] = time.time()
            q.put(status["text"])
            q.put(repeat["text"])
            track["stage"] = 1
        elif st == 1 and any("计时到了" in s for _, s in spoken):
            track["fired_at"] = time.time()
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["step_at"] >= 0.7:
            track["stage"] = 3
        return None

    def done():
        return time.time() - track["t0"] > 20.0 or track["stage"] == 3

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 3, track
    msgs = [s for _, s in spoken]
    assert any("做到第1步" in s and "下锅" in s and "本步计时还有约" in s
               for s in msgs), msgs
    assert any("重复一遍：第1步，下锅" in s for s in msgs), msgs
    timer_msgs = [s for s in msgs if "计时到了" in s]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], msgs
    assert 1.6 <= track["fired_at"] - track["queued_at"] <= 3.2, track
    assert ui.cook is not None and ui.cook.idx == 1 and ui.cook_step == "下锅"
    assert ui.cook._fired == {1}
    assert ui.cook._t0 == track["t0_clock"], "问进度/重复不得重置计时起点"
    ev = _events(tmp_path)
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [e["text"] for e in cmds] == [status["text"], repeat["text"]], cmds
    assert not any(e.get("deduped") for e in cmds), cmds
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events


def test_d5_omni_backend_error_clears_stale_voice_and_restores_timer_once(
        tmp_path, acoustic):
    nxt = acoustic.roundtrip("下一步", tag="d5_next")
    patrol = acoustic.roundtrip("开始巡检", tag="d5_patrol")
    assert "下一步" in nxt["text"], nxt
    assert classify_mode_command(patrol["text"]) == "patrol", patrol

    ui, touch = _make_ui()
    _recipe_ready(ui, [dict(DISH_TIMER_A)])
    ui.omni_available = True
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    stops: list[str] = []
    omni = {"ctx": None, "sid": 81}
    track = {"stage": 0, "t0": time.time(), "active_at": 0.0,
             "error_emit_at": 0.0, "timer_at": 0.0, "next_sent_at": 0.0,
             "step_at": 0.0}

    def start_fn(ctx):
        omni["ctx"] = ctx
        ctx["on_event"](omni["sid"], "ready", {})
        ctx["on_event"](omni["sid"], "text",
                        {"text": "在做第1步，先下锅，约还要两分钟。"})
        return {"ok": True, "mode": "inline", "session_id": omni["sid"]}

    def stop_fn():
        stops.append(ui.omni_state)

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1 \
                and len(spoken) >= 1:
            q.put("问AI")
            track["stage"] = 1
        elif st == 1 and ui.omni_state == "active" and ui.omni_reply:
            track["active_at"] = time.time()
            # Omni 占着全屏/扬声器时计时已过点：先让它在会话期间忍住
            if ui.cook is not None:
                ui.cook._t0 = time.time() - 10.0
            q.put(nxt["text"])
            q.put(patrol["text"])
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["step_at"] >= 0.35:
            ev = _events(tmp_path)
            track["stale_cmds"] = sum(
                1 for e in ev if e["event"] == "voice_cook_cmd")
            track["stale_modes"] = sum(
                1 for e in ev if e["event"] == "voice_mode_switch")
            track["timer_during_omni"] = any("计时到了" in s for s in spoken)
            track["error_emit_at"] = time.time()
            omni["ctx"]["on_event"](omni["sid"], "error",
                                    {"error": "mock_omni_disconnected"})
            track["stage"] = 3
        elif st == 3 and not ui.omni_state:
            track["exit_at"] = time.time()
            track["omni_status_after_error"] = ui.omni_status
            track["step_at"] = time.time()
            track["stage"] = 4
        elif st == 4 and any("计时到了" in s for s in spoken):
            track["timer_at"] = time.time()
            track["step_at"] = time.time()
            track["stage"] = 5
        elif st == 5 and time.time() - track["step_at"] >= 0.4:
            q.put(nxt["text"])
            track["next_sent_at"] = time.time()
            track["stage"] = 6
        elif st == 6 and ui.cook is not None and ui.cook.idx == 2:
            track["step_at"] = time.time()
            track["stage"] = 7
        elif st == 7 and time.time() - track["step_at"] >= 0.45:
            track["stage"] = 8
        return None

    def done():
        return time.time() - track["t0"] > 25.0 or track["stage"] == 8

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            omni_start_fn=start_fn, omni_stop_fn=stop_fn,
        ),
    )
    assert track["stage"] == 8, track
    assert track["stale_cmds"] == 0 and track["stale_modes"] == 0
    assert not track["timer_during_omni"], "Omni 活跃期间不得抢答计时"
    assert track["timer_at"] >= track["error_emit_at"], track
    assert "实时问答失败" in track["omni_status_after_error"]
    assert ui.page == "recipe" and not ui.omni_state
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook_step == "炒匀"
    assert not ui.cook.done
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], spoken
    ev = _events(tmp_path)
    names = [e["event"] for e in ev]
    for need in ("omni_start", "omni_ready", "omni_text", "omni_error"):
        assert need in names, names
    assert not any(e["event"] == "voice_mode_switch" for e in ev)
    cmds = [e["text"] for e in ev if e["event"] == "voice_cook_cmd"]
    assert cmds == [nxt["text"]], f"旧语音必须被丢弃，掉线后只认新「下一步」：{cmds}"
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events


def test_d6_patrol_is_only_output_and_voice_return_resumes_cooking_step(
        tmp_path, acoustic):
    to_patrol = acoustic.roundtrip("开始巡检", tag="d6_patrol")
    rogue = acoustic.roundtrip("下一步", tag="d6_rogue")
    to_recipe = acoustic.roundtrip("菜谱模式", tag="d6_recipe")
    nxt = acoustic.roundtrip("下一步", tag="d6_next")
    assert classify_mode_command(to_patrol["text"]) == "patrol", to_patrol
    assert classify_mode_command(to_recipe["text"]) == "recipe", to_recipe
    assert "下一步" in rogue["text"] and "下一步" in nxt["text"]

    dish = dict(DISH_TIMER_A)
    dish["timers"] = [{"at": 1, "sec": 3, "say": "该翻面了"}]
    ui, touch = _make_ui()
    _recipe_ready(ui, [dish])
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    track = {"stage": 0, "t0": time.time(), "step_at": 0.0,
             "page_at_timer": ""}

    def has_event(name, **match):
        return any(e["event"] == name and all(
            e.get(k) == v for k, v in match.items()) for e in _events(tmp_path))

    def live():
        st = track["stage"]
        if st == 0 and ui.cook is not None and ui.cook.idx == 1:
            track["step_at"] = time.time()
            q.put(to_patrol["text"])
            track["stage"] = 1
        elif (st == 1 and ui.page == "patrol"
              and has_event("voice_mode_switch", target="patrol")):
            track["step_at"] = time.time()
            track["stage"] = 2
        elif st == 2 and time.time() - track["step_at"] >= 0.15:
            q.put(rogue["text"])
            track["stage"] = 3
        elif (st == 3 and has_event("voice_heard", text=rogue["text"])
              and time.time() - track["step_at"] >= 0.45):
            ev = _events(tmp_path)
            track["rogue_cmds"] = sum(
                1 for e in ev if e["event"] == "voice_cook_cmd")
            track["rogue_step_ok"] = (ui.cook is not None
                                      and ui.cook.idx == 1
                                      and ui.cook_step == "下锅")
            track["stage"] = 4
        elif st == 4 and any("计时到了" in s for s in spoken):
            track["page_at_timer"] = ui.page
            track["timer_seen_at"] = time.time()
            track["step_at"] = time.time()
            track["stage"] = 5
        elif st == 5 and time.time() - track["step_at"] >= 0.35:
            q.put(to_recipe["text"])
            track["stage"] = 6
        elif (st == 6 and ui.page == "recipe"
              and any("继续做计时回锅肉" in s for s in spoken)):
            track["notice_after_return"] = ui.notice
            track["canvas_after_return"] = _canvas_text(ui)
            track["spoken_after_return"] = list(spoken)
            track["step_at"] = time.time()
            track["stage"] = 7
        elif st == 7 and time.time() - track["step_at"] >= 0.4:
            q.put(nxt["text"])
            track["next_sent_at"] = time.time()
            track["stage"] = 8
        elif st == 8 and ui.cook is not None and ui.cook.idx == 2:
            track["step_at"] = time.time()
            track["stage"] = 9
        elif st == 9 and time.time() - track["step_at"] >= 0.45:
            track["stage"] = 10
        return None

    def done():
        return time.time() - track["t0"] > 25.0 or track["stage"] == 10

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert track["stage"] == 10, track
    assert track["page_at_timer"] == "patrol"
    assert track["rogue_cmds"] == 0, "巡检页 only-output：非模式口令不得执行/记 cook cmd"
    assert track["rogue_step_ok"], "巡检页听到下一步也不能推进做菜步骤"
    assert "已回到烹饪模式" in track["notice_after_return"]
    assert "继续第1步" in track["notice_after_return"]
    assert "已回到烹饪模式" in track["canvas_after_return"]
    assert "继续第1步" in track["canvas_after_return"]
    assert "放食材到镜头下" not in track["canvas_after_return"]
    ret = "".join(track["spoken_after_return"])
    assert "继续做计时回锅肉" in ret and "第1步：下锅" in ret, ret
    assert ui.page == "recipe"
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook_step == "炒匀"
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "该翻面了" in timer_msgs[0], spoken
    ev = _events(tmp_path)
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert [(m["target"], m["changed"]) for m in modes] == [
        ("patrol", True), ("recipe", True)], modes
    assert any(e["event"] == "voice_heard" and e.get("text") == rogue["text"]
               and e.get("source") == "ambient" for e in ev), ev
    cmds = [e["text"] for e in ev if e["event"] == "voice_cook_cmd"]
    assert cmds == [nxt["text"]], cmds
    timer_events = [e for e in ev if e["event"] == "cook_timer"]
    assert len(timer_events) == 1 and timer_events[0]["fired"] == [1], timer_events
    audit_path = tmp_path / "audit.jsonl"
    assert audit_mod.verify_audit_chain(audit_path)["ok"]
    rows = audit_mod.read_audit(audit_path)
    assert any(r["kind"] == "cook" and r["action"] == "step"
               and r["meta"].get("text") == nxt["text"] for r in rows), rows
