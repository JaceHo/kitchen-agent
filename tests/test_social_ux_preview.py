"""首帧预览前置 + 语音模式切换社交化反馈回归测试（2026-12-21）。

真机实测痛点：
1. 先 ASR warmup(~15s) 再开相机 + warmup 1.8s → 首帧要等 ~18s；
2. 说「今晚吃什么」切到烹饪页但 TTS 失败/静默，只听到蜂鸣、没有自然播报和
   屏上反馈 → 现在改为「已进入烹饪模式 + 常规用法」口语播报 + 高对比提示条。
"""
import queue
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from kitchen import board, board_ui  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402


class _Color:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class _Canvas:
    def __init__(self, w, h, bg=None):
        self.w, self.h = w, h
        self.texts = []
        self.rects = []
        self.images = []

    def draw_rect(self, x, y, w, h, color, thickness=-1):
        if x == 0 and y == 0 and w == self.w and h == self.h:
            self.texts.clear()
            self.rects.clear()
            self.images.clear()
        self.rects.append((x, y, w, h, color))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, x, y, img):
        self.images.append((x, y, img))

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
        return object() if Path(path).exists() else None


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
        return self.events.pop(0) if self.events else (0, 0, False)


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


def test_wait_first_preview_sets_frame_before_asr(tmp_path):
    import board_run as br

    class Cam:
        def __init__(self):
            self.calls = 0

        def latest(self):
            self.calls += 1
            return "/tmp/live_a.jpg" if self.calls >= 2 else None

    ui = _make_ui(tmp_path)
    cam = Cam()
    assert br._wait_first_preview(ui, cam, timeout=0.5, poll=0.001) is True
    assert ui.live_frame == "/tmp/live_a.jpg"
    assert cam.calls >= 2


def test_mode_switch_tonight_eat_speaks_usage_and_shows_notice(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "patrol"
    spoken = []
    q = queue.Queue()
    q.put("今晚吃什么")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.page == "recipe"
    assert ui.pool.all_names() == [] and ui.cook is None
    # 口语确认 + 常规用法，不再是「好的，进入烹饪模式」一句话或静默
    joined = "".join(spoken)
    assert "已进入烹饪模式" in joined
    assert "食材" in joined and ("确认" in joined or "镜头" in joined)
    assert any("今天想吃什么" in s for s in spoken)
    assert "今晚吃什么" not in joined, "旧口语别名只作输入兼容，不应再被当作对外技能名播报"
    # 屏上高对比提示条：和语音同步，不靠用户猜是否切页
    rendered = "".join(t[2] for t in ui._disp.last.texts)
    assert "已切到烹饪模式" in rendered
    assert ui.notice and "烹饪模式" in ui.notice


def test_mode_switch_back_to_patrol_speaks_natural_confirmation(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    spoken = []
    q = queue.Queue()
    q.put("回到巡检")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.page == "patrol"
    assert any("巡检模式" in s and "灶台" in s for s in spoken), spoken
    assert "巡检模式" in ui.notice


def test_notice_fades_after_seconds(tmp_path):
    ui = _make_ui(tmp_path)
    ui.set_notice("已切到烹饪模式", seconds=0.01)
    assert ui._active_notice() == "已切到烹饪模式"
    time.sleep(0.03)
    assert ui._active_notice() == ""


def test_qa_camera_warmup_and_realtime_default_are_short():
    import yaml
    cfg = yaml.safe_load((ROOT / "env" / "qa.yaml").read_text(encoding="utf-8"))
    assert float(cfg["camera"].get("warmup_sec", 0)) <= 0.8
    assert board.RealtimeCamera().warmup_sec <= 0.8

def _cook_ready_ui(tmp_path):
    ui = _make_ui(tmp_path)
    ui.page = "recipe"
    ui.add_ingredients(["鸡蛋"], "camera")
    ui.set_dishes([{
        "name": "计时回锅肉", "mins": 8, "needs": ["鸡蛋"], "missing": [],
        "steps": ["下锅", "炒匀", "装盘"],
    }], "")
    ui.recipe_confirmed = True
    ui.cook_next()
    assert ui.cook is not None and ui.cook.idx == 1
    return ui


def test_cooking_tonight_eat_answers_progress_not_mode_notice(tmp_path):
    ui = _cook_ready_ui(tmp_path)
    spoken = []
    q = queue.Queue()
    q.put("今晚吃什么？")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.cook is not None and ui.cook.idx == 1
    assert "做到第1步" in ui.recipe_status and "下锅" in ui.recipe_status
    assert ui.notice == "", "做菜中问今晚吃什么不得被模式提示条遮住"
    rendered = "".join(t[2] for t in ui._disp.last.texts)
    assert "烹饪模式" not in rendered
    assert "做到第1步" in rendered


def test_voice_return_to_recipe_while_cooking_says_continue_step(tmp_path):
    ui = _cook_ready_ui(tmp_path)
    ui.page = "patrol"
    spoken = []
    q = queue.Queue()
    q.put("烹饪模式")
    board_ui.run_ui_loop(
        ui, lambda t: "", lambda p: {"normal": True},
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"voice_callout": spoken.append, "log_only": lambda m: None},
        voice_queue=q, need_exit=lambda: q.empty(), live_interval=0,
    )
    assert ui.page == "recipe"
    assert ui.cook is not None and ui.cook.idx == 1
    assert "已回到烹饪模式" in ui.notice and "继续第1步" in ui.notice
    joined = "".join(spoken)
    assert "继续做计时回锅肉" in joined and "第1步：下锅" in joined, spoken
    rendered = "".join(t[2] for t in ui._disp.last.texts)
    assert "继续第1步" in rendered
    assert "放食材到镜头下" not in rendered
