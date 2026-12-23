#!/usr/bin/env python3
"""dev 硬件声学回环 · 六角度刁钻回归（Mac mini 扬声器 + UGREEN USB 麦克风 + SenseVoice）。

和 `test_ui_voice_omni_angles.py`（全 fake）不同，本文件把 **语音输入/播报的物理声学链路**
放进 dev 真机回环：

  用户/助手语音 WAV ──播放──▶ Mac mini 扬声器 ──空气──▶ UGREEN USB 麦克风 ──▶ SenseVoice ASR

- **真实硬件**：macOS `say -v Tingting` 造人声 → `scripts/dev_audio_loop.py` 播放到
  `Mac mini Speakers`，同时从 `UGREEN USB MIC-CM564` 录音 → 真 SenseVoice 转写；
- **其余模型 mimic**：VLM 识别 / 菜谱推荐 LLM / 手机补图 / MiniCPM-o 全部用确定性 mock，
  不烧远端模型；QA/prod 不走本文件；
- **六角度**（刁钻用户使用 case）：
  H1 场景/故事：老人按「随口说」真 USB 麦口述食材 → 食材池 → 确认 → mock 推荐
  H2 厨房时序 + 用户时序：计时到点与用户「下一步」同轮竞争；板子播报期间暂停监听防自听
  H3 用户时序/口误：真实 ASR「先别继续 / 还要多久 / 下一步 / 下一步」不跳步不重复
  H4 系统时序：慢巡检 VLM 占线程时真实口令「菜谱模式」切页 + 危险告警/推送不丢 + 问AI被拦
  H5 用户旅程/多源：相机 mock + 手机补图 mock + 真语音口述去重合并；确认后做菜中闲聊不改池
  H6 系统收尾时序：Mac 扬声器还在真实播报时连点退出，主循环快速返回、丢弃 backlog、恢复监听

前置：dev 模式、`~/code/ai/voice-venv` 与 SenseVoice 模型就绪、上述扬声器/麦克风在线。
缺失时整文件自动 skip（不伪装通过）；关闭用 `KITCHEN_TEST_HARDWARE=0`。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board_ui, local_voice, settings  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from kitchen.voice_flow import classify_mode_command  # noqa: E402

SPEAKER = os.environ.get("KITCHEN_TEST_SPEAKER_DEVICE", "Mac mini Speakers")
MIC = os.environ.get("KITCHEN_TEST_MIC_DEVICE", "UGREEN USB MIC-CM564")
LOCK_PATH = Path("/tmp/kitchen-dev-acoustic-hardware.lock")


# ---------------------------------------------------------------- fake maix
class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts = []

    def draw_rect(self, *a, **k):
        pass

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, *a, **k):
        pass

    def save(self, path):
        Path(path).write_bytes(b"fake")


class _ImageMod:
    Color = _Color
    Image = _Canvas

    @staticmethod
    def load_font(name, path, size=22):
        return None

    @staticmethod
    def set_default_font(name):
        return None

    @staticmethod
    def load(path):
        return None


class _Disp:
    def __init__(self):
        self.last = None

    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        self.last = c


class _Touch:
    def __init__(self):
        self.events = []

    def read(self):
        if self.events:
            return self.events.pop(0)
        return (0, 0, False)


def _make_ui():
    disp, touch = _Disp(), _Touch()

    class Display:
        @staticmethod
        def Display():
            return disp

    class Touchscreen:
        @staticmethod
        def TouchScreen():
            return touch

    ui = board_ui.KitchenUI(_maix=(Display, _ImageMod, Touchscreen, None))
    ui._ensure()
    ui._touch = touch
    return ui, touch


def _press(rect):
    x, y = rect[0] + 2, rect[1] + 2
    return [(x, y, True), (x, y, False)]


def _base_kwargs(tmp_path, **extra):
    kw = dict(
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        targets=[{"id": "stove", "label": "灶台"}],
        sinks={"log_only": lambda m: None},
        live_interval=0.02, live_frame_fn=lambda: None,
    )
    kw.update(extra)
    return kw


def _events(tmp_path):
    p = tmp_path / "ui_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


DISH_A = {"name": "计时菜A", "mins": 5, "needs": ["鸡蛋"], "missing": [],
          "steps": ["下锅", "炒匀", "装盘"],
          "timers": [{"at": 1, "sec": 5, "say": "该翻面了"}]}


def _recipe_ready(ui, dishes=None, ingredients=None):
    ui.page = "recipe"
    ui.pool.clear()
    ui.add_ingredients(list(ingredients or ["鸡蛋"]), "camera")
    ui.set_dishes(list(dishes or [DISH_A]), "")
    ui.recipe_confirmed = True


def _img(path: Path, rgb=(200, 30, 30)) -> str:
    Image.new("RGB", (32, 32), rgb).save(path, format="JPEG")
    return str(path)


# ---------------------------------------------------------------- 声学回环夹具
class AcousticLoop:
    def __init__(self, tmp_path: Path, venv_py: Path, helper: Path):
        self.tmp_path = tmp_path
        self.venv_py = str(venv_py)
        self.helper = str(helper)
        self.utt_dir = tmp_path / "utts"
        self.utt_dir.mkdir(parents=True, exist_ok=True)

    def utterance(self, text: str) -> Path:
        """用 macOS 中文语音合成造一段真实人声 WAV（48k）。"""
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        wav = self.utt_dir / f"say_{key}.wav"
        if wav.exists():
            return wav
        aiff = self.utt_dir / f"say_{key}.aiff"
        p1 = subprocess.run(["say", "-v", "Tingting", "-o", str(aiff), text],
                            capture_output=True, text=True, timeout=20)
        assert p1.returncode == 0, f"say 生成失败：{p1.stderr[:200]}"
        p2 = subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@48000",
                             str(aiff), str(wav)],
                            capture_output=True, text=True, timeout=20)
        assert p2.returncode == 0 and wav.exists(), f"afconvert 失败：{p2.stderr[:200]}"
        return wav

    def play(self, wav: Path, timeout: float = 20.0) -> None:
        p = subprocess.run(
            [self.venv_py, self.helper, "play", "--wav", str(wav),
             "--out-device", SPEAKER],
            capture_output=True, text=True, timeout=timeout)
        assert p.returncode == 0, f"扬声器播放失败：{p.stderr[:300]}"

    def roundtrip(self, text: str, tag: str, *, tail: float = 1.2) -> dict:
        """说一句话：Mac 扬声器播 → USB 麦录音 → 真 SenseVoice 转写。"""
        utt = self.utterance(text)
        out = self.tmp_path / f"rec_{tag}.wav"
        p = subprocess.run(
            [self.venv_py, self.helper, "roundtrip", "--wav", str(utt),
             "--out", str(out), "--out-device", SPEAKER, "--in-device", MIC,
             "--lead", "0.18", "--tail", str(tail)],
            capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, f"声学回环录音失败：{p.stderr[:300]}"
        meta = json.loads(p.stdout.strip().splitlines()[-1])
        assert meta["out_device"] == SPEAKER, meta
        assert meta["in_device"] == MIC, meta
        assert meta["peak"] >= 0.01 and meta["kept_sec"] >= 0.3, (
            f"扬声器/麦克风几乎没收到声音（静音或路由错）：{meta}")
        recognized = local_voice.asr_transcribe_wav(out)
        return {"text": recognized, "wav": str(out), "meta": meta}


def _list_devices(venv_py: Path, helper: Path) -> dict:
    p = subprocess.run([str(venv_py), str(helper), "devices"],
                       capture_output=True, text=True, timeout=20)
    if p.returncode != 0:
        pytest.skip(f"声学回环设备枚举失败：{p.stderr[:200]}")
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        pytest.skip(f"声学回环设备枚举非 JSON：{p.stdout[:160]}")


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
    # 多会话并发跑测试时串行占用真实扬声器/麦克风，避免互相串音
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
        # 让 ASR worker 预热（真实录音/转写走 SenseVoiceSmall ONNX）
        local_voice._get_worker("asr", cfg).start(timeout=60.0)
        yield AcousticLoop(tmp_path, cfg.python, helper)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            lock_fd.close()


# ══════════════════════════════════════════════════════════════════════
# H1 · 场景/故事：随口说走真 USB 麦克风 → 食材池 → 确认 → mock 推荐
# ══════════════════════════════════════════════════════════════════════
def test_h1_real_usb_mic_manual_voice_adds_pool_then_mock_recommend(tmp_path, acoustic):
    ui, touch = _make_ui()
    ui.page = "recipe"
    spoken = []
    rec_calls = []

    voice = local_voice.LocalVoiceInput(seconds=4.0, preload=True)
    assert voice.ready, f"SenseVoice 未就绪：{voice.error}"
    wav = acoustic.utterance("还有西红柿、鸡蛋")
    play_errors = []

    def listen_fn(on_tick=None):
        """按「随口说」时真正开始录 USB 麦，同时由 Mac 扬声器把用户的话播出来。"""
        def _speak_user():
            time.sleep(0.45)  # 等 LocalVoiceInput 进入录音窗口
            try:
                acoustic.play(wav)
            except Exception as e:  # noqa: BLE001
                play_errors.append(f"{type(e).__name__}: {e}")
        th = threading.Thread(target=_speak_user, name="test-user-speaker", daemon=True)
        th.start()
        try:
            return voice.listen(on_tick=on_tick)
        finally:
            th.join(timeout=8.0)

    def recommend(names):
        rec_calls.append(list(names))
        return {"dishes": [{"name": "西红柿炒鸡蛋", "mins": 5,
                            "needs": ["西红柿", "鸡蛋"], "missing": [],
                            "steps": ["打蛋", "炒西红柿", "合炒装盘"]}],
                "message": ""}

    track = {"stage": 0, "t0": time.time()}
    touch.events = _press(ui.button_rects()["recipe_voice_btn"])

    def live():
        if (track["stage"] == 0 and ui.pool_confirm
                and not ui.recipe_confirmed and "西红柿" in ui.pool.all_names()):
            touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
            track["stage"] = 1
        return None

    def done():
        return (track["stage"] == 1 and ui.recipe_confirmed
                and bool(rec_calls)) or time.time() - track["t0"] > 15.0

    try:
        board_ui.run_ui_loop(
            ui, lambda t: "", lambda p: {"normal": True},
            need_exit=done,
            **_base_kwargs(
                tmp_path, live_frame_fn=live,
                sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
                recommend_fn=recommend, listen_fn=listen_fn,
            ),
        )
    finally:
        voice.close()

    assert not play_errors, play_errors
    assert rec_calls == [["西红柿", "鸡蛋"]], rec_calls
    assert ui.recipe_confirmed and ui.dishes and ui.dishes[0]["name"] == "西红柿炒鸡蛋"
    assert ui.pool.sources_of("西红柿") == ["voice"]
    assert ui.pool.sources_of("鸡蛋") == ["voice"]
    # 真正由 USB 麦 + SenseVoice 识别出来的那句话必须进事件；不是测试注入的固定文本
    added = [e for e in _events(tmp_path) if e["event"] == "voice_added"]
    assert added, _events(tmp_path)
    assert added[-1]["source"] == "voice"
    assert "西红柿" in added[-1]["text"] and "鸡蛋" in added[-1]["text"], added[-1]
    assert set(added[-1]["ingredients"]) == {"西红柿", "鸡蛋"}
    assert any(e["event"] == "voice_input" and e["source"] == "recipe_voice_btn"
               for e in _events(tmp_path))


# ══════════════════════════════════════════════════════════════════════
# H2 · 厨房时序 + 用户×系统时序：计时到点与真语音「下一步」同轮竞争
# ══════════════════════════════════════════════════════════════════════
def test_h2_real_voice_next_step_races_cook_timer_and_guards_self_echo(tmp_path, acoustic):
    heard = acoustic.roundtrip("下一步", tag="next_step")
    raw = heard["text"]
    assert "下一步" in raw, f"SenseVoice 没听出「下一步」：{raw!r}"

    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    trace: list = []
    track = {"due_sent": False, "t0": time.time()}

    def callout(msg):
        trace.append(("speak", msg))
        spoken.append(msg)

    def watch_pause():
        trace.append("pause")

    def watch_resume():
        trace.append("resume")

    def live():
        if (not track["due_sent"] and ui.cook is not None
                and ui.cook_step):
            # 模拟真实墙钟：5s 计时已经过点；同一轮用户按真 ASR 结果说「下一步」
            ui.cook._t0 = time.time() - 10.0
            q.put(raw)
            track["due_sent"] = True
        return None

    def done():
        return (time.time() - track["t0"] > 7.0 or
                (track["due_sent"] and ui.cook is not None
                 and ui.cook.idx >= 2
                 and any("计时到了" in s for s in spoken)
                 and any("第2步" in s for s in spoken)
                 and q.empty()
                 and trace and trace[-1] == "resume"))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            watch_pause_fn=watch_pause, watch_resume_fn=watch_resume,
        ),
    )
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook_step == "炒匀"
    assert not ui.cook.done
    timer_msgs = [s for s in spoken if "计时到了" in s]
    assert len(timer_msgs) == 1 and "计时菜A" in timer_msgs[0] and "该翻面了" in timer_msgs[0], spoken
    assert sum(1 for s in spoken if "第2步" in s) == 1, spoken
    assert not any("第3步" in s for s in spoken), spoken
    ev = _events(tmp_path)
    assert [e["fired"] for e in ev if e["event"] == "cook_timer"] == [[1]]
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [c["text"] for c in cmds] == [raw]
    assert cmds[0]["deduped"] is False
    # 板子每次开口（包括计时提醒/第2步）之前必须暂停常驻监听，播完(尾音后)再恢复：
    # 真实 Mac 扬声器 → USB 麦回环时，自己的 TTS 绝不能被当成新的用户口令。
    assert trace and trace[0] == "pause" and trace[-1] == "resume", trace
    in_speak = False
    speak_count = 0
    for item in trace:
        if item == "pause":
            assert not in_speak, f"pause 嵌套/顺序错：{trace}"
            in_speak = True
        elif item == "resume":
            assert in_speak, f"未 pause 就 resume：{trace}"
            in_speak = False
        else:
            assert item[0] == "speak" and in_speak, f"播报期间监听没暂停：{trace}"
            speak_count += 1
    assert speak_count >= 2 and not in_speak, trace


# ══════════════════════════════════════════════════════════════════════
# H3 · 用户时序/口误：真实 ASR 的否定/追问/重复口令不跳步
# ══════════════════════════════════════════════════════════════════════
def test_h3_real_asr_negation_question_duplicate_do_not_skip_steps(tmp_path, acoustic):
    neg = acoustic.roundtrip("先别继续", tag="neg")
    ask = acoustic.roundtrip("还要多久", tag="ask")
    nxt = acoustic.roundtrip("下一步", tag="next")
    assert ("先别" in neg["text"]) or ("继续" in neg["text"]), neg
    assert "多久" in ask["text"], ask
    assert "下一步" in nxt["text"], nxt

    ui, touch = _make_ui()
    _recipe_ready(ui)
    touch.events = _press(ui.button_rects()["recipe_step"])
    q: queue.Queue = queue.Queue()
    spoken: list[str] = []
    state = {"sent": False, "sent_at": 0.0, "t0": time.time()}
    texts = [neg["text"], ask["text"], nxt["text"], nxt["text"]]

    def live():
        if not state["sent"] and ui.cook is not None and ui.cook_step:
            for text in texts:
                q.put(text)
            state["sent"] = True
            state["sent_at"] = time.time()
        return None

    def done():
        if not state["sent"]:
            return time.time() - state["t0"] > 5.0
        return (time.time() - state["sent_at"] > 4.0 or
                (q.empty() and any("第2步" in s for s in spoken)
                 and any("先不往下走" in s for s in spoken)
                 and time.time() - state["sent_at"] > 1.5))

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        ),
    )
    assert ui.cook is not None and ui.cook.idx == 2 and ui.cook_step == "炒匀"
    assert not ui.cook.done
    assert sum(1 for s in spoken if "第2步" in s) == 1, spoken
    assert not any("第3步" in s for s in spoken), spoken
    assert any("先不往下走" in s for s in spoken), spoken
    ev = _events(tmp_path)
    cmds = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert [c["text"] for c in cmds] == texts, cmds
    dups = [c for c in cmds if "下一步" in c["text"]]
    assert len(dups) == 2 and dups[0]["deduped"] is False and dups[1]["deduped"] is True
    assert cmds[-1]["idx"] == 2 and cmds[-1]["done"] is False


# ══════════════════════════════════════════════════════════════════════
# H4 · 系统时序：慢巡检（mock VLM）期间真语音切页 + 危险告警不丢
# ══════════════════════════════════════════════════════════════════════
def test_h4_real_voice_mode_switch_during_slow_patrol_keeps_alert(tmp_path, acoustic):
    heard = acoustic.roundtrip("菜谱模式", tag="mode_recipe")
    raw = heard["text"]
    assert classify_mode_command(raw) == "recipe", f"SenseVoice 结果不是切菜谱：{raw!r}"

    ui, touch = _make_ui()
    ui.page = "patrol"
    ui.omni_available = True
    started, release = threading.Event(), threading.Event()
    omni_calls, voice_calls, push_calls = [], [], []
    frame = tmp_path / "cap.jpg"
    frame.write_bytes(b"j")
    now = time.time()
    state0 = KitchenState(mode="away", stove_hot=0.9, person_present=False,
                          away_since=now - 120, updated_ts=now, last_risk="safe")
    q: queue.Queue = queue.Queue()
    track = {"stage": 0, "t0": time.time(), "blocked_seen": False}

    def analyze(path):
        started.set()
        release.wait(2.0)
        return {"scene": "灶台", "normal": True, "hazards": [],
                "summary": "画面正常", "confidence": "高", "person_present": False}

    def listen_fn(on_tick=None):
        return raw          # 真 USB 麦 + SenseVoice 识别出的「菜谱模式。」

    def live():
        if track["stage"] == 0 and started.is_set():
            q.put("问AI")
            track["stage"] = 1
        elif (track["stage"] == 1 and not track["blocked_seen"]
              and any(e["event"] == "omni_blocked" for e in _events(tmp_path))):
            track["blocked_seen"] = True
            touch.events.extend(_press(ui.button_rects()["voice_btn"]))
            track["stage"] = 2
        elif track["stage"] == 2 and ui.page == "recipe":
            release.set()
            track["stage"] = 3
        return None

    def done():
        return (time.time() - track["t0"] > 5.0 or
                (track["stage"] == 3 and ui.risk == "danger"
                 and bool(voice_calls) and bool(push_calls)
                 and time.time() - track["t0"] > 0.4))

    def omni_start(ctx):
        omni_calls.append(dict(ctx))
        return {"ok": False, "error": "巡检中不应被调用"}

    board_ui.run_ui_loop(
        ui, lambda t: str(frame), analyze,
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q, state=state0, mode="away",
            targets=[{"id": "stove", "label": "灶台"},
                     {"id": "person", "label": "人在场"}],
            sinks={"screen_alert": ui.alert_sink,
                   "voice_callout": voice_calls.append,
                   "push": push_calls.append,
                   "manual_confirm": ui.alert_sink,
                   "log_only": lambda m: None},
            omni_start_fn=omni_start, listen_fn=listen_fn,
        ),
    )
    assert omni_calls == [], "巡检进行中不能启动实时问答"
    assert ui.page == "recipe", "后台巡检收尾不能把用户页面抢回巡检"
    assert ui.risk == "danger" and ui.alert, (ui.risk, ui.alert)
    assert voice_calls and push_calls, "危险告警的语音/推送不能因并发操作丢失"
    ev = _events(tmp_path)
    blocked = [e for e in ev if e["event"] == "omni_blocked"]
    assert blocked and blocked[0]["reason"] == "patrol_running"
    modes = [e for e in ev if e["event"] == "voice_mode_switch"]
    assert modes and modes[-1]["target"] == "recipe" and modes[-1]["source"] == "voice_btn"
    assert modes[-1]["text"] == raw
    assert any(e["event"] == "page_view" and e["page"] == "recipe"
               and e.get("source") == "voice" for e in ev)
    assert any(e["event"] == "voice_input" and e["source"] == "voice_btn" for e in ev)


# ══════════════════════════════════════════════════════════════════════
# H5 · 用户旅程/多源：相机 mock + 手机补图 mock + 真语音去重；确认后闲聊不改池
# ══════════════════════════════════════════════════════════════════════
def test_h5_camera_phone_real_voice_pool_dedupe_and_cook_ambient_guard(tmp_path, acoustic):
    add = acoustic.roundtrip("还有西红柿、土豆", tag="pool_add")
    amb = acoustic.roundtrip("还有牛肉", tag="pool_ambient")
    assert "西红柿" in add["text"] and "土豆" in add["text"], add
    assert "牛肉" in amb["text"], amb

    ui, touch = _make_ui()
    ui.page = "recipe"
    img = _img(tmp_path / "cam.jpg")
    spoken: list[str] = []
    rec_calls: list[list[str]] = []
    cam_calls: list[str] = []
    q: queue.Queue = queue.Queue()
    track = {"stage": 0, "t0": time.time(), "ambient_sent": False}

    def recognize(path):
        cam_calls.append(path)
        return {"ingredients": ["西红柿"], "notes": ""}

    def collect(base):
        assert rec_calls == [], "确认前不能推荐"
        return {"recognized": ["西红柿", "鸡蛋"], "sources": 2, "failed": 0}

    def recommend(names):
        rec_calls.append(list(names))
        return {"dishes": [
            {"name": "西红柿鸡蛋配土豆", "mins": 8,
             "needs": ["西红柿", "鸡蛋", "土豆"], "missing": [],
             "steps": ["切西红柿", "打蛋", "下锅合炒"]},
            {"name": "清炒土豆丝", "mins": 5,
             "needs": ["土豆"], "missing": [], "steps": ["切丝", "焯水", "清炒"]},
        ], "message": ""}

    def listen_fn(on_tick=None):
        return add["text"]   # 真 USB 麦 + SenseVoice 识别出的「还有西红柿、土豆。」

    def live():
        st = track["stage"]
        if st == 0:
            track["stage"] = 1
            return img
        if st == 1 and "西红柿" in ui.pool.all_names() and ui.pool_confirm:
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            touch.events.extend(_press(ui.button_rects()["recipe_upload_btn"]))
            track["stage"] = 2
        elif st == 2 and "鸡蛋" in ui.pool.all_names():
            touch.events.extend(_press(ui.button_rects()["recipe_voice_btn"]))
            track["stage"] = 3
        elif st == 3 and "土豆" in ui.pool.all_names() and "voice" in ui.pool.sources_of("土豆"):
            touch.events.extend(_press(ui.button_rects()["recipe_confirm"]))
            track["stage"] = 4
        elif st == 4 and rec_calls and ui.dishes:
            touch.events.extend(_press(ui.button_rects()["recipe_step"]))
            track["stage"] = 5
        elif st == 5 and ui.cook is not None and ui.cook_step and not track["ambient_sent"]:
            q.put(amb["text"])     # 做菜中拿起麦克风说了句无关的「还有牛肉」
            track["ambient_sent"] = True
            track["stage"] = 6
        return None

    def done():
        return (time.time() - track["t0"] > 12.0 or
                (track["ambient_sent"] and ui.cook is not None
                 and any(e["event"] == "voice_cook_cmd" for e in _events(tmp_path))))

    board_ui.run_ui_loop(
        ui, lambda t: img, lambda p: {"normal": True},
        need_exit=done,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
            recognize_fn=recognize, recommend_fn=recommend,
            request_upload_fn=lambda reason, dishes: None,
            collect_upload_fn=collect, listen_fn=listen_fn,
        ),
    )
    assert cam_calls == [img], cam_calls
    assert rec_calls and sorted(rec_calls[0]) == sorted(["西红柿", "鸡蛋", "土豆"]), rec_calls
    assert len(rec_calls[0]) == 3, "跨来源食材必须去重，不能把西红柿算两次"
    assert ui.pool.sources_of("西红柿") == ["camera", "phone", "voice"]
    assert ui.pool.sources_of("鸡蛋") == ["phone"]
    assert ui.pool.sources_of("土豆") == ["voice"]
    assert "牛肉" not in ui.pool.all_names(), "确认后做菜中的闲聊不能悄悄改食材池"
    assert ui.recipe_confirmed and ui.cook is not None and ui.cook.idx == 1
    assert ui.dishes and ui.dishes[0]["name"] == "西红柿鸡蛋配土豆"
    ev = _events(tmp_path)
    assert any(e["event"] == "camera_recognized"
               and set(e["ingredients"]) == {"西红柿"} for e in ev)
    assert any(e["event"] == "upload_merged"
               and set(e["recognized"]) == {"西红柿", "鸡蛋"} for e in ev)
    voice_added = [e for e in ev if e["event"] == "voice_added"]
    assert voice_added and "土豆" in voice_added[-1]["ingredients"]
    cc = [e for e in ev if e["event"] == "voice_cook_cmd"]
    assert cc and cc[-1]["text"] == amb["text"]


# ══════════════════════════════════════════════════════════════════════
# H6 · 系统收尾时序：Mac 扬声器真实播报中退出，快速返回并丢弃 backlog
# ══════════════════════════════════════════════════════════════════════
def test_h6_exit_during_real_speaker_playback_drops_backlog_and_unblocks(tmp_path, acoustic):
    long_msg = "汤已经炖好了，请先关火，然后打开锅盖。"
    long_wav = acoustic.utterance(long_msg)
    ui, touch = _make_ui()
    ui.page = "recipe"
    q: queue.Queue = queue.Queue()
    for text in ("还有西红柿", "还有鸡蛋", "还有土豆"):
        q.put(text)
    spoken: list[str] = []
    started = threading.Event()
    done_playing = threading.Event()
    resumed = threading.Event()
    calls: list[str] = []

    def callout(msg):
        calls.append("speak_start")
        spoken.append(msg)
        started.set()
        # 真实通过 Mac mini 扬声器播长句（阻塞式，模拟在播 TTS；不应阻塞主循环退出）
        ok = local_voice.play_wav_mac(long_wav, timeout=20.0)
        calls.append("speak_end" if ok else "speak_fail")
        done_playing.set()

    def watch_pause():
        calls.append("pause")

    def watch_resume():
        calls.append("resume")
        resumed.set()

    exit_rect = ui.button_rects()["exit"]
    exit_events = _press(exit_rect)
    t0 = time.time()
    scheduled = {"exit": False}

    def live():
        if started.is_set() and not scheduled["exit"] and not touch.events:
            touch.events.extend(exit_events)
            touch.events.extend(exit_events)
            scheduled["exit"] = True
        return None

    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        need_exit=lambda: time.time() - t0 > 4.0,
        **_base_kwargs(
            tmp_path, live_frame_fn=live, voice_queue=q,
            sinks={"voice_callout": callout, "log_only": lambda m: None},
            watch_pause_fn=watch_pause, watch_resume_fn=watch_resume,
        ),
    )
    returned_at = time.time()
    assert returned_at - t0 < 2.2, (
        f"真实长播报期间退出被阻塞：{returned_at - t0:.2f}s")
    assert started.is_set(), "退出前扬声器播报没开始"
    assert not done_playing.is_set(), "退出返回时真实播报已经播完，无法验证在播不阻塞"
    # 等真实播报/监听恢复收尾，避免影响下一个硬件用例；但主循环必须已先返回
    assert done_playing.wait(timeout=12.0), "Mac 扬声器播放超时/失败"
    assert calls[0] == "pause" and "speak_start" in calls and "speak_end" in calls, calls
    assert resumed.wait(timeout=3.0), f"退出后未恢复监听：{calls}"
    assert spoken == [spoken[0]] and len(spoken) == 1, f"退出后仍在播 backlog：{spoken}"
    assert calls[-1] == "resume", calls
    ev = _events(tmp_path)
    dropped = [e for e in ev if e["event"] == "voice_out_dropped"]
    assert dropped and dropped[0]["count"] >= 1, ev
    assert any(e["event"] == "exit" for e in ev)
