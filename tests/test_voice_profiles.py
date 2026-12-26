"""按模式分音色（巡检男声 / 烹饪女声）的配置、路由与缓存测试。"""
from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import board, board_ui, settings, voice_profiles  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


def _wav(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 56)
    return str(path)


def test_all_envs_configure_male_patrol_and_female_recipe_profiles():
    for profile in ("dev", "qa", "prod"):
        patrol = settings.get("voice.profiles.patrol.instruction", profile_name=profile)
        recipe = settings.get("voice.profiles.recipe.instruction", profile_name=profile)
        assert patrol and "男声" in patrol
        assert recipe and "女声" in recipe
        assert settings.get("voice.profiles.patrol.gender", profile_name=profile) == "male"
        assert settings.get("voice.profiles.recipe.gender", profile_name=profile) == "female"
    # qa/prod 巡检音色用固定参考音频锁定说话人，避免 Voice Design 在短告警上漂成极低沉男声
    for profile in ("qa", "prod"):
        ref = settings.get("voice.profiles.patrol.reference_audio", profile_name=profile)
        assert ref and ref.endswith("assets/voice_refs/patrol_male_steady_16k.wav"), profile


def test_voice_profile_env_override_and_prefixing(monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "dev")
    monkeypatch.setenv("KITCHEN_VOICE_RECIPE_INSTRUCTION", "(自定义测试女声)")
    prof = voice_profiles.voice_profile("recipe")
    assert prof.instruction == "(自定义测试女声)"
    assert voice_profiles.apply_voice_instruction("你好", "recipe") == "(自定义测试女声) 你好"
    # 已显式带括号音色描述的文本不重复叠加
    assert voice_profiles.apply_voice_instruction("(童声) 你好", "recipe") == "(童声) 你好"
    # 页面归一：home/away/audit 全是巡检男声，recipe/菜谱全是烹饪女声
    assert voice_profiles.normalize_voice_mode("away") == "patrol"
    assert voice_profiles.normalize_voice_mode("audit") == "patrol"
    assert voice_profiles.normalize_voice_mode("recipe") == "recipe"
    assert voice_profiles.normalize_voice_mode("菜谱") == "recipe"


def test_voice_sink_uses_mode_profile_and_isolates_cache(tmp_path):
    made: list[str] = []
    played: list[str] = []

    def synth(text, out):
        made.append(text)
        return _wav(Path(out))

    sink = board.VoiceSink(
        synth=synth, player=lambda p: (played.append(p), True)[1],
        tmp_dir=str(tmp_path / "tmp"), cache_dir=str(tmp_path / "cache"),
    )
    # 无 mode：旧行为完全不变
    assert sink("旧调用") is True
    assert made == ["旧调用"]

    assert sink("同一句话", mode="patrol") is True
    assert sink("同一句话", mode="recipe") is True
    assert made[1].startswith("(自然清晰的成年男声")
    assert made[2].startswith("(温柔亲切的成年女声")
    assert len(list((tmp_path / "cache").glob("tts_*.wav"))) == 3

    # 同模式再播 = 命中缓存，不再合成；不同模式不会误用男声缓存
    assert sink("同一句话", mode="patrol") is True
    assert len(made) == 3


def test_build_sinks_routes_by_page_and_explicit_mode(tmp_path, monkeypatch):
    calls: list[tuple[str, str]] = []

    class FakeSink:
        accepts_mode = True

        def __call__(self, msg, *, mode=None):
            calls.append((mode, msg))
            return True

    monkeypatch.setattr(board, "make_voice_sink", lambda **kw: FakeSink())

    class UI:
        page = "patrol"

        def alert_sink(self, msg):
            return True

    logs: list[str] = []
    sinks = board_ui.build_sinks(UI(), push=False, log_fn=logs.append)
    callout = sinks["voice_callout"]
    callout("巡检告警")
    UI.page = "recipe"
    callout("菜谱提示")
    callout("巡检后台告警", mode="patrol")  # 显式 mode 固定男声
    assert calls == [
        ("patrol", "巡检告警"),
        ("recipe", "菜谱提示"),
        ("patrol", "巡检后台告警"),
    ]
    assert any("<voice_profile> patrol" in line for line in logs)
    assert any("<voice_profile> recipe" in line for line in logs)


class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h

    def draw_rect(self, *a, **k):
        pass

    def draw_string(self, *a, **k):
        pass

    def draw_image(self, *a, **k):
        pass


class _ImageMod:
    Color = _Color
    Image = _Canvas

    @staticmethod
    def load_font(*a, **k):
        return None

    @staticmethod
    def set_default_font(*a, **k):
        return None

    @staticmethod
    def load(path):
        return object()


class _Disp:
    def width(self):
        return 640

    def height(self):
        return 480

    def show(self, c):
        pass


class _Touch:
    def read(self):
        return (0, 0, False)


def _make_ui(tmp_path):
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
    ui.ui_log = str(tmp_path / "ui_events.jsonl")
    return ui


def test_run_ui_loop_switch_speaks_with_target_mode(tmp_path):
    ui = _make_ui(tmp_path)
    calls: list[tuple[str, str]] = []

    def sink(msg, *, mode=None):
        calls.append((mode, msg))
        return True

    sink.accepts_mode = True  # type: ignore[attr-defined]

    q = queue.Queue()
    q.put("今晚吃什么")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": sink, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    deadline = time.time() + 1.5
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    assert calls and calls[-1][0] == "recipe"
    assert "烹饪模式" in calls[-1][1]


def test_pin_voice_mode_pins_patrol_even_on_recipe_page():
    got = []

    def sink(msg, *, mode=None):
        got.append((mode, msg))
        return True

    sink.accepts_mode = True  # type: ignore[attr-defined]
    pinned = board_ui._pin_voice_mode(sink, "patrol")
    pinned("明火离人")
    assert got == [("patrol", "明火离人")]

    # 旧测试桩（单参）原样返回，不允许 TypeError
    plain = lambda m: got.append(("plain", m))  # noqa: E731
    assert board_ui._pin_voice_mode(plain, "patrol") is plain

def test_voice_sink_passes_reference_audio_for_qa(tmp_path, monkeypatch):
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    seen: list[tuple[str, str]] = []

    def synth(text, out, *, reference_audio=None):
        seen.append((text, str(reference_audio or "")))
        return _wav(Path(out))

    sink = board.VoiceSink(
        synth=synth, player=lambda p: True,
        tmp_dir=str(tmp_path / "tmp"), cache_dir=str(tmp_path / "cache"),
    )
    assert sink("巡检提醒：药品瓶。", mode="patrol") is True
    # 有参考音频锁音色时不能再叠括号 Voice Design 前缀（MAP 实测会变气声/耳语）
    assert seen and seen[0][0] == "巡检提醒：药品瓶。"
    assert seen[0][1].endswith("assets/voice_refs/patrol_male_steady_16k.wav")
    assert Path(seen[0][1]).is_file()
