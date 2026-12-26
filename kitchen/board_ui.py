#!/usr/bin/env python3
"""灶灵 ZaoLing · 松果CAM 触屏 UI（640×480 横屏，2.4" 屏）—— 按 CRO 审计重构。

三种主模式（顶栏：巡检 / 烹饪 / 语音，另有记录页；退出二次确认防误触）：
- 巡检模式（巡检页）：风险卡 + 实拍预览 + 最新判定 + 立即巡检/切到离开厨房/我在这里；
- 烹饪模式（烹饪页）：统一食材池 + 手机补图/随口说 + 推荐 + 分步教学 + 计时；
- 语音模式（带上下文的 AI 自由问答）：左侧实时台面画面不变，右侧显示提示/识别文本/
  灶灵回答；结合当前页面/菜品/步骤/食材/计时/巡检结果/饮食与对话记忆自由问答，
  问完自动回到进入前的巡检/烹饪模式；首次使用会在屏上介绍三种模式；
- 记录页：复盘回看（见下）。
- 烹饪模式（灶台私厨）｜统一食材池 + 用户确认闭环：
  · 没识别到食材（空状态）时给两个大按钮：「手机补图」+「随口说」（还有西红柿、鸡蛋）；
  · 相机实时台面（run_ui_loop(live_interval>0)）持续抓帧，画面/角度/食材变化时
    自动识别并并入食材池（来源=相机）；手机补图（来源=手机）、随口说（来源=口述）
    也并入同一食材池，按标准名去重、保留来源；
  · 食材池确认页点食材可点掉/恢复，主按钮「确认看推荐」——用户确认前不出推荐；
  · 推荐后主按钮「开始教学」，辅以「换一道」「改食材」；
  · 做菜模式放大步骤字（远距可扫读）+ 进度条，右侧保留「实时台面」小窗边做边看锅，
    主按钮「下一步」，辅以「重做」「换一道」；所有底部热区高度 ≥74px（≥44px 规范）。
- 记录页（复盘回看，绑定 audit.jsonl 后显示）：左侧 368×276 证据照片主图 +
  右侧 4 行带缩略图时间线（巡检/食材池/选菜/做菜，最新在前）+ 底部
  「更早 / 筛选 / 较新」；无照片/链断如实显示，不能伪造证据；
- 按钮按下即时高亮；UI 交互写 data/ui_events.jsonl 供 CRO 漏斗复算；
  审计事件写同目录 audit.jsonl（照片归档到 audit_photos/），可用
  scripts/audit_report.py 生成 Markdown/单文件 HTML 报告。
"""
from __future__ import annotations

import gc
import inspect
import json
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from . import agent_harness
from . import audit_log as audit_mod
from . import board
from . import brand
from . import camera as camera_mod
from . import continuity, context_router, cooking, diet_dialogue, diet_memory, interaction, nutrition, recipe_qa, relation_index, social, voice_attention
from . import experience_memory
from . import log_health
from . import notifier
from . import feedback as feedback_mod
from . import household_presets
from . import hw_key as hw_key_mod
from . import pantry_store
from . import qa_trace
from . import patrol_cadence
from . import state as state_mod
from . import visual_verify as visual_verify_mod
from .cooking import CookSession
from .ingredient_pool import (SOURCE_LABELS, IngredientPool,
                              parse_spoken_ingredients, parse_spoken_removals)
from .patrol import KITCHEN_TARGETS, patrol
from .power import IdlePowerPolicy
from .state import KitchenState, acknowledge
from .user_text import (friendly_live_error, friendly_notice,
                        friendly_omni_status, friendly_patrol_alert,
                        friendly_patrol_detail, friendly_patrol_summary,
                        friendly_recipe_text, friendly_spoken_text,
                        friendly_status, looks_technical)
from .voice_flow import (classify_intent, classify_mode_command,
                         classify_recipe_choice, format_substitute_reply,
                         is_change_dish_command, is_food_tendency,
                         is_similar_dish_command, parse_substitute_request)

# 配色
BG = (13, 18, 29)
CARD = (24, 32, 46)
CARD_LIGHT = (34, 44, 62)
FG = (244, 249, 255)
COOK_DONE_NOTICE = "开饭啦 · 慢慢享用，今天也辛苦啦（说「开饭」记下这顿）"
MUTED = (136, 150, 168)
ACCENT = (41, 174, 152)
BLUE = (110, 180, 255)
WARN = (255, 190, 60)
DANGER = (235, 84, 92)
GREY = (55, 66, 78)
ORANGE = (255, 150, 90)
PURPLE = (186, 145, 255)

AUDIT_FILTERS = ("all", "patrol", "recipe", "diet")
AUDIT_FILTER_LABELS = {"all": "全部", "patrol": "巡检", "recipe": "烹饪", "diet": "饮食"}
POOL_PAGE_SIZE = 8
AUDIT_KIND_LABELS = {"patrol": "巡检", "pool": "食材池", "select": "选菜",
                     "cook": "做菜", "diet": "饮食"}
AUDIT_KIND_COLORS = {"patrol": BLUE, "pool": ACCENT, "select": WARN,
                     "cook": ORANGE, "diet": PURPLE}

RISK_TEXT = {
    "safe": ("安全", ACCENT),
    "warn": ("警告", WARN),
    "danger": ("危险", DANGER),
    "unknown": ("待判定", MUTED),
}
MODE_TEXT = {"home": "在家", "away": "离开厨房"}
LAYOUT_VERSION = "edge-camera-first-v5"
# 常驻 ASR 可能把「语音模式，<问题>」按逗号/停顿拆成两条（先「语音模式。」，
# 1.7–2.5s 后才识别出问题窗口）。裸唤醒后保留这段等待窗，把拆出来的问题作为
# 首问一起送入 Omni，避免只回一句「我在，你说」就把后半句丢掉。
OMNI_WAKE_FOLLOWUP_GRACE_S = 3.2
# 三种主模式（对外统一命名；记录页是复盘辅助页，不算主模式）
MODE_PATROL = "巡检模式"
MODE_COOKING = "烹饪模式"
MODE_VOICE = "语音模式"
MODE_LABELS = {"patrol": MODE_PATROL, "recipe": MODE_COOKING, "audit": "记录", "voice": MODE_VOICE}
_OMNI_Q_PREFIX_RE = re.compile(
    r"^(?:小灵|问\s*ai|教学模式|实时对话|语音模式)[，,。.:：\s]*", re.I)


def clean_voice_question(text: str) -> str:
    """语音模式右栏「你问」：去掉唤醒词/问AI口令前缀，只保留用户问题。"""
    t = friendly_spoken_text(str(text or "")).strip()
    t = _OMNI_Q_PREFIX_RE.sub("", t).strip(" ，,。.!！？?")
    return t[:80]


# 烹饪模式语音「对话接力窗」：一次有效开口/唤醒后 30 秒内，后续开放问题可直接
# 自动升级实时问答，无需再点「问AI」或「语音」；窗口外仍只认窄口令，防环境噪声误触。
COOK_DIALOG_WINDOW_SEC = 30.0


def fit_reading_layout(text, width: float, height: float, *,
                       scales=(0.86, 0.80, 0.74, 0.68),
                       char_px: float = 22.0,
                       line_factor: float = 34.0):
    """选能完整放下 text 的最大字号档：返回 (scale, max_chars, line_h, max_lines)。

    边端 2.4" 屏上菜谱步骤/实时问答不能静默截断；调用方用返回值传给 `_draw_text`。
    库内最长步骤 76 字在 208×182 的窄栏里可落到 0.74 档（12 字/行 × 7 行）。
    """
    text = str(text or "")
    width = max(40.0, float(width))
    height = max(24.0, float(height))
    for scale in scales:
        max_chars = max(4, int(width / (char_px * scale)))
        line_h = max(18, int(line_factor * scale))
        max_lines = max(1, int(height / line_h))
        if len(board._wrap_text(text, max_chars)) <= max_lines:
            return scale, max_chars, line_h, max_lines
    scale = scales[-1]
    max_chars = max(4, int(width / (char_px * scale)))
    line_h = max(18, int(line_factor * scale))
    max_lines = max(1, int(height / line_h))
    return scale, max_chars, line_h, max_lines


def _shade(rgb, factor: float):
    return tuple(max(0, min(255, int(c * factor))) for c in rgb)


class KitchenUI:
    """设备触屏界面（巡检页 + 烹饪页）。"""

    def __init__(self, _maix=None, font: str = board.BOARD_FONT, *,
                 app_need_exit: Callable[[], bool] | None = None,
                 feedback_sound_fn: Callable[[object], None] | None = None,
                 feedback_light_fn: Callable[[object], None] | None = None):
        self._maix = _maix
        self.font = font
        self._need_exit = app_need_exit
        self._disp = None
        self._touch = None
        self._canvas = None
        self.w = 0
        self.h = 0
        # 巡检页状态
        self.page = "patrol"            # patrol | recipe | audit
        self.mode = "home"
        self.risk = "unknown"
        self.summary = "等待第一次巡检…"
        self.detail: list[dict] = []
        self.status = "待机"
        self.alert: str | None = None
        self.acknowledged = False       # 刚点过「我在这里」：本轮异常横幅已确认
        self.frame_path: str | None = None
        self.last_ts = 0.0
        # 烹饪页状态
        self.recipe_frame: str | None = None
        # 实时台面画面（烹饪模式持续抓帧刷新）；None 则退回静态 recipe_frame
        self.live_frame: str | None = None
        self.live_frame_ts: float = 0.0
        self.live_error: str = ""
        self.ingredients: list[str] = []
        self.dishes: list[dict] = []
        self.dish_idx = 0
        self.recipe_message = ""
        self.recipe_busy = False
        self.recipe_status = "把食材放镜头下，会自动识别；也可手机补图或随口说"
        # 统一食材池（相机/手机/口述 + 管理台家里食材本）+ 用户确认门
        self.pool = IngredientPool()
        self._pantry_path: str | None = None   # run_ui_loop 绑定共享 pantry.json 后启用持久化
        self._pantry_last_error: str = ""
        self.pool_confirm = False       # 显示食材池确认页（点食材可去掉/恢复）
        self.pool_page = 0              # 食材池确认页翻页（每页 8 块，CRO v4）
        self.recipe_confirmed = False   # 用户已确认食材池，才允许出推荐/进教学
        # P1 关系索引：相似换菜轮换状态（每次新推荐/普通换菜重置；上限 5 轮）
        self.similar_seen: set[str] = set()
        self.similar_steps = 0
        self.camera_scanning = False    # 后台正在识别一帧台面
        self.camera_message = ""        # 最近一次相机识别结果（空/失败也如实说）
        self.upload_waiting = False     # 已发出手机补图请求，等用户点「收补图」
        self.voice_state = ""           # "" | listening | recognizing
        self.voice_prompt = ""
        self.cook_voice_until = 0.0     # 烹饪对话接力窗截止时间（time.time）
        # MiniCPM-o 实时问答（可选模式；不接管巡检/步骤状态机）
        self.omni_available = False     # 语音模式（实时问答）是否可用
        self.omni_state = ""            # "" | connecting | active
        self.omni_mode = ""             # inline
        self.omni_status = ""
        self.omni_reply = ""
        self.omni_question = ""         # 本次语音模式里本地 ASR 识别到的提问
        self.omni_hints: list[str] = [] # 语音模式右栏提示问题
        self.omni_return_page = "patrol"  # 语音模式结束后自动回到的主模式
        self.omni_auto_return_sec = 0.0
        self.last_main_page = "patrol"  # 最近停留的主模式（巡检/烹饪）
        self.voice_history: list[dict] = []  # 最近几轮语音问答，供上下文记忆
        self.first_use_visible = False  # 首次使用三模式引导卡
        self.voice_mode_button = False  # 顶栏「语音」是否直接进入语音模式（板端生产 True）
        # 烹饪页语音输出通道（run_ui_loop 注入；做菜步骤/回答走这里）
        self.voice_out: Callable[[str], None] | None = None
        self.dialogue_ledger = None
        # SOTA 第五轮：会话级忌口/偏好记忆（烹饪页语音录入，推荐自动应用）
        self.preferences = interaction.PreferenceMemory(
            normalizer=cooking.normalize_ingredient)
        # SOTA 第六轮：重启后待确认的续做提议（不自动开做；必须用户说「继续做」）
        self.resume_offer: dict | None = None
        self.cook: CookSession | None = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
        # 复盘回看（巡检/食材池/选菜/做菜 事件 + 照片证据）
        self.audit_path: str | None = None
        self.audit_entries: list[dict] = []      # 最新在前
        self.audit_chain: dict = {"ok": True, "count": 0, "broken_at": None}
        self._audit_cache_path: str | None = None
        self._audit_offset = 0
        self._audit_size = -1
        self._audit_chain_verified = False
        self._audit_chain_cache: dict | None = None
        self.audit_filter = "all"                # all | patrol | recipe
        self.audit_idx = 0                       # 当前筛选下的下标（0=最新）
        # 交互细节
        self.pressed: str | None = None
        self.exit_confirm = False
        # 轻量交互反馈条（语音切页/模式提示）：同时给听（TTS）与看（高对比条）反馈
        self.notice = ""
        self.notice_until = 0.0
        self.was_pressed = False
        self._fonts_ready = False
        self._colors: dict[tuple[int, int, int], object] = {}
        # 已缩放预览/缩略图缓存（按 路径+mtime+size+尺寸 失效，最多 12 张）：
        # 复盘页每帧会画主图 + 4 张缩略图，旧实现每次按压反馈/翻页都重复解码 5 张 JPEG。
        self._preview_image_cache: dict[tuple, object] = {}
        # 闲时省电：active | dim | sleep（由 run_ui_loop 驱动；这里只管屏幕/背光/灯光）
        self.power_state = "active"
        self.power_sleeping = False
        self.backlight_nominal: float | None = None
        self.backlight_current: float | None = None
        self.backlight_dim_level: float = 25.0
        self._aux_light = None
        self._aux_light_probed = False
        self._aux_light_was_on = False
        # 营养记忆：今日汇总（由 run_ui_loop 注入；None 表示未加载）
        self.diet_summary: dict | None = None
        self.diet_updated_at: float = 0.0
        # 经验记忆（append-only 经验摘要；由 run_ui_loop 注入；None 表示未加载）
        self.experience_summary: dict | None = None
        # 声光电屏统一反馈（cue 规范见 kitchen/feedback.py）：只记录最近事件，
        # 屏幕边框/灯光/提示音为轻量附加层，不改变既有按钮/卡片布局。
        self.feedback_events: list[dict] = []
        self.feedback_active: dict | None = None
        self.feedback_until: float = 0.0
        self._feedback_sound_fn = feedback_sound_fn
        self._feedback_light_fn = feedback_light_fn
        self._feedback_light_gen = 0
        self._feedback_light_lock = threading.Lock()

    # ------------------------------------------------------------ 初始化
    def _modules(self):
        if self._maix is not None:
            return self._maix
        from maix import app, display, image, touchscreen
        return display, image, touchscreen, app

    def _ensure(self):
        if self._disp is not None:
            return
        display, image, touchscreen, app = self._modules()
        if self.font and Path(self.font).exists() and hasattr(image, "load_font"):
            try:
                image.load_font("zh", self.font, size=22)
                image.set_default_font("zh")
                self._fonts_ready = True
            except Exception as e:  # noqa: BLE001
                print(f"[kitchen] UI 字体加载失败：{type(e).__name__}: {e}", file=__import__("sys").stderr)
        self._disp = display.Display()
        self._touch = touchscreen.TouchScreen()
        self.w = int(self._disp.width())
        self.h = int(self._disp.height())
        self._canvas = image.Image(self.w, self.h, bg=self._color(image, BG))
        self._read_backlight()

    def _color(self, image, rgb):
        if self._maix is not None and not hasattr(image, "Color"):
            return rgb
        c = self._colors.get(rgb)
        if c is None:
            c = image.Color.from_rgb(*rgb)
            self._colors[rgb] = c
        return c

    # ------------------------------------------------------------ 闲时省电（屏幕/背光/灯光）
    def _read_backlight(self) -> None:
        """读取当前背光作为唤醒恢复值（真机实测初始值可能是 49.47）。"""
        if self._disp is None:
            return
        fn = getattr(self._disp, "get_backlight", None)
        if not callable(fn):
            return
        try:
            val = float(fn())
        except Exception as e:  # noqa: BLE001 — fake/旧固件无背光接口不阻断 UI
            print(f"[kitchen] 读取背光失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)
            return
        self.backlight_current = val
        if self.backlight_nominal is None:
            # 若上次异常退出把背光留在 0，回退到 100，避免唤醒仍黑屏。
            self.backlight_nominal = val if val > 0.5 else 100.0

    def set_backlight(self, level: float) -> bool:
        """设置屏幕背光 0–100（真实硬件调用；fake/无接口时安全降级）。"""
        if self._disp is None:
            try:
                self._ensure()
            except Exception as e:  # noqa: BLE001
                print(f"[kitchen] 屏幕初始化失败：{type(e).__name__}: {e}",
                      file=__import__("sys").stderr)
                return False
        level = max(0.0, min(100.0, float(level)))
        fn = getattr(self._disp, "set_backlight", None)
        if not callable(fn):
            self.backlight_current = level
            return False
        try:
            fn(level)
            self.backlight_current = level
            return True
        except Exception as e:  # noqa: BLE001 — 背光写失败不崩主循环
            print(f"[kitchen] 设置背光 {level} 失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)
            return False

    def _probe_aux_light(self):
        """补光/指示灯（maix.light.Light，松果CAM 真机实测 pin B25）。"""
        if self._aux_light_probed:
            return self._aux_light
        self._aux_light_probed = True
        if self._maix is not None:
            return None
        try:
            from maix import light as maix_light  # type: ignore
            self._aux_light = maix_light.Light()
        except Exception as e:  # noqa: BLE001 — 无灯光硬件/接口则忽略
            print(f"[kitchen] 辅助灯不可用（忽略）：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)
            self._aux_light = None
        return self._aux_light

    def _aux_light_off(self) -> None:
        lt = self._probe_aux_light()
        if lt is None:
            return
        try:
            if lt.is_on():
                self._aux_light_was_on = True
                lt.off()
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 休眠关灯失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)

    def _aux_light_restore(self) -> None:
        if not self._aux_light_was_on or self._aux_light is None:
            return
        try:
            self._aux_light.on()
            self._aux_light_was_on = False
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 唤醒恢复灯光失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)

    # ------------------------------------------------------------ 声光电屏反馈
    def feedback_meta(self, cue_or_key, *, source: str = "", voice: str = "",
                      extra: dict | None = None) -> dict | None:
        """生成可嵌入 audit_log meta.feedback 的规范快照（未知 cue 返回 None）。"""
        cue = feedback_mod.resolve_cue(cue_or_key)
        if cue is None:
            return None
        return cue.audit_meta(source=source, voice=voice, extra=extra)

    def _pulse_aux_light(self, cue) -> None:
        """补光灯脉冲语言：注入 hook 优先；真机 maix.light 异步闪；测试 fake 安全 no-op。"""
        hook = self._feedback_light_fn
        if callable(hook):
            try:
                hook(cue)
            except Exception as e:  # noqa: BLE001
                print(f"[kitchen] 反馈灯 hook 失败：{type(e).__name__}: {e}",
                      file=__import__("sys").stderr)
            return
        if self._maix is not None:
            return
        import importlib.util
        if importlib.util.find_spec("maix") is None:
            return
        with self._feedback_light_lock:
            self._feedback_light_gen += 1
            gen = self._feedback_light_gen

        def _run() -> None:
            lt = self._probe_aux_light()
            if lt is None:
                return
            try:
                was_on = bool(lt.is_on())
            except Exception:  # noqa: BLE001
                was_on = False
            for i in range(max(0, int(cue.pulse_count))):
                with self._feedback_light_lock:
                    if gen != self._feedback_light_gen:
                        return
                try:
                    lt.on()
                except Exception:  # noqa: BLE001
                    return
                time.sleep(max(0.02, float(cue.pulse_on_s)))
                try:
                    lt.off()
                except Exception:  # noqa: BLE001
                    return
                if i < int(cue.pulse_count) - 1:
                    time.sleep(max(0.02, float(cue.pulse_off_s)))
            try:
                if was_on:
                    lt.on()
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_run, name="kitchen-feedback-light",
                         daemon=True).start()

    def _play_feedback_sound(self, cue) -> None:
        """提示音：注入 hook 优先；真机用短 WAV + aplay；Mac/测试环境无 aplay 时安全 no-op。"""
        hook = self._feedback_sound_fn
        if callable(hook):
            try:
                hook(cue)
            except Exception as e:  # noqa: BLE001
                print(f"[kitchen] 反馈音 hook 失败：{type(e).__name__}: {e}",
                      file=__import__("sys").stderr)
            return
        if self._maix is not None or not shutil.which("aplay"):
            return
        tones = tuple(cue.sound_tones or ())
        if not tones:
            return

        def _run() -> None:
            tmp = None
            try:
                fd, name = tempfile.mkstemp(prefix="kitchen_fb_", suffix=".wav")
                os.close(fd)
                tmp = Path(name)
                feedback_mod.write_tone_wav(tmp, tones)
                board.play_wav(tmp)
            except Exception as e:  # noqa: BLE001 — 提示音失败不阻断主流程
                print(f"[kitchen] 反馈提示音失败：{type(e).__name__}: {e}",
                      file=__import__("sys").stderr)
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass

        threading.Thread(target=_run, name="kitchen-feedback-sound",
                         daemon=True).start()

    def emit_feedback(self, cue_or_key, *, source: str = "", voice: str = "",
                      extra: dict | None = None, play_sound: bool = True,
                      pulse_light: bool = True) -> dict | None:
        """触发一次统一反馈（屏幕边框 + 补光灯脉冲 + 提示音）并记录事件。

        返回事件 dict（含规范 meta 字段）；未知 cue 安全忽略并返回 None。
        不直接写 audit.jsonl —— 调用方把 `feedback_meta()` 嵌入对应审计记录，
        避免为同一次动作生成重复审计条目；事件同时保留在 `feedback_events`。
        """
        cue = feedback_mod.resolve_cue(cue_or_key)
        if cue is None:
            return None
        now = time.time()
        meta = cue.audit_meta(source=source, voice=voice, extra=extra)
        event = dict(meta)
        event["ts"] = now
        event["ts_fmt"] = time.strftime("%H:%M:%S", time.localtime(now))
        self.feedback_events.append(event)
        self.feedback_events = self.feedback_events[-40:]
        if not self.power_sleeping:
            self.feedback_active = event
            self.feedback_until = now + max(0.3, cue.screen_ms / 1000.0)
            if pulse_light:
                self._pulse_aux_light(cue)
            if play_sound:
                self._play_feedback_sound(cue)
        return event

    def feedback_payload(self) -> dict:
        """给管理台/调试用的当前反馈状态快照（只读）。"""
        return {
            "active": self.feedback_active,
            "until": self.feedback_until,
            "events": list(self.feedback_events[-20:]),
            "spec": feedback_mod.spec_rows(),
        }

    def _draw_feedback_border(self, c, image, w: int, h: int) -> None:
        ev = self.feedback_active
        if not ev:
            return
        if time.time() > self.feedback_until:
            self.feedback_active = None
            return
        cue = feedback_mod.resolve_cue(ev.get("cue"))
        if cue is None:
            return
        col = self._color(image, cue.screen_rgb)
        for x, y, rw, rh in ((0, 0, w, 4), (0, h - 4, w, 4),
                             (0, 0, 4, h), (w - 4, 0, 4, h)):
            c.draw_rect(x, y, rw, rh, col, thickness=-1)

    def dim_screen(self) -> None:
        """一级省电：背光降到 25 左右，画面保持可扫读，触摸即可恢复。"""
        self.power_state = "dim"
        self.power_sleeping = False
        nominal = (self.backlight_nominal
                   if self.backlight_nominal is not None else 100.0)
        level = max(5.0, min(float(nominal), float(self.backlight_dim_level)))
        self.set_backlight(level)

    def enter_sleep_screen(self) -> None:
        """二级省电：停止 UI 重绘 + 背光 0 + 关闭辅助灯。巡检/语音唤醒仍运行。"""
        self.power_state = "sleep"
        self.power_sleeping = True
        with self._feedback_light_lock:
            self._feedback_light_gen += 1    # 取消进行中的反馈闪灯，避免睡着又亮灯
        self.feedback_active = None
        self._aux_light_off()
        self.set_backlight(0.0)

    def wake_screen(self) -> None:
        """恢复主动态：背光恢复进入前的标称值，恢复辅助灯；由调用方触发重绘。"""
        self.power_state = "active"
        self.power_sleeping = False
        self._aux_light_restore()
        nominal = (self.backlight_nominal
                   if self.backlight_nominal is not None else 100.0)
        self.set_backlight(nominal)

    # ------------------------------------------------------------ 数据更新
    def set_report(self, report: dict, *, frame: str | None = None,
                   state: KitchenState | None = None) -> None:
        old_risk = str(getattr(self, "risk", "") or "")
        old_summary = str(getattr(self, "summary", "") or "")
        old_ack = bool(getattr(self, "acknowledged", False))
        self.risk = str(report.get("risk", "unknown") or "unknown")
        if self.risk not in RISK_TEXT:
            self.risk = "unknown"
        self.summary = friendly_patrol_summary(report.get("summary", ""))
        detail_safe = []
        for _d in (report.get("detail") or []):
            if isinstance(_d, dict):
                _dd = dict(_d)
                if "summary" in _dd:
                    _dd["summary"] = friendly_patrol_detail(_dd.get("summary"))
                detail_safe.append(_dd)
            else:
                detail_safe.append(_d)
        self.detail = detail_safe
        self.last_ts = float(report.get("ts") or time.time())
        # 完全相同的持续报告（同一风险、同一摘要）不重置「我在这里」确认；
        # 风险或摘要变化（新巡检结论）仍按旧语义复位，要求用户重新确认。
        same_report = bool(old_risk and self.risk == old_risk
                           and self.summary == old_summary)
        self.acknowledged = old_ack if same_report else False
        if frame:
            self.frame_path = frame
        if state is not None:
            self.mode = state.mode

    def set_status(self, text: str) -> None:
        self.status = friendly_status(text)

    def set_notice(self, text: str, *, seconds: float = 4.0) -> None:
        """短暂高亮提示（和语音播报同步，解决「只有滴一声/页面静默切换」）。"""
        self.notice = friendly_notice(text)
        self.notice_until = (time.time() + max(0.0, float(seconds))
                             if self.notice else 0.0)

    def _active_notice(self) -> str:
        if self.notice and time.time() < self.notice_until:
            return self.notice
        if self.notice:
            self.notice = ""
        return ""

    def _draw_notice(self, c, image, x: int, y: int, w: int, h: int = 34) -> bool:
        txt = friendly_notice(self._active_notice())
        if not txt:
            return False
        c.draw_rect(x, y, w, h, self._color(image, ACCENT), thickness=-1)
        max_chars = max(8, int(w / (21 * 0.66)))
        c.draw_string(x + 8, y + 5, txt[:max_chars],
                      self._color(image, BG), scale=0.66)
        return True

    def alert_sink(self, msg: str) -> bool:
        text = str(msg)
        # UI 永不直接暴露 JSON/解析错误：技术串先脱敏；保留既有「判定失败
        # 转人工」内部状态文案供确认逻辑与回归断言，渲染时再转自然中文。
        low = text.lower()
        explicit_parse_error = any(
            k in low for k in ("json", "解析", "损坏", "格式错误", "traceback",
                               "exception", "runtimeerror", "typeerror",
                               "keyerror", "valueerror", "urlerror", "timeout"))
        if looks_technical(text) and not ("转人工" in text and not explicit_parse_error):
            text = friendly_patrol_alert(text)
        self.alert = text
        self.acknowledged = False
        self.render()
        return True

    # ------------------------------------------------------------ 烹饪页动作
    def set_dishes(self, dishes: list, message: str = "", *,
                   frame: str | None = None) -> None:
        """展示推荐结果（推荐只在用户确认食材池后调用；保留食材池与来源）。"""
        self.ingredients = self.pool.active_names()
        self.dishes = list(dishes or [])
        self.dish_idx = 0
        self.similar_seen.clear()
        self.similar_steps = 0
        self.cook = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
        self.recipe_busy = False
        self.upload_waiting = False
        self.recipe_message = friendly_recipe_text(message)
        if frame:
            self.recipe_frame = frame
        if self.dishes:
            self.pool_confirm = False
            self.recipe_confirmed = True
            self.recipe_status = (f"已确认 {len(self.ingredients)} 样食材 → "
                                  f"推荐 {len(self.dishes)} 道")
        elif self.ingredients:
            self.pool_confirm = True
            self.recipe_confirmed = False
            self.recipe_status = "没找到能做的菜——可点掉不对的食材，或手机补图/随口说"
        else:
            self.pool_confirm = False
            self.recipe_confirmed = False
            self.recipe_status = "还没看到食材——手机补图或随口说"

    def set_recipe(self, ingredients: list, dishes: list, message: str = "",
                   frame: str | None = None) -> None:
        """兼容旧调用：用一组已知食材直接进入结果态（来源记作相机）。"""
        self.pool = IngredientPool()
        if ingredients:
            self.pool.add([str(x) for x in ingredients], "camera")
        self.ingredients = self.pool.active_names()
        self.pool_confirm = False
        self.recipe_confirmed = False
        self.dishes = []
        self.recipe_message = ""
        self.upload_waiting = False
        self.voice_state = ""
        self.set_dishes(dishes, message, frame=frame)
        if not self.dishes and self.ingredients:
            # 旧“没找到能做的菜”展示态：不进入确认页（保留 message 给页面）
            self.pool_confirm = False
            self.recipe_confirmed = True
            self.recipe_status = "没找到能做的菜"

    def set_live_frame(self, path: str | None, *, now: float | None = None,
                       error: str = "") -> None:
        """刷新实时台面画面。抓帧失败时记 error、保留上一帧，不闪黑屏。"""
        import time as _t
        self.live_frame_ts = _t.time() if now is None else float(now)
        if path:
            self.live_frame = str(path)
            self.live_error = ""
        else:
            self.live_error = str(error or "画面暂不可用")

    # ------------------------------------------------------------ 统一食材池
    def bind_pantry(self, path: str | None) -> None:
        """绑定管理台共用的 pantry.json；已有关联的本地食材先并入，避免丢状态。"""
        self._pantry_path = str(path) if path else None
        self._pantry_last_error = ""
        if not self._pantry_path or not self.pool.active_names():
            return
        for name in self.pool.active_names():
            srcs = self.pool.sources_of(name) or ["manual"]
            self._persist_pantry_add([name], "+".join(srcs))

    def sync_from_pantry_items(self, items: list[dict], *, replace: bool = False) -> None:
        """把 pantry.json 条目装进食材池（管理台来源/手机/口述/相机来源保留）。"""
        pool = IngredientPool() if replace else self.pool
        for name, srcs in pantry_store.to_pool_items(items):
            for src in srcs:
                pool.add([name], src)
        if replace:
            self.pool = pool
        self.ingredients = self.pool.active_names()

    def _persist_pantry_add(self, names, source: str) -> dict | None:
        if not self._pantry_path:
            return None
        try:
            res = pantry_store.add_items(self._pantry_path, names,
                                         source=str(source or "manual"))
            if isinstance(res, dict) and not res.get("ok"):
                self._pantry_last_error = str(res.get("error") or "add_failed")[:80]
            else:
                self._pantry_last_error = ""
            return res
        except Exception as e:  # noqa: BLE001 — 共享文件异常不能拖垮板端交互
            self._pantry_last_error = type(e).__name__
            return None

    def _persist_pantry_remove(self, name: str) -> dict | None:
        if not self._pantry_path:
            return None
        try:
            res = pantry_store.remove_item(self._pantry_path, name)
            if isinstance(res, dict) and not res.get("ok"):
                # 不在全局本里属于幂等成功，不记错误；仅记录真实参数错误
                err = str(res.get("error") or "")
                self._pantry_last_error = "" if "没有" in err else err[:80]
            else:
                self._pantry_last_error = ""
            return res
        except Exception as e:  # noqa: BLE001
            self._pantry_last_error = type(e).__name__
            return None

    def add_ingredients(self, names, source: str) -> list[str]:
        """把某来源（camera/phone/voice）的食材并入池并回写共享食材本。"""
        added = self.pool.add(names, source)
        if self._pantry_path:
            # 已在确认页被用户点掉的条目不能被相机/手机/口述静默重新加回全局本
            persist = [nm for nm in pantry_store.split_names(names)
                       if not self.pool.is_excluded(nm)]
            if persist:
                self._persist_pantry_add(persist, source)
        self.ingredients = self.pool.active_names()
        if self.pool.all_names():
            self.pool_confirm = True
        if self.recipe_confirmed or self.cook is not None:
            # 新信息改变食材池 → 之前确认失效，回到确认页重新核对
            self.recipe_confirmed = False
            self.dishes = []
            self.dish_idx = 0
            self.cook = None
            self.cook_step = ""
            self.cook_idx = 0
            self.cook_total = 0
            self.recipe_message = ""
        self.recipe_busy = False
        if added:
            self.pool_page = 0
            label = SOURCE_LABELS.get(source, source)
            self.recipe_status = (f"新增 {len(added)} 样（{label}）"
                                  " · 核对后点「确认看推荐」")
            self.emit_feedback("recognized", source=str(source or ""),
                               voice=f"看到了：{'、'.join(added[:3])}。")
        else:
            self.recipe_status = "食材池已更新 · 核对后点「确认看推荐」"
        return added

    def begin_pool_edit(self) -> None:
        """从推荐/空结果回到食材池确认页（不改池内容）。"""
        if not self.pool.all_names():
            self.recipe_status = "还没有食材——手机补图或随口说"
            return
        self.pool_confirm = True
        self.recipe_confirmed = False
        self.pool_page = 0
        self.ingredients = self.pool.active_names()
        self.dishes = []
        self.dish_idx = 0
        self.cook = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
        self.recipe_message = ""
        self.recipe_status = "核对食材池：点食材可去掉/恢复，确认后推荐"

    def toggle_pool_item(self, name: str) -> bool | None:
        prev_sources = self.pool.sources_of(name)
        res = self.pool.toggle(name)
        if res is None:
            return None
        if self._pantry_path:
            if res is False:
                # 核对页去掉 = 当前家里没有/不用误识别：从全局食材本移除，重启不再带回
                self._persist_pantry_remove(name)
            else:
                self._persist_pantry_add(
                    [name], "+".join(prev_sources) if prev_sources else "manual")
        self.ingredients = self.pool.active_names()
        self.recipe_confirmed = False
        self.dishes = []
        self.cook = None
        self.cook_step = ""
        self.recipe_message = ""
        if res is False:
            self.recipe_status = (f"已去掉「{name}」· 再点可恢复；"
                                  "补完点「确认看推荐」")
        else:
            self.recipe_status = f"已恢复「{name}」· 确认后推荐"
        return res

    def pool_page_count(self) -> int:
        """食材池确认页总页数（每页 8 块，2×4）。"""
        n = len(self.pool.all_names())
        return max(1, (n + POOL_PAGE_SIZE - 1) // POOL_PAGE_SIZE)

    def pool_visible_names(self) -> list[str]:
        """当前页 chip 顺序：保持入池原始顺序，去掉的留在原位显示「已去掉·点恢复」。

        旧实现固定 `[:8]`，第 9 样起只显示一行被 chips 压住的「还有 N 样未显示」，
        无法查看/恢复；v4 改为可翻页（每页 8 块，翻页键 44×44）。
        """
        names = self.pool.all_names()
        pages = max(1, (len(names) + POOL_PAGE_SIZE - 1) // POOL_PAGE_SIZE)
        self.pool_page = max(0, min(int(getattr(self, "pool_page", 0) or 0), pages - 1))
        start = self.pool_page * POOL_PAGE_SIZE
        return names[start:start + POOL_PAGE_SIZE]

    def pool_nav_rects(self) -> dict[str, tuple[int, int, int, int]]:
        """食材池翻页键热区（仅多页时出现；标题行右侧，44×44 ≥44px）。"""
        if (self.page != "recipe" or not self.pool_confirm
                or self.voice_state or self.dishes
                or (self.cook is not None and self.cook_step)
                or self.pool_page_count() <= 1):
            return {}
        w = self.w or 640
        right_x = w - 16 - 228
        right_w = 228
        y = 58 + 4
        next_x = right_x + right_w - 12 - 44
        prev_x = next_x - 48
        return {
            "pool_prev": (prev_x, y, 44, 44),
            "pool_next": (next_x, y, 44, 44),
        }

    def pool_chip_rects(self) -> dict[str, tuple[int, int, int, int]]:
        """食材池确认页的食材 chip 热区（2 列 × 4 行，每块 99×48 ≥44px）。

        布局与烹饪页主从结构一致：左侧 368×276 实时台面主视图，右侧 228px 窄栏。
        """
        if self.page != "recipe" or not self.pool_confirm or self.voice_state:
            return {}
        w = self.w or 640
        right_x = w - 16 - 228          # 396（640 宽）
        right_w = 228
        chip_x0 = right_x + 12
        chip_y0 = 58 + 56               # 标题 + 提示行之后
        gap = 5
        cols = 2
        chip_w = (right_w - 24 - gap * (cols - 1)) // cols
        chip_h = 48                     # 边端湿手热区：≥48px（规范 ≥44px）
        out = {}
        for i, name in enumerate(self.pool_visible_names()):
            r, c = divmod(i, cols)
            out[name] = (chip_x0 + c * (chip_w + gap),
                         chip_y0 + r * (chip_h + gap), chip_w, chip_h)
        return out

    def next_dish(self) -> None:
        if not self.dishes:
            self.recipe_status = "先确认食材，再看推荐"
            return
        self.dish_idx = (self.dish_idx + 1) % len(self.dishes)
        self.similar_seen.clear()
        self.similar_steps = 0
        self.cook = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
        self.recipe_status = (f"已换到 {self.dishes[self.dish_idx].get('name', '')}"
                              f"（{self.dish_idx + 1}/{len(self.dishes)}）")

    def cook_next(self) -> None:
        if not self.dishes:
            self.recipe_status = "先确认食材，再看推荐"
            return
        dish = self.dishes[self.dish_idx]
        if self.cook is None or self.cook.done:
            cook_sinks = {"voice": self.voice_out} if callable(self.voice_out) else {}
            self.cook = CookSession(dish, cook_sinks)
            self.cook.start()
        res = self.cook.next()
        if res.get("done"):
            self.cook_step = f"{dish.get('name', '')} 做好了，趁热吃。"
            self.cook_idx = self.cook_total = len(self.cook.steps)
            self.recipe_status = "完成 · 开饭啦"
            self.set_notice(COOK_DONE_NOTICE, seconds=4.0)
        else:
            self.cook_total = len(self.cook.steps)
            self.cook_idx = self.cook.idx
            self.cook_step = self.cook.steps[self.cook.idx - 1] if self.cook.idx >= 1 else ""
            self.recipe_status = f"{dish.get('name', '')} · 第{self.cook_idx}/{self.cook_total}步"

    def repeat_step(self) -> None:
        if self.cook is None or self.cook.idx < 1:
            return
        self.cook.repeat()
        self.cook_step = self.cook.steps[self.cook.idx - 1] if self.cook.idx >= 1 else self.cook_step

    # ------------------------------------------------------------ 复盘回看数据
    def set_audit_store(self, path: str | Path | None) -> None:
        """绑定审计日志（与 events.jsonl 同目录的 audit.jsonl）并载入现有记录。"""
        self.audit_path = str(path) if path else None
        self.audit_filter = "all"
        self.audit_idx = 0
        self.reload_audit()

    def reload_audit(self) -> None:
        """增量刷新审计条目；若正在看某条旧记录则尽量保持选中，不因新事件跳走。

        板端每 20s 巡检 + 每次事件都会写审计：旧实现每次 `_record_audit` 都
        重读全量 audit.jsonl 并全量 verify 哈希链（几百到几千行反复 JSON 解析），
        1.5h 后既拖 CPU 又造成 Python 内存碎片；这里按字节 offset 只解析新增行，
        哈希链用增量缓存复核（只追加时只校验新尾部），进入「记录」页不再卡 2s。
        """
        if not self.audit_path:
            self.audit_entries = []
            self.audit_chain = {"ok": True, "count": 0, "broken_at": None}
            self._audit_cache_path = None
            self._audit_offset = 0
            self._audit_size = -1
            self._audit_chain_verified = False
            self._audit_chain_cache = None
            self.audit_idx = 0
            return
        cur = self.audit_selected() if self.page == "audit" else None
        cur_hash = cur.get("hash") if isinstance(cur, dict) else None
        try:
            st = Path(self.audit_path).stat()
            size = int(st.st_size)
        except OSError:
            size = 0
        same = (self._audit_cache_path == self.audit_path
                and self._audit_offset <= size and size > 0)
        if same and size == self._audit_size:
            entries_new: list[dict] = []
            self._audit_offset = size
        elif same:
            entries_new, new_off = audit_mod.read_audit_tail(
                self.audit_path, self._audit_offset)
            self._audit_offset = int(new_off)
            self._audit_size = size
        else:
            entries = audit_mod.read_audit(self.audit_path)
            self.audit_entries = entries[::-1]
            self._audit_cache_path = self.audit_path
            self._audit_offset = size
            self._audit_size = size
            self._audit_chain_verified = False
            self._audit_chain_cache = None
            entries_new = []
        if entries_new:
            # audit_entries 最新在前：新行按写盘顺序 prepend 后倒序。
            # 原地 slice 赋值避免每 20s 为 1900+ 条记录复制整个列表。
            self.audit_entries[:0] = entries_new[::-1]
        if self.page == "audit" or not self._audit_chain_verified:
            self.audit_chain, self._audit_chain_cache = (
                audit_mod.verify_audit_chain_cached(
                    self.audit_path, self._audit_chain_cache))
            self._audit_chain_verified = True
        elif isinstance(self.audit_chain, dict) and self.audit_chain.get("ok"):
            self.audit_chain["count"] = len(self.audit_entries)
        if cur_hash:
            # 正在复盘页看某条旧记录：新事件到来时保持选中，不把用户跳走
            items = self.audit_filtered()
            for i, e in enumerate(items):
                if e.get("hash") == cur_hash:
                    self.audit_idx = i
                    break
        else:
            # 平时（巡检/烹饪页）始终让下一次进入记录页落在最新一条
            self.audit_idx = 0
        total = len(self.audit_filtered())
        self.audit_idx = max(0, min(self.audit_idx, max(0, total - 1)))

    def audit_filtered(self) -> list[dict]:
        wanted = audit_mod.FILTER_KINDS.get(self.audit_filter)
        if wanted is None:
            return list(self.audit_entries)
        return [e for e in self.audit_entries if e.get("kind") in wanted]

    def audit_selected(self) -> dict | None:
        items = self.audit_filtered()
        if not items:
            return None
        self.audit_idx = max(0, min(self.audit_idx, len(items) - 1))
        return items[self.audit_idx]

    def audit_step(self, delta: int) -> dict | None:
        """delta=+1 看更早一条，-1 看较新一条；越界钳制不循环。"""
        items = self.audit_filtered()
        if not items:
            return None
        self.audit_idx = max(0, min(self.audit_idx + int(delta), len(items) - 1))
        return items[self.audit_idx]

    def audit_cycle_filter(self) -> str:
        i = AUDIT_FILTERS.index(self.audit_filter) if self.audit_filter in AUDIT_FILTERS else 0
        self.audit_filter = AUDIT_FILTERS[(i + 1) % len(AUDIT_FILTERS)]
        self.audit_idx = 0
        return self.audit_filter

    def audit_select(self, idx: int) -> dict | None:
        items = self.audit_filtered()
        if 0 <= int(idx) < len(items):
            self.audit_idx = int(idx)
            return items[self.audit_idx]
        return None

    def audit_photo_file(self, entry: dict | None = None) -> Path | None:
        entry = entry if entry is not None else self.audit_selected()
        if not entry or not self.audit_path:
            return None
        return audit_mod.entry_photo_path(entry, self.audit_path)

    def audit_row_rects(self) -> dict[str, tuple[int, int, int, int]]:
        """右侧时间线当前可见 4 行的事件热区（每行 52px 高，≥44px）。"""
        if self.page != "audit":
            return {}
        items = self.audit_filtered()
        if not items:
            return {}
        w, h = (self.w or 640), (self.h or 480)
        top = 58
        content_bottom = (h - 98) - 40 - 8
        _, right_x, right_w = self._recipe_columns(w, top, content_bottom)
        rows = 4
        start = (self.audit_idx // rows) * rows
        y0 = top + 34
        out: dict[str, tuple[int, int, int, int]] = {}
        for slot, idx in enumerate(range(start, min(start + rows, len(items)))):
            out[str(idx)] = (right_x + 6, y0 + slot * 56, right_w - 12, 52)
        return out

    # ------------------------------------------------------------ 布局与点击
    def button_rects(self) -> dict[str, tuple[int, int, int, int]]:
        """按钮热区（640×480；顶栏 42px 高，底部热区 74px 高，均 ≥44px）。"""
        w, h = (self.w or 640), (self.h or 480)
        y = h - 98
        # 顶栏原始布局：语音是较轻的次级入口，固定在左侧（title 与巡检/烹饪之间），
        # 不插进主模式 Tab 队列；巡检/烹饪是主模式 Tab，有记录页时三项各 54px。
        rects = {
            "tab_patrol": (w - 336, 4, 84, 44),
            "tab_recipe": (w - 246, 4, 84, 44),
            "voice_btn": (w - 472, 4, 112, 44),
            "exit": (w - 96, 4, 80, 44),
        }
        if self.audit_path:
            # 有审计日志时顶栏三 Tab：巡检 / 烹饪 / 记录（各 54px，≥44px 热区）；
            # 语音按钮仍留在左侧原始次级位置，不占主 Tab 队列。
            rects.update({
                "tab_patrol": (w - 332, 4, 54, 44),
                "tab_recipe": (w - 274, 4, 54, 44),
                "tab_audit": (w - 216, 4, 54, 44),
            })
        if self.omni_state:
            # 语音模式（全屏实时助手）：顶栏保持与主界面一致（巡检/烹饪/[记录]/
            # 退出，语音按钮留在原始次级位置、仅高亮不带角标）；底部大按钮一键
            # 返回进入前的模式，避免误触底层食材池/巡检热区。
            out = {
                "omni_stop": (16, y, w - 32, 74),
                "tab_patrol": rects["tab_patrol"],
                "tab_recipe": rects["tab_recipe"],
                "voice_btn": rects["voice_btn"],
                "exit": rects["exit"],
            }
            if "tab_audit" in rects:
                out["tab_audit"] = rects["tab_audit"]
            return out
        if self.page == "audit":
            # 复盘页只读：无语音入口（避免误触发模式），底部三条翻页/筛选
            rects.pop("voice_btn", None)
            if not self.voice_state:
                bw = (w - 32 - 24) // 3
                rects.update({
                    "audit_prev": (16, y, bw, 74),
                    "audit_filter": (16 + bw + 12, y, bw, 74),
                    "audit_next": (16 + 2 * (bw + 12), y, bw, 74),
                })
            return rects
        if self.voice_state:
            # 语音输入中（主循环同步等待结果）：底部无按钮，只显示提示
            return rects
        if self.page == "patrol":
            bw = (w - 32 - 24) // 3
            rects.update({
                "patrol": (16, y, bw, 74),
                "toggle_mode": (16 + bw + 12, y, bw, 74),
                "ack": (16 + 2 * (bw + 12), y, bw, 74),
            })
        else:
            if self.cook is not None and self.cook_step:
                # 做菜模式：下一步主导（332px），重做 + 换一道辅按钮
                rects.update({
                    "recipe_step": (16, y, 332, 74),
                    "recipe_repeat": (16 + 332 + 12, y, 126, 74),
                    "recipe_next_dish": (16 + 332 + 12 + 126 + 12, y, 126, 74),
                })
            elif self.dishes:
                # 推荐完成：开始教学主导，换一道 + 改食材辅助
                rects.update({
                    "recipe_step": (16, y, 300, 74),
                    "recipe_next_dish": (16 + 300 + 12, y, 148, 74),
                    "recipe_edit_pool": (16 + 300 + 12 + 148 + 12, y, w - 32 - 472, 74),
                })
            elif self.pool_confirm and self.pool.all_names():
                # 食材池确认页：主 CTA「确认看推荐」+「手机补图」+「随口说」
                rects.update({
                    "recipe_confirm": (16, y, 196, 74),
                    "recipe_upload_btn": (16 + 196 + 12, y, 194, 74),
                    "recipe_voice_btn": (16 + 196 + 12 + 194 + 12, y, 194, 74),
                })
            elif self.ingredients:
                # 旧/未知食材展示态：改食材 + 两种补充入口
                rects.update({
                    "recipe_edit_pool": (16, y, 196, 74),
                    "recipe_upload_btn": (16 + 196 + 12, y, 194, 74),
                    "recipe_voice_btn": (16 + 196 + 12 + 194 + 12, y, 194, 74),
                })
            else:
                # 空状态（没识别到食材）：两个大按钮 —— 手机补图 + 随口说
                bw = (w - 32 - 12) // 2
                rects.update({
                    "recipe_upload_btn": (16, y, bw, 74),
                    "recipe_voice_btn": (16 + bw + 12, y, bw, 74),
                })
            if self.pool_confirm and self.pool.all_names():
                rects.update(self.pool_nav_rects())
        return rects

    def hit(self, point: tuple[int, int]) -> str | None:
        x, y = point
        if self.omni_state:
            # 实时问答是全屏模式：只命中「结束实时问答」，不能被底层食材池热区截胡
            for name, (rx, ry, rw, rh) in self.button_rects().items():
                if rx <= x < rx + rw and ry <= y < ry + rh:
                    return name
            return None
        for name, (rx, ry, rw, rh) in self.pool_chip_rects().items():
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return f"pool_chip:{name}"
        for idx_s, (rx, ry, rw, rh) in self.audit_row_rects().items():
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return f"audit_row:{idx_s}"
        for name, (rx, ry, rw, rh) in self.button_rects().items():
            if rx <= x < rx + rw and ry <= y < ry + rh:
                return name
        return None

    def consume_touch(self) -> tuple[int, int] | None:
        """触摸上升沿（按下瞬间）返回坐标，避免一次点击触发多帧。"""
        try:
            x, y, pressed = self._touch.read()
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 触摸读取失败：{type(e).__name__}: {e}", file=__import__("sys").stderr)
            return None
        if pressed and not self.was_pressed:
            self.was_pressed = True
            return (int(x), int(y))
        if not pressed:
            self.was_pressed = False
        return None

    # ------------------------------------------------------------ 渲染工具
    def _draw_text(self, c, image, x, y, text, rgb, *, scale=0.75,
                   max_chars=22, max_lines=3, line_h=None):
        color = self._color(image, rgb)
        lines = board._wrap_text(str(text or ""), max(4, int(max_chars)))[:max_lines]
        lh = line_h or int(28 * max(0.6, scale) + 2)
        for line in lines:
            c.draw_string(x, y, line, color, scale=scale)
            y += lh
        return y

    @staticmethod
    def _text_width(text, scale: float) -> int:
        """估算文本宽度：CJK/全角约 21px×scale，ASCII 约 0.56 倍（用于居中与防溢出）。"""
        units = sum(1.0 if ord(ch) > 127 else 0.56 for ch in str(text or ""))
        return int(units * 21 * scale)

    def _centered_x(self, bx: int, bw: int, label, scale: float,
                    *, min_pad: int = 6) -> int:
        pad = min_pad if bw >= 48 else 4
        return bx + max(pad, (bw - self._text_width(label, scale)) // 2)

    def _draw_button(self, c, image, key, rect, label, bg_rgb, fg_rgb, *, scale=0.85):
        bx, by, bw, bh = rect
        if self.pressed == key:
            bg_rgb = _shade(bg_rgb, 0.7)
        c.draw_rect(bx, by, bw, bh, self._color(image, bg_rgb), thickness=-1)
        tx = self._centered_x(bx, bw, label, scale)
        ty = by + max(6, (bh - int(24 * scale)) // 2)
        c.draw_string(tx, ty, label, self._color(image, fg_rgb), scale=scale)

    def _recipe_columns(self, w: int, top: int, content_bottom: int):
        """烹饪页统一主从布局（SOTA 边缘屏）：4:3 实时台面是主视图（368×276，约 57% 宽），
        文字/食材池只占右侧 228px 窄栏，不再用宽卡片挤占镜头。"""
        gap = 12
        preview_h = max(120, content_bottom - top)
        preview_w = int(preview_h * 4 / 3)
        if 16 + preview_w + gap + 200 > w - 16:
            preview_w = max(120, w - 16 - gap - 200 - 16)
        right_x = 16 + preview_w + gap
        right_w = w - 16 - right_x
        return (16, top, preview_w, preview_h), right_x, right_w

    def _draw_overlay_badge(self, c, image, x: int, y: int, label: str, rgb):
        """画面左上角徽标：文字与圆点指示器共用同一条垂直中线，避免文字偏高。"""
        scale = 0.58
        bw = max(88, len(label) * 16 + 34)
        bx, by, bh = x + 8, y + 8, 28
        c.draw_rect(bx, by, bw, bh, self._color(image, BG), thickness=-1)
        center_y = by + bh // 2
        # 圆点按徽标垂直中线居中（8px 高）；文字按与按钮一致的 24*scale 字高居中。
        c.draw_rect(x + 16, center_y - 4, 8, 8,
                    self._color(image, rgb), thickness=-1)
        text_h = int(round(24 * scale))
        ty = center_y - text_h // 2
        c.draw_string(x + 30, ty, label, self._color(image, rgb), scale=scale)

    def _draw_live_badge(self, c, image, x: int, y: int, label: str = "实时台面"):
        """在实时画面左上角叠一个小徽标，不占版面也不遮挡主体。"""
        self._draw_overlay_badge(c, image, x, y, label, ACCENT)

    def _draw_diet_strip(self, c, image, x: int, y: int, w: int, text: str):
        """烹饪页左图底部上一行「今日粗估」：只展示已记录餐次，不遮主画面。"""
        if not text:
            return
        c.draw_rect(x + 8, y, w, 24, self._color(image, BG), thickness=-1)
        # CRO：2.4" 屏上 0.50 过小，提升到 0.58 与实时徽标同级可读；30 字约 275px < 352
        c.draw_string(x + 16, y + 3, text[:34], self._color(image, ACCENT), scale=0.58)

    @staticmethod
    def _timer_label(view: dict | None) -> str:
        """把 CookSession.timer_view()/alarm_view() 转成边端窄栏一行计时文案。"""
        if not isinstance(view, dict):
            return ""
        prefix = "提醒" if str(view.get("kind") or "") == "alarm" else "计时"
        state = str(view.get("state") or "")
        if state in ("fired", "due"):
            return f"{prefix}到点" if state == "fired" else f"{prefix}过点"
        if state == "idle":
            return "未计时"
        remain = view.get("remaining")
        if remain is None:
            return "已暂停" if state == "paused" else "未计时"
        try:
            sec = max(0, int(math.ceil(float(remain))))
        except (TypeError, ValueError, OverflowError):
            return ""
        m, s = divmod(sec, 60)
        if state == "paused":
            return f"已暂停 {m}:{s:02d}"
        return f"{prefix} {m}:{s:02d}"

    @staticmethod
    def _cook_chip_view(cook, now=None) -> dict | None:
        """做菜页计时 chip：步骤计时与「2分钟后叫我」独立提醒取最近一条展示。"""
        if cook is None:
            return None
        try:
            tv = cook.timer_view(now)
        except Exception:  # noqa: BLE001 — 脏计时不拖垮渲染
            tv = None
        av = None
        if hasattr(cook, "alarm_view"):
            try:
                av = cook.alarm_view(now)
            except Exception:  # noqa: BLE001
                av = None
        if not isinstance(av, dict):
            return tv
        if not isinstance(tv, dict):
            return av
        ts, as_ = str(tv.get("state") or ""), str(av.get("state") or "")
        if as_ in ("running", "due") and ts not in ("running", "paused"):
            return av
        if ts == "running" and as_ == "running":
            try:
                if float(av.get("remaining")) < float(tv.get("remaining")):
                    return av
            except (TypeError, ValueError):
                pass
            return tv
        order = {"running": 0, "paused": 1, "due": 2, "idle": 3, "fired": 4}
        return tv if order.get(ts, 9) <= order.get(as_, 9) else av

    def _draw_timer_chip(self, c, image, right_x: int, right_w: int,
                         y: int, view: dict | None) -> None:
        """做菜页可见计时状态：不再只靠语音报『到点我叫你』，屏上随时可核对。"""
        label = self._timer_label(view)
        if not label:
            return
        state = str((view or {}).get("state") or "")
        color = {"running": WARN, "paused": WARN, "due": WARN,
                 "fired": ACCENT}.get(state, MUTED)
        tw = self._text_width(label, 0.58)
        cw = tw + 18
        x = right_x + right_w - 10 - cw
        c.draw_rect(x, y, cw, 24, self._color(image, CARD_LIGHT), thickness=-1)
        c.draw_string(x + 9, y + 4, label, self._color(image, color), scale=0.58)

    def _preview_resized(self, image, frame: str | Path, w: int, h: int):
        """加载并缩放预览图；同文件同尺寸复用，避免每帧重复 JPEG 解码。"""
        if not hasattr(image, "load"):
            return None
        try:
            st = Path(frame).stat()
            stamp = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None
        key = (str(frame), int(w), int(h), stamp)
        cache = self._preview_image_cache
        cached = cache.get(key)
        if cached is not None:
            return cached
        img = image.load(str(frame))
        if img is None:
            return None
        resized = img.resize(int(w), int(h))
        cache[key] = resized
        if len(cache) > 12:
            for old_key in list(cache.keys())[:len(cache) - 12]:
                cache.pop(old_key, None)
        return resized

    def _draw_preview(self, c, image, x, y, w, h, frame: str | None, placeholder: str):
        c.draw_rect(x, y, w, h, self._color(image, CARD), thickness=-1)
        if frame and Path(frame).exists() and hasattr(image, "load"):
            try:
                img = self._preview_resized(image, frame, w, h)
                if img is not None:
                    c.draw_image(x, y, img)
                    return
            except Exception:  # noqa: BLE001
                pass
        plen = max(1, len(str(placeholder)))
        px = x + max(10, (w - int(plen * 16)) // 2)
        c.draw_string(px, y + h // 2 - 10, placeholder,
                      self._color(image, MUTED), scale=0.62)

    def _draw_topbar(self, c, image, title: str, *, omni: bool = False):
        rects = self.button_rects()
        c.draw_string(16, 13, title, self._color(image, FG), scale=0.86)

        def draw_tab(key, label, active, accent_bg=None, accent_fg=None):
            rx, ry, rw, rh = rects[key]
            if active:
                bg = accent_bg or ACCENT
                fg = accent_fg or BG
            else:
                bg = CARD_LIGHT
                fg = accent_fg or MUTED
            if self.pressed == key:
                bg = _shade(bg, 0.7)
            c.draw_rect(rx, ry, rw, rh, self._color(image, bg), thickness=-1)
            tx = self._centered_x(rx, rw, label, 0.68 if len(label) <= 2 else 0.58)
            c.draw_string(tx, ry + 11, label, self._color(image, fg),
                          scale=0.68 if len(label) <= 2 else 0.58)

        # 顺序：巡检 / 烹饪 / 语音（三种主模式） / 记录 / 退出
        draw_tab("tab_patrol", "巡检", (not omni) and self.page == "patrol")
        draw_tab("tab_recipe", "烹饪", (not omni) and self.page == "recipe")
        if "voice_btn" in rects:
            vlabel = "听…" if self.voice_state else "语音"
            if omni or self.voice_state:
                vbg, vfg = ACCENT, BG
            elif self.pressed == "voice_btn":
                vbg, vfg = BLUE, BG
            else:
                vbg, vfg = CARD_LIGHT, BLUE
            vx, vy, vw, vh = rects["voice_btn"]
            c.draw_rect(vx, vy, vw, vh, self._color(image, vbg), thickness=-1)
            tx = self._centered_x(vx, vw, vlabel, 0.64)
            c.draw_string(tx, vy + 12, vlabel, self._color(image, vfg), scale=0.64)
        if "tab_audit" in rects:
            draw_tab("tab_audit", "记录", self.page == "audit")
        if "exit" in rects:
            ex, ey, ew, eh = rects["exit"]
            label = "确认退出" if self.exit_confirm else "退出"
            bg = WARN if self.exit_confirm else DANGER
            fg = BG if self.exit_confirm else FG
            if self.pressed == "exit":
                bg = _shade(bg, 0.7)
            c.draw_rect(ex, ey, ew, eh, self._color(image, bg), thickness=-1)
            tx = self._centered_x(ex, ew, label, 0.64)
            c.draw_string(tx, ey + 13, label, self._color(image, fg), scale=0.64)

    # ------------------------------------------------------------ 复盘回看页
    def _draw_audit_badge(self, c, image, x: int, y: int, label: str, rgb):
        self._draw_overlay_badge(c, image, x, y, label, rgb)

    def _render_audit(self, c, image, w, h):
        """复盘回看：左侧实拍证据主图 + 右侧 4 行带缩略图时间线 + 底部翻页/筛选。

        交互：顶栏「记录」进入；点右侧任一行跳选；底部「更早 / 较新」逐条翻，
        「筛选」循环 全部→巡检→菜谱→饮食；照片缺失/哈希链断裂都如实显示，不伪造。
        """
        self._draw_topbar(c, image, "复盘回看")
        top = 58
        btn_y = h - 98
        band_y = btn_y - 40
        content_bottom = band_y - 8
        rect, right_x, right_w = self._recipe_columns(w, top, content_bottom)
        px, py, pw, ph = rect
        items = self.audit_filtered()
        sel = self.audit_selected()

        # 左侧：选中事件的证据照片（4:3，368×276 主视图）
        if sel:
            photo = self.audit_photo_file(sel)
            kind_for_ph = str(sel.get("kind") or "")
            placeholder = ("饮食记录不含照片（纯文本记忆）"
                           if kind_for_ph == "diet" else "该事件没有照片证据")
            self._draw_preview(c, image, px, py, pw, ph,
                               str(photo) if photo else None,
                               placeholder)
            kind = str(sel.get("kind") or "")
            label = AUDIT_KIND_LABELS.get(kind, kind or "事件")
            meta = sel.get("meta") if isinstance(sel.get("meta"), dict) else {}
            if kind == "patrol":
                risk = str(meta.get("risk") or "")
                if risk in RISK_TEXT:
                    label = f"{label} · {RISK_TEXT[risk][0]}"
            self._draw_audit_badge(c, image, px, py, label,
                                   AUDIT_KIND_COLORS.get(kind, BLUE))
            ts_txt = time.strftime("%m-%d %H:%M:%S",
                                   time.localtime(float(sel.get("ts") or 0)))
            tw = self._text_width(ts_txt, 0.54)
            c.draw_rect(px + pw - tw - 20, py + 8, tw + 14, 28,
                        self._color(image, BG), thickness=-1)
            c.draw_string(px + pw - tw - 14, py + 12, ts_txt,
                          self._color(image, MUTED), scale=0.54)
        else:
            self._draw_preview(c, image, px, py, pw, ph, None, "还没有复盘记录")

        # 右侧时间线卡片
        c.draw_rect(right_x, top, right_w, content_bottom - top,
                    self._color(image, CARD), thickness=-1)
        flabel = AUDIT_FILTER_LABELS.get(self.audit_filter, "全部")
        pos = f"{self.audit_idx + 1}/{len(items)}" if items else "0/0"
        c.draw_string(right_x + 10, top + 8, f"{flabel} · {pos}",
                      self._color(image, ACCENT), scale=0.62)
        chain = self.audit_chain if isinstance(self.audit_chain, dict) else {}
        chain_ok = bool(chain.get("ok", True)) and not chain.get("broken_at")
        count = int(chain.get("count", len(self.audit_entries)) or 0)
        chain_txt = f"链 OK·{count}" if chain_ok else f"链断@{chain.get('broken_at')}"
        cw = self._text_width(chain_txt, 0.48)
        c.draw_string(right_x + right_w - 8 - cw, top + 11, chain_txt,
                      self._color(image, ACCENT if chain_ok else DANGER), scale=0.48)
        if not items:
            empty_txt = ("还没有饮食记录。\n做完菜说「开饭」\n或「记一下这顿」，\n这里会出现饮食事件。"
                         if self.audit_filter == "diet" else
                         "完成一次巡检或做菜后，这里会留下带照片的事件。")
            self._draw_text(c, image, right_x + 12, top + 52,
                            empty_txt,
                            MUTED, scale=0.62, max_chars=13, max_lines=4, line_h=28)
        else:
            rows = self.audit_row_rects()
            for idx_s, (rx, ry, rw, rh) in rows.items():
                idx = int(idx_s)
                if idx >= len(items):
                    continue
                entry = items[idx]
                active = (idx == self.audit_idx)
                bg = CARD_LIGHT if active else BG
                if self.pressed == f"audit_row:{idx_s}":
                    bg = _shade(bg, 0.72)
                c.draw_rect(rx, ry, rw, rh, self._color(image, bg), thickness=-1)
                c.draw_rect(rx, ry, rw, rh,
                            self._color(image, ACCENT if active else CARD_LIGHT), thickness=1)
                # 44×44 缩略图：一眼看出哪条有实拍证据
                tx, ty = rx + 4, ry + 4
                c.draw_rect(tx, ty, 44, 44, self._color(image, CARD), thickness=-1)
                thumb = self.audit_photo_file(entry)
                if thumb is not None and hasattr(image, "load"):
                    try:
                        img = self._preview_resized(image, thumb, 44, 44)
                        if img is not None:
                            c.draw_image(tx, ty, img)
                    except Exception:  # noqa: BLE001 — 缩略图坏不崩 UI
                        pass
                kind = str(entry.get("kind") or "")
                if thumb is None and kind == "diet":
                    # 饮食事件没有照片：用文字徽标保持时间线可扫读，不伪装成照片
                    c.draw_string(tx + 10, ty + 10, "食",
                                  self._color(image, PURPLE), scale=0.90)
                klabel = AUDIT_KIND_LABELS.get(kind, kind or "事件")
                kcolor = AUDIT_KIND_COLORS.get(kind, BLUE)
                ets = time.strftime("%H:%M:%S",
                                    time.localtime(float(entry.get("ts") or 0)))
                c.draw_string(tx + 50, ry + 5, ets, self._color(image, MUTED), scale=0.48)
                kw = self._text_width(klabel, 0.48)
                c.draw_string(rx + rw - 6 - kw, ry + 5, klabel,
                              self._color(image, kcolor), scale=0.48)
                title = friendly_patrol_summary(
                    entry.get("title") or entry.get("action") or "事件",
                    fallback="事件")
                self._draw_text(c, image, tx + 50, ry + 25, title,
                                FG if active else MUTED, scale=0.54,
                                max_chars=12, max_lines=1, line_h=18)

        # 选中事件摘要条（底部按钮上方）
        if sel:
            title = friendly_patrol_summary(
                str(sel.get("title") or "").strip(), fallback="事件")
            summary = friendly_patrol_summary(
                sel.get("summary") or "").strip()
            line = f"{title} · {summary}" if summary else title
            chars = max(20, int((w - 32) / (21 * 0.58)))
            self._draw_text(c, image, 16, band_y + 2, line, FG,
                            scale=0.58, max_chars=chars, max_lines=2, line_h=17)
        else:
            c.draw_string(16, band_y + 5, "巡检/做菜事件会带照片存档，可回看也能出报告",
                          self._color(image, MUTED), scale=0.62)

        # 底部：更早 / 筛选 / 较新
        rects = self.button_rects()
        has_older = bool(items) and self.audit_idx < len(items) - 1
        has_newer = bool(items) and self.audit_idx > 0
        prev_label = "更早" if has_older else "已最早"
        next_label = "较新" if has_newer else "已最新"
        filter_label = f"筛选：{AUDIT_FILTER_LABELS.get(self.audit_filter, '全部')}"
        self._draw_button(c, image, "audit_prev", rects["audit_prev"], prev_label,
                          CARD_LIGHT if has_older else GREY,
                          FG if has_older else MUTED, scale=0.78)
        self._draw_button(c, image, "audit_filter", rects["audit_filter"], filter_label,
                          CARD_LIGHT, BLUE, scale=0.74)
        self._draw_button(c, image, "audit_next", rects["audit_next"], next_label,
                          CARD_LIGHT if has_newer else GREY,
                          FG if has_newer else MUTED, scale=0.78)

    # ------------------------------------------------------------ 渲染
    def render(self):
        # 休眠时跳过整套画布绘制（640×480 软件渲染约耗 CPU）；唤醒时由主循环立即重绘。
        if self.power_sleeping:
            return
        if self._disp is None:
            self._ensure()
        image = self._modules()[1]
        c = self._canvas
        w, h = self.w, self.h
        c.draw_rect(0, 0, w, h, self._color(image, BG), thickness=-1)
        if self.omni_state:
            self._render_omni(c, image, w, h)
        elif self.page == "audit":
            self._render_audit(c, image, w, h)
        elif self.page == "recipe":
            self._render_recipe(c, image, w, h)
        else:
            self._render_patrol(c, image, w, h)
        # 全局安全告警条：后台巡检在烹饪页/实时问答/复盘页发现的告警
        # 不能被当前页面吞掉（巡检页自身已有同位置告警条，不重复画）。
        if self.alert and (self.page != "patrol" or self.omni_state):
            self._draw_global_alert(c, image, w, h)
        if (self.first_use_visible and not self.omni_state
                and not self.voice_state and self.page != "audit"):
            self._render_first_use(c, image, w, h)
        self._draw_feedback_border(c, image, w, h)
        self._disp.show(c)

    def _draw_global_alert(self, c, image, w: int, h: int) -> None:
        band_y = h - 138
        c.draw_rect(16, band_y, w - 32, 34, self._color(image, DANGER), thickness=-1)
        c.draw_string(24, band_y + 5, friendly_patrol_alert(self.alert)[:36],
                      self._color(image, FG), scale=0.66)


    def _voice_mode_hints(self) -> list[str]:
        """语音模式右栏提示：按进入前的模式/当前菜/巡检状态给可问的问题。"""
        ret = str(getattr(self, "omni_return_page", "") or "patrol")
        if ret == "recipe":
            dish = ""
            if self.cook is not None:
                cand = getattr(self.cook, "dish", None)
                if isinstance(cand, dict):
                    dish = str(cand.get("name") or "")
            elif self.dishes:
                idx = min(max(0, self.dish_idx), len(self.dishes) - 1)
                item = self.dishes[idx]
                if isinstance(item, dict):
                    dish = str(item.get("name") or "")
            if self.cook is not None and self.cook_step:
                return ["这一步火候怎么判断？", "食材不够怎么替换？", "刚才说了哪些步骤？"]
            if dish:
                return [f"{dish}先做什么？", "需要哪些食材？", "今天吃了什么？"]
            return ["这道菜先做什么？", "需要哪些食材？", "今天吃了什么？"]
        return ["刚才巡检结果怎么样？", "最近有异常吗？", "离开厨房是什么模式？"]

    def _voice_memory_line(self) -> str:
        """右栏底部一行「记得」：最近一条巡检/烹饪记录、当前做菜、今日饮食。"""
        bits: list[str] = []
        try:
            entries = getattr(self, "audit_entries", None) or []
            if entries:
                e = entries[0]
                kind = {"patrol": "巡检", "diet": "饮食", "cook": "做菜",
                        "pool": "食材", "select": "选菜"}.get(
                            str(e.get("kind") or ""), "记录")
                title = friendly_status(str(e.get("title") or ""))[:14]
                if title:
                    bits.append(f"最近{kind}：{title}")
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.cook is not None and self.cook_step:
                sname = str(self.cook_step)[:12]
                bits.append(f"在做第{int(self.cook.idx)}/{int(self.cook_total)}步 {sname}")
            elif self.dishes:
                idx = min(max(0, self.dish_idx), len(self.dishes) - 1)
                item = self.dishes[idx]
                if isinstance(item, dict) and item.get("name"):
                    bits.append(f"已选：{str(item.get('name'))[:10]}")
            elif self.pool.active_names():
                bits.append(f"食材 {len(self.pool.active_names())} 样")
        except Exception:  # noqa: BLE001
            pass
        try:
            sm = getattr(self, "diet_summary", None)
            if isinstance(sm, dict) and int(sm.get("meals", 0) or 0) > 0:
                bits.append(nutrition.format_summary(sm, compact=True)[:28])
        except Exception:  # noqa: BLE001
            pass
        return " · ".join(bits[:3]) if bits else "可以问巡检结果，也可以问当前烹饪步骤"

    def _main_topbar_title(self) -> str:
        """主界面顶栏标题：语音模式下沿用进入前的页面标题，不另起页头。"""
        if self.page == "recipe":
            if self.cook is not None and bool(self.cook_step):
                return "跟着做"
            if self.pool_confirm and bool(self.pool.all_names()):
                return "核对食材"
            return brand.SKILL_COOKING_NAME
        return brand.BRAND_NAME

    def _render_omni(self, c, image, w, h):
        """语音模式（带上下文的 AI 自由问答）：左侧 368×276 实时台面画面与巡检/烹饪页一致，
        右侧 228px 上下显示「你问」（用户）与「灶灵回答」（AI），可问提示与记忆摘要；
        顶栏保持主界面布局，语音按钮在原始次级位置并仅高亮（无角标），底部一键返回进入前的模式。"""
        self._draw_topbar(c, image, self._main_topbar_title(), omni=True)
        top = 58
        btn_y = h - 98
        band_y = btn_y - 40
        content_bottom = band_y - 8
        rect, right_x, right_w = self._recipe_columns(w, top, content_bottom)
        px, py, pw, ph = rect
        preview = self.live_frame or self.frame_path
        self._draw_preview(c, image, px, py, pw, ph, preview, "等待画面…")
        if self.live_frame and Path(self.live_frame).exists():
            self._draw_live_badge(c, image, px, py)
        elif self.live_error:
            c.draw_string(px + 12, py + ph - 28,
                          f"台面：{friendly_live_error(self.live_error)}",
                          self._color(image, MUTED), scale=0.54)

        card_h = max(120, content_bottom - top)
        c.draw_rect(right_x, top, right_w, card_h, self._color(image, CARD), thickness=-1)
        status = friendly_omni_status(
            self.omni_status or ("连接中…" if self.omni_state == "connecting"
                                 else "正在听你说…"))[:8]
        c.draw_string(right_x + 12, top + 9, "语音模式",
                      self._color(image, ACCENT), scale=0.56)
        c.draw_string(right_x + 76, top + 12, "自由问答",
                      self._color(image, MUTED), scale=0.44)
        sw = self._text_width(status, 0.42)
        c.draw_string(max(right_x + 128, right_x + right_w - 10 - sw), top + 13,
                      status, self._color(image,
                                          ACCENT if self.omni_state == "active" else WARN),
                      scale=0.42)

        # 你问（本地首问/显式提问的识别文本；MAP 后续追问以语音回答为主）
        c.draw_string(right_x + 12, top + 34, "你问", self._color(image, MUTED),
                      scale=0.50)
        qx, qy, qw, qh = right_x + 10, top + 49, right_w - 20, 40
        c.draw_rect(qx, qy, qw, qh, self._color(image, CARD_LIGHT), thickness=-1)
        q = friendly_status(str(getattr(self, "omni_question", "") or "").strip())[:60]
        if q:
            sc, mc, lh, ml = fit_reading_layout(
                q, qw - 12, qh - 6, scales=(0.58, 0.54, 0.50, 0.46),
                char_px=18.0, line_factor=24.0)
            self._draw_text(c, image, qx + 6, qy + 4, q, FG,
                            scale=sc, max_chars=mc, max_lines=ml, line_h=lh)
        else:
            c.draw_string(qx + 6, qy + 12, "直接说话，我在听…",
                          self._color(image, MUTED), scale=0.50)

        # 灶灵回答
        c.draw_string(right_x + 12, top + 96, "灶灵回答", self._color(image, ACCENT),
                      scale=0.54)
        reply = friendly_status(str(self.omni_reply or "").strip())[:300]
        body_y = top + 116
        memory_y = content_bottom - 44
        c.draw_rect(right_x + 10, body_y - 4, right_w - 20,
                    max(36, memory_y - body_y - 2),
                    self._color(image, CARD_LIGHT), thickness=-1)
        if reply:
            sc, mc, lh, ml = fit_reading_layout(
                reply, right_w - 24, memory_y - body_y - 4,
                scales=(0.66, 0.60, 0.54, 0.48), char_px=19.0, line_factor=26.0)
            self._draw_text(c, image, right_x + 12, body_y, reply, FG,
                            scale=sc, max_chars=mc, max_lines=ml, line_h=lh)
        else:
            hints = list(getattr(self, "omni_hints", None) or []) or self._voice_mode_hints()
            if self.omni_state == "connecting":
                hint = "正在连接 AI，稍等几秒…\n准备好后直接开口问"
            elif self.omni_status and ("失败" in str(self.omni_status)
                                      or "不可用" in str(self.omni_status)):
                hint = str(self.omni_status)
            else:
                hint = "带上下文的 AI 自由问答，直接说。\n比如：\n" + "\n".join(
                    f"· {h}" for h in hints[:3])
            sc, mc, lh, ml = fit_reading_layout(
                hint, right_w - 24, memory_y - body_y - 4,
                scales=(0.60, 0.56, 0.50, 0.46), char_px=18.0, line_factor=24.0)
            self._draw_text(c, image, right_x + 12, body_y, hint, MUTED,
                            scale=sc, max_chars=mc, max_lines=ml, line_h=lh)

        # 记忆/上下文摘要（最近记录、当前菜、今日饮食）
        c.draw_rect(right_x + 10, memory_y, right_w - 20, 36,
                    self._color(image, CARD_LIGHT), thickness=-1)
        mem = self._voice_memory_line()
        sc, mc, lh, ml = fit_reading_layout(
            mem, right_w - 32, 30, scales=(0.48, 0.44, 0.40),
            char_px=16.0, line_factor=16.0)
        self._draw_text(c, image, right_x + 16, memory_y + 3, mem, MUTED,
                        scale=sc, max_chars=mc, max_lines=min(2, ml), line_h=lh)

        ret = str(getattr(self, "omni_return_page", "") or "patrol")
        ret_lbl = MODE_LABELS.get(ret, MODE_PATROL)
        auto_sec = float(getattr(self, "omni_auto_return_sec", 0.0) or 0.0)
        if auto_sec > 0:
            tip = f"问完约{auto_sec:g}秒自动回{ret_lbl}，也可点下方返回"
        else:
            tip = f"点下方按钮返回{ret_lbl} · 左侧实时画面不变"
        tx = 16
        tw = self._text_width(tip, 0.60)
        if tw > w - 32:
            tip = f"问完自动回{ret_lbl}" if auto_sec > 0 else f"点下方返回{ret_lbl}"
        c.draw_string(tx, band_y + 5, tip, self._color(image, MUTED), scale=0.60)
        rects = self.button_rects()
        self._draw_button(c, image, "omni_stop", rects["omni_stop"],
                          f"返回{ret_lbl}", ACCENT, BG, scale=0.92)

    def _render_first_use(self, c, image, w, h):
        """首次使用三模式引导卡：一屏看懂巡检/烹饪/语音，点任意位置开始。"""
        x, y, cw, ch = 16, 58, w - 32, h - 74
        c.draw_rect(x, y, cw, ch, self._color(image, CARD), thickness=-1)
        c.draw_rect(x, y, cw, 42, self._color(image, ACCENT), thickness=-1)
        c.draw_string(x + 14, y + 9, "第一次用灶灵？三种模式一眼懂",
                      self._color(image, BG), scale=0.78)
        rows = [
            (MODE_PATROL, "自动盯灶台：有危险会喊你、发提醒", BLUE),
            (MODE_COOKING, "放食材 / 手机补图 / 随口说 → 推荐菜、分步教做", ORANGE),
            (MODE_VOICE, "带上下文的 AI 自由问答：随便问，结合当前巡检/做菜上下文", ACCENT),
        ]
        ry = y + 58
        for label, desc, color in rows:
            c.draw_rect(x + 14, ry + 2, 104, 30, self._color(image, color),
                        thickness=-1)
            c.draw_string(x + 22, ry + 6, label, self._color(image, BG), scale=0.62)
            sc, mc, lh, ml = fit_reading_layout(
                desc, cw - 140, 60, scales=(0.68, 0.62, 0.56),
                char_px=20.0, line_factor=26.0)
            self._draw_text(c, image, x + 130, ry, desc, FG,
                            scale=sc, max_chars=mc, max_lines=min(2, ml), line_h=lh)
            ry += 72
        c.draw_string(x + 14, y + ch - 36,
                      "点屏幕任意位置开始 · 顶栏「语音」也可随时进入语音模式",
                      self._color(image, MUTED), scale=0.62)

    def _render_patrol(self, c, image, w, h):
        self._draw_topbar(c, image, brand.BRAND_NAME)
        top = 58
        btn_y = h - 98
        band_y = btn_y - 40
        content_bottom = band_y - 8
        if self.voice_state:
            self._render_voice(c, image, top, content_bottom, page="patrol")
            return
        # 与烹饪页共用同一主从几何：左侧 368×276 实时台面（57.5% 宽）+ 右侧 228px 窄栏
        rect, right_x, right_w = self._recipe_columns(w, top, content_bottom)
        px, py, pw, ph = rect

        risk_h = 112
        c.draw_rect(right_x, top, right_w, risk_h, self._color(image, CARD), thickness=-1)
        risk_label, risk_rgb = RISK_TEXT.get(self.risk, RISK_TEXT["unknown"])
        # 左侧状态色条：远距/余光也能分辨安全/警告/危险，不只靠小字颜色
        c.draw_rect(right_x, top, 6, risk_h, self._color(image, risk_rgb), thickness=-1)
        c.draw_string(right_x + 16, top + 10, risk_label,
                      self._color(image, risk_rgb), scale=1.2)
        mode_txt = f"模式：{MODE_TEXT.get(self.mode, self.mode)}"
        mw = self._text_width(mode_txt, 0.58)
        c.draw_string(right_x + right_w - 12 - mw, top + 16, mode_txt,
                      self._color(image, BLUE), scale=0.58)
        chars = max(10, int((right_w - 28) / (21 * 0.66)))
        self._draw_text(c, image, right_x + 16, top + 56,
                        friendly_patrol_summary(self.summary), FG,
                        scale=0.66, max_chars=chars, max_lines=2, line_h=24)

        det_y = top + risk_h + 8
        det_h = max(70, content_bottom - det_y)
        c.draw_rect(right_x, det_y, right_w, det_h, self._color(image, CARD), thickness=-1)
        lines = []
        for d in self.detail[:3]:
            label = d.get("target_label") or d.get("target_id") or "目标"
            s = friendly_patrol_detail(d.get("summary") or d.get("scene") or "")
            normal = bool(d.get("normal"))
            flag = "OK" if normal else "!"
            lines.append((f"[{flag}] {label}：{s}", MUTED if normal else DANGER))
        if not lines:
            lines = [("尚无判定结果", MUTED)]
        y = det_y + 10
        det_chars = max(10, int((right_w - 24) / (21 * 0.58)))
        for line, line_rgb in lines[:3]:
            wrapped = board._wrap_text(line, det_chars)[:2]
            need_h = len(wrapped) * 22
            if y + need_h > content_bottom - 4:
                break
            self._draw_text(c, image, right_x + 12, y, line, line_rgb,
                            scale=0.58, max_chars=det_chars, max_lines=2, line_h=22)
            y += need_h + 2

        preview = self.live_frame or self.frame_path
        self._draw_preview(c, image, px, py, pw, ph, preview,
                           "等待第一张实拍画面…")
        if self.live_frame and Path(self.live_frame).exists():
            self._draw_live_badge(c, image, px, py)
        elif self.live_error:
            c.draw_string(px + 12, py + ph - 28,
                          f"台面：{friendly_live_error(self.live_error)}",
                          self._color(image, MUTED), scale=0.54)

        if self.alert:
            c.draw_rect(16, band_y, w - 32, 34, self._color(image, DANGER), thickness=-1)
            c.draw_string(24, band_y + 5, friendly_patrol_alert(self.alert)[:36],
                          self._color(image, FG), scale=0.66)
        elif not self._draw_notice(c, image, 16, band_y, w - 32):
            ts = time.strftime("%H:%M:%S", time.localtime(self.last_ts)) if self.last_ts else "--:--:--"
            c.draw_string(16, band_y + 5,
                          f"{friendly_status(self.status)} · 上次巡检 {ts}",
                          self._color(image, MUTED), scale=0.64)

        rects = self.button_rects()
        toggle_txt = "切到离开厨房" if self.mode != "away" else "切到在家"
        urgent = ((self.risk in ("danger", "warn") or bool(self.alert))
                  and not self.acknowledged)
        # 单一主 CTA 随状态切换：异常时「我在这里」优先（用户先确认安全），
        # 正常时「立即巡检」优先；切模式始终深底亮蓝字次级，不再抢主 CTA。
        if urgent:
            self._draw_button(c, image, "patrol", rects["patrol"], "立即巡检",
                              CARD_LIGHT, FG)
            self._draw_button(c, image, "toggle_mode", rects["toggle_mode"],
                              toggle_txt, CARD_LIGHT, BLUE)
            self._draw_button(c, image, "ack", rects["ack"], "我在这里",
                              ACCENT, BG)
        else:
            self._draw_button(c, image, "patrol", rects["patrol"], "立即巡检",
                              ACCENT, BG)
            self._draw_button(c, image, "toggle_mode", rects["toggle_mode"],
                              toggle_txt, CARD_LIGHT, BLUE)
            self._draw_button(c, image, "ack", rects["ack"], "我在这里",
                              GREY, FG)

    def _render_recipe(self, c, image, w, h):
        top = 58
        btn_y = h - 98
        band_y = btn_y - 40
        content_bottom = band_y - 8
        cooked = self.cook is not None and bool(self.cook_step)
        in_pool = self.pool_confirm and bool(self.pool.all_names())
        if cooked:
            title = "跟着做"
        elif in_pool:
            title = "核对食材"
        else:
            title = brand.SKILL_COOKING_NAME
        self._draw_topbar(c, image, title)

        if self.voice_state:
            self._render_voice(c, image, top, content_bottom, page="recipe")
        elif cooked:
            self._render_cooking(c, image, w, h, top, content_bottom)
        elif self.pool_confirm and self.pool.all_names():
            self._render_pool_confirm(c, image, w, h, top, content_bottom)
        else:
            self._render_recipe_home(c, image, w, h, top, content_bottom)

        # 状态条（语音阶段显示听写倒计时/提示；模式切换提示条优先显示）
        if not self._draw_notice(c, image, 16, band_y, w - 32):
            c.draw_string(16, band_y + 5,
                          friendly_status(self.recipe_status,
                                          fallback="这一步暂时没成功，请再试一次。")[:44],
                          self._color(image, MUTED), scale=0.64)

        if self.voice_state:
            return
        rects = self.button_rects()
        if cooked:
            done = bool(self.cook and self.cook.done)
            primary = "再做一遍" if done else "下一步"
            self._draw_button(c, image, "recipe_step", rects["recipe_step"],
                              primary, ACCENT, BG, scale=0.95)
            self._draw_button(c, image, "recipe_repeat", rects["recipe_repeat"],
                              "重做", GREY, FG, scale=0.8)
            self._draw_button(c, image, "recipe_next_dish", rects["recipe_next_dish"],
                              "换一道", GREY, FG, scale=0.8)
        elif self.dishes:
            self._draw_button(c, image, "recipe_step", rects["recipe_step"],
                              "开始教学", ACCENT, BG)
            self._draw_button(c, image, "recipe_next_dish", rects["recipe_next_dish"],
                              f"换一道 {self.dish_idx + 1}/{len(self.dishes)}",
                              CARD_LIGHT, BLUE, scale=0.72)
            self._draw_button(c, image, "recipe_edit_pool", rects["recipe_edit_pool"],
                              "改食材", GREY, FG, scale=0.84)
        elif self.pool_confirm and self.pool.all_names():
            has_active = bool(self.pool.active_names())
            self._draw_button(c, image, "recipe_confirm", rects["recipe_confirm"],
                              "确认看推荐" if has_active else "至少留1样",
                              ACCENT if has_active else GREY,
                              BG if has_active else FG, scale=0.8)
            up_label = "收补图" if self.upload_waiting else "手机补图"
            self._draw_button(c, image, "recipe_upload_btn", rects["recipe_upload_btn"],
                              up_label, GREY, FG, scale=0.82)
            self._draw_button(c, image, "recipe_voice_btn", rects["recipe_voice_btn"],
                              "随口说", GREY, FG, scale=0.84)
        elif self.ingredients:
            self._draw_button(c, image, "recipe_edit_pool", rects["recipe_edit_pool"],
                              "改食材", ACCENT, BG, scale=0.84)
            up_label = "收补图" if self.upload_waiting else "手机补图"
            self._draw_button(c, image, "recipe_upload_btn", rects["recipe_upload_btn"],
                              up_label, GREY, FG, scale=0.82)
            self._draw_button(c, image, "recipe_voice_btn", rects["recipe_voice_btn"],
                              "随口说", GREY, FG, scale=0.84)
        else:
            up_label = "收补图" if self.upload_waiting else "手机补图"
            self._draw_button(c, image, "recipe_upload_btn", rects["recipe_upload_btn"],
                              up_label, ACCENT, BG, scale=0.95)
            self._draw_button(c, image, "recipe_voice_btn", rects["recipe_voice_btn"],
                              "随口说", CARD_LIGHT, BLUE, scale=0.95)

    def _render_voice(self, c, image, top, content_bottom, page: str = "recipe"):
        """语音输入态（两页共用）：巡检页说模式口令切页；烹饪页还可说「还有…」入池。"""
        card_h = max(140, content_bottom - top)
        c.draw_rect(16, top, 608, card_h, self._color(image, CARD), thickness=-1)
        listening = self.voice_state == "listening"
        title = "正在听你说…" if listening else "正在识别语音…"
        c.draw_string(34, top + 16, title, self._color(image, ACCENT), scale=1.05)
        if page == "patrol":
            prompt = friendly_status(self.voice_prompt) or "请说：烹饪 / 开始巡检 / 或直接提问"
            hint = ("口令切页；开放问题自动转问 AI"
                    if listening else "识别中，稍等…")
        else:
            prompt = friendly_status(self.voice_prompt) or "请说：还有西红柿、鸡蛋；也可直接提问"
            hint = ("口令 / 食材本地处理；开放问题转问 AI"
                    if listening else "识别中，稍等…")
        self._draw_text(c, image, 34, top + 62, prompt,
                        FG, scale=0.78, max_chars=24, max_lines=2, line_h=36)
        tick = (friendly_status(self.recipe_status,
                                fallback="这一步暂时没成功，请再试一次。")
                if listening else "")
        if tick and tick not in ("正在听…", "请说：还有…（例：还有西红柿、鸡蛋）"):
            c.draw_string(34, top + card_h - 86, tick[:30],
                          self._color(image, ACCENT), scale=0.62)
        self._draw_text(c, image, 34, top + card_h - 58, hint,
                        MUTED, scale=0.62, max_chars=30, max_lines=2, line_h=24)

    def _draw_pool_chip(self, c, image, name, rect):
        x, y, w, h = rect
        active = not self.pool.is_excluded(name)
        bg = CARD_LIGHT if active else BG
        if self.pressed == f"pool_chip:{name}":
            bg = _shade(bg, 0.7)
        c.draw_rect(x, y, w, h, self._color(image, bg), thickness=-1)
        c.draw_rect(x, y, w, h, self._color(image, ACCENT if active else GREY), thickness=1)
        c.draw_string(x + 8, y + 3, name[:5],
                      self._color(image, FG if active else MUTED), scale=0.64)
        tag = (self.pool.source_text(name) if active else "已去掉·点恢复")[:9]
        c.draw_string(x + 8, y + 26, tag,
                      self._color(image, ACCENT if active else WARN), scale=0.50)

    def _render_pool_confirm(self, c, image, w, h, top, content_bottom):
        """食材池确认页：左侧 4:3 实时台面主视图（368×276），右侧 228px 窄栏放食材 chips。"""
        rect, right_x, right_w = self._recipe_columns(w, top, content_bottom)
        px, py, pw, ph = rect
        preview = self.live_frame or self.recipe_frame or self.frame_path
        self._draw_preview(c, image, px, py, pw, ph, preview, "实时台面…")
        if self.live_frame:
            self._draw_live_badge(c, image, px, py)
        elif self.live_error:
            c.draw_string(px + 12, py + ph - 28,
                          f"台面：{friendly_live_error(self.live_error)}",
                          self._color(image, MUTED), scale=0.54)

        card_h = max(120, content_bottom - top)
        c.draw_rect(right_x, top, right_w, card_h, self._color(image, CARD), thickness=-1)
        c.draw_string(right_x + 12, top + 8,
                      f"食材池（{len(self.pool.all_names())}）",
                      self._color(image, ACCENT), scale=0.82)
        pages = self.pool_page_count()
        page_note = (f"{self.pool_page + 1}/{pages} 页 · 点选去掉" if pages > 1
                     else "点食材可去掉/恢复")
        c.draw_string(right_x + 12, top + 34, page_note,
                      self._color(image, MUTED), scale=0.56)
        nav = self.pool_nav_rects()
        if nav:
            has_prev = self.pool_page > 0
            has_next = self.pool_page < pages - 1
            self._draw_button(c, image, "pool_prev", nav["pool_prev"], "上页",
                              CARD_LIGHT if has_prev else GREY,
                              FG if has_prev else MUTED, scale=0.62)
            self._draw_button(c, image, "pool_next", nav["pool_next"], "下页",
                              CARD_LIGHT if has_next else GREY,
                              FG if has_next else MUTED, scale=0.62)
        for name, chip_rect in self.pool_chip_rects().items():
            self._draw_pool_chip(c, image, name, chip_rect)
        if self.recipe_message and pages == 1:
            self._draw_text(c, image, right_x + 12, content_bottom - 22,
                            friendly_recipe_text(self.recipe_message), MUTED,
                            scale=0.5, max_chars=14, max_lines=1)

    def _render_cooking(self, c, image, w, h, top, content_bottom):
        """做菜模式：有实时画面时台面为主视图（368×276），右侧 228px 窄栏放大字步骤；
        无实时画面时退回整宽大字卡（不伪造画面）。步骤字号自适应，库内 158 道菜
        全部步骤完整显示，不静默截断（最长 76 字也能在窄栏完整读完）。"""
        dish = self.dishes[self.dish_idx] if self.dishes else {}
        name = str(dish.get("name", ""))
        mins = dish.get("mins", "")
        missing = dish.get("missing") or []
        meta = (f"约{mins}分钟 · " + (f"缺：{'、'.join(map(str, missing))}" if missing else "食材齐")
                + f" · 共 {self.cook_total} 步")
        live_on = bool(self.live_frame and Path(self.live_frame).exists())
        total = max(1, int(self.cook_total or 1))
        done_n = max(0, min(int(self.cook_idx or 0), total))
        done = bool(self.cook and self.cook.done)
        head = "完成" if done else f"第 {self.cook_idx} / {self.cook_total} 步"

        if live_on:
            rect, right_x, right_w = self._recipe_columns(w, top, content_bottom)
            px, py, pw, ph = rect
            self._draw_preview(c, image, px, py, pw, ph, self.live_frame, "实时台面…")
            self._draw_live_badge(c, image, px, py)
            if self.live_error:
                c.draw_string(px + 12, py + ph - 28,
                              f"台面：{friendly_live_error(self.live_error)}",
                              self._color(image, MUTED), scale=0.54)

            c.draw_rect(right_x, top, right_w, content_bottom - top,
                        self._color(image, CARD), thickness=-1)
            self._draw_text(c, image, right_x + 10, top + 8, name, ACCENT,
                            scale=0.82, max_chars=11, max_lines=1, line_h=24)
            live_meta = f"约{mins}分钟 · {total}步"
            if missing:
                live_meta += f" · 缺{len(missing)}样"
            else:
                live_meta += " · 食材齐"
            self._draw_text(c, image, right_x + 10, top + 34, live_meta, MUTED,
                            scale=0.56, max_chars=18, max_lines=1, line_h=22)
            bar_x, bar_y, bar_w = right_x + 10, top + 58, right_w - 20
            c.draw_rect(bar_x, bar_y, bar_w, 8, self._color(image, CARD_LIGHT), thickness=-1)
            if done_n:
                c.draw_rect(bar_x, bar_y, max(8, int(bar_w * done_n / total)), 8,
                            self._color(image, ACCENT), thickness=-1)
            c.draw_string(right_x + 10, top + 72, head, self._color(image, WARN), scale=0.72)
            timer_view = self._cook_chip_view(self.cook) if self.cook is not None else None
            self._draw_timer_chip(c, image, right_x, right_w, top + 68, timer_view)
            step_y = top + 98
            sc, mc, lh, ml = fit_reading_layout(
                self.cook_step, right_w - 20, content_bottom - step_y,
                scales=(0.86, 0.80, 0.74, 0.68))
            self._draw_text(c, image, right_x + 10, step_y, self.cook_step, FG,
                            scale=sc, max_chars=mc, max_lines=ml, line_h=lh)
            return

        # 无实时画面：保持整屏大字步骤卡（远距可读优先）
        card_w = w - 32
        c.draw_rect(16, top, card_w, 70, self._color(image, CARD), thickness=-1)
        self._draw_text(c, image, 28, top + 6, name, ACCENT,
                        scale=1.0, max_chars=24, max_lines=1)
        c.draw_string(28, top + 42, meta, self._color(image, MUTED), scale=0.62)

        st_y = top + 78
        st_h = max(100, content_bottom - st_y)
        c.draw_rect(16, st_y, card_w, st_h, self._color(image, CARD), thickness=-1)
        bar_x, bar_y, bar_w = 28, st_y + 12, card_w - 24
        c.draw_rect(bar_x, bar_y, bar_w, 8, self._color(image, CARD_LIGHT), thickness=-1)
        if done_n:
            c.draw_rect(bar_x, bar_y, max(8, int(bar_w * done_n / total)), 8,
                        self._color(image, ACCENT), thickness=-1)
        c.draw_string(28, st_y + 28, head, self._color(image, WARN), scale=0.8)
        timer_view = self._cook_chip_view(self.cook) if self.cook is not None else None
        self._draw_timer_chip(c, image, 16, card_w, st_y + 24, timer_view)
        step_y = st_y + 64
        sc, mc, lh, ml = fit_reading_layout(
            self.cook_step, card_w - 20, content_bottom - step_y,
            scales=(1.0, 0.94, 0.88, 0.82))
        self._draw_text(c, image, 28, step_y, self.cook_step, FG,
                        scale=sc, max_chars=mc, max_lines=ml, line_h=lh)
        if self.live_error:
            c.draw_string(28, content_bottom - 16,
                          f"台面画面：{friendly_live_error(self.live_error)}",
                          self._color(image, MUTED), scale=0.58)

    def _render_recipe_home(self, c, image, w, h, top, content_bottom):
        """烹饪首页/推荐页：左侧 4:3 实时台面主视图（368×276），右侧 228px 窄栏只放
        当前推荐的关键决策信息（菜名/时长/缺什么/需要什么），不放重复按钮说明。"""
        rect, right_x, right_w = self._recipe_columns(w, top, content_bottom)
        px, py, pw, ph = rect

        preview = self.live_frame or self.recipe_frame or self.frame_path
        self._draw_preview(c, image, px, py, pw, ph, preview, "把食材放到镜头下…")
        if self.live_frame and Path(self.live_frame).exists():
            self._draw_live_badge(c, image, px, py)
        elif self.live_error:
            c.draw_string(px + 12, py + ph - 28,
                          f"台面：{friendly_live_error(self.live_error)}",
                          self._color(image, MUTED), scale=0.54)
        if isinstance(self.diet_summary, dict) and self.diet_summary.get("meals"):
            txt = nutrition.format_summary(self.diet_summary, compact=True)
            self._draw_diet_strip(c, image, px, py + ph - 58,
                                  pw - 16, txt)
        # 画面底部叠一行当前食材/来源（不另占文字栏）
        if self.ingredients:
            ing_txt = "食材：" + "、".join(self.ingredients)
            c.draw_rect(px, py + ph - 30, pw, 30, self._color(image, BG), thickness=-1)
            c.draw_string(px + 10, py + ph - 24, ing_txt[:27],
                          self._color(image, FG), scale=0.6)

        if self.dishes:
            cur = self.dishes[self.dish_idx]
            card_h = max(140, content_bottom - top)
            c.draw_rect(right_x, top, right_w, card_h, self._color(image, CARD), thickness=-1)
            title_y = top + 8
            y = self._draw_text(c, image, right_x + 12, title_y, cur.get("name", ""),
                                ACCENT, scale=0.86, max_chars=10, max_lines=2, line_h=28)
            mins = cur.get("mins", "")
            missing = cur.get("missing") or []
            meta = f"推荐 {self.dish_idx + 1}/{len(self.dishes)} · 约{mins}分钟"
            y = self._draw_text(c, image, right_x + 12, y + 2, meta, MUTED,
                                scale=0.58, max_chars=15, max_lines=1, line_h=24)
            tags = cur.get("tags") or []
            if tags:
                y = self._draw_text(c, image, right_x + 12, y + 1,
                                    " · ".join(map(str, tags[:2])), MUTED,
                                    scale=0.54, max_chars=17, max_lines=1, line_h=22)
            c.draw_rect(right_x + 12, y + 2, right_w - 24, 1,
                        self._color(image, CARD_LIGHT), thickness=-1)
            y += 9
            used = cur.get("used") or []
            if used:
                used_txt = "用上：" + "、".join(map(str, used))
                y = self._draw_text(c, image, right_x + 12, y, used_txt, ACCENT,
                                    scale=0.58, max_chars=16, max_lines=1, line_h=21)
                y += 1
            if missing:
                c.draw_string(right_x + 12, y, f"缺 {len(missing)} 样",
                              self._color(image, WARN), scale=0.62)
                y += 22
                y = self._draw_text(c, image, right_x + 12, y,
                                    "、".join(map(str, missing)), WARN,
                                    scale=0.60, max_chars=15, max_lines=2, line_h=23)
            else:
                c.draw_string(right_x + 12, y, "食材齐 · 可直接做",
                              self._color(image, ACCENT), scale=0.60)
                y += 25
            needs = cur.get("needs") or cur.get("needs_raw") or []
            if needs:
                c.draw_string(right_x + 12, y + 2, "需要",
                              self._color(image, MUTED), scale=0.56)
                y += 22
                need_txt = "、".join(map(str, needs))
                reserve = 2 if self.recipe_message else 24
                avail = max(24, content_bottom - y - reserve)
                sc, mc, lh, ml = fit_reading_layout(
                    need_txt, right_w - 24, avail, scales=(0.64, 0.60, 0.56, 0.52))
                self._draw_text(c, image, right_x + 12, y, need_txt, FG,
                                scale=sc, max_chars=mc, max_lines=ml, line_h=lh)

            if self.recipe_message:
                # 没找到菜时的说明放在底部一行（卡片内），不挤占主信息
                self._draw_text(c, image, right_x + 12, content_bottom - 24,
                                friendly_recipe_text(self.recipe_message), MUTED,
                                scale=0.50, max_chars=16, max_lines=1)
            else:
                # 价值锚点：利用窄栏底部留白，强化「在家做更省」决策理由
                c.draw_string(right_x + 12, content_bottom - 28,
                              "预计比外卖省 15～25 元",
                              self._color(image, ACCENT), scale=0.54)
        else:
            card_h = max(120, content_bottom - top)
            c.draw_rect(right_x, top, right_w, card_h, self._color(image, CARD), thickness=-1)
            body_chars = max(10, int((right_w - 24) / (21 * 0.66)))
            body_lines = max(4, (content_bottom - (top + 52)) // 26)
            if self.camera_scanning:
                c.draw_string(right_x + 12, top + 12, "正在看台面…",
                              self._color(image, ACCENT), scale=0.84)
                self._draw_text(c, image, right_x + 12, top + 52,
                                "把食材放到镜头中央，\n换角度或换食材会自动更新。",
                                MUTED, scale=0.66, max_chars=body_chars,
                                max_lines=body_lines, line_h=26)
            elif self.upload_waiting:
                c.draw_string(right_x + 12, top + 12, "等手机补图",
                              self._color(image, ACCENT), scale=0.84)
                self._draw_text(c, image, right_x + 12, top + 52,
                                "手机拍冰箱/橱柜上传后，\n回来点「收补图」。",
                                FG, scale=0.66, max_chars=body_chars,
                                max_lines=body_lines, line_h=26)
            elif self.recipe_message:
                c.draw_string(right_x + 12, top + 12, "今天吃什么？",
                              self._color(image, ACCENT), scale=0.84)
                self._draw_text(c, image, right_x + 12, top + 52,
                                friendly_recipe_text(self.recipe_message),
                                FG, scale=0.66, max_chars=body_chars,
                                max_lines=body_lines, line_h=26)
            elif self.ingredients:
                c.draw_string(right_x + 12, top + 12, "今天吃什么？",
                              self._color(image, ACCENT), scale=0.84)
                self._draw_text(c, image, right_x + 12, top + 52,
                                "暂时凑不出菜。\n点「改食材」核对，\n或手机补图 / 随口说补全。",
                                FG, scale=0.66, max_chars=body_chars,
                                max_lines=body_lines, line_h=26)
            else:
                c.draw_string(right_x + 12, top + 12, "还没看到食材",
                              self._color(image, ACCENT), scale=0.84)
                self._draw_text(c, image, right_x + 12, top + 52,
                                "把食材放到镜头下，自动识别。\n识别后先由你核对，\n再点「确认看推荐」。\n做完说「开饭」记饮食。\n没认出：靠近/换角度，\n或手机补图。",
                                FG, scale=0.66, max_chars=body_chars,
                                max_lines=body_lines, line_h=26)
                if self.camera_message:
                    self._draw_text(c, image, right_x + 12, content_bottom - 22,
                                    friendly_status(self.camera_message), MUTED,
                                    scale=0.58, max_chars=16, max_lines=1)

    def snapshot(self, path: str | Path) -> bool:
        """把当前离屏 canvas 存成图片（验证/调试用）。"""
        if self._canvas is None:
            self._ensure()
        try:
            if hasattr(self._canvas, "save"):
                self._canvas.save(str(path))
                return True
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 截图失败：{type(e).__name__}: {e}", file=__import__("sys").stderr)
        return False


# ---------------------------------------------------------------- 交互主循环
class _RoundCapture:
    """每轮只实拍一张（相机预热一次），同轮多目标复用同一证据帧。"""

    def __init__(self, inner: Callable[[dict], str]):
        self.inner = inner
        self.frame: str | None = None

    def next_round(self) -> None:
        self.frame = None

    def __call__(self, target) -> str:
        if self.frame is None:
            self.frame = self.inner(target)
        return self.frame


def _voice_callout_for_mode(fn: Callable, msg: str, mode: str | None = None):
    """调用播报 sink；支持音色模式的 sink 显式传 mode，旧测试桩保持单参。"""
    if mode is not None and getattr(fn, "accepts_mode", False):
        return fn(msg, mode=mode)
    return fn(msg)


def _pin_voice_mode(fn: Callable, mode: str) -> Callable:
    """把播报 sink 固定为某模式音色（如巡检后台告警永远男声，不随页面漂移）。"""
    if not callable(fn) or not getattr(fn, "accepts_mode", False):
        return fn

    def pinned(msg: str):
        return fn(msg, mode=mode)

    return pinned


def _callable_takes_mode(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "mode" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def build_sinks(ui: KitchenUI, *, push: bool = True, voice: bool = True,
                log_fn: Callable[[str], None] | None = None):
    from . import voice_profiles
    if log_fn is None:
        # 板端 nohup/重定向到文件时也要即时看到 <voice_callout>，便于核对是否真的走 TTS
        log_fn = lambda msg: print(msg, flush=True)  # noqa: E731
    voc = board.make_voice_sink() if voice else None

    def voice_callout(msg: str, *, mode: str | None = None) -> bool:
        resolved = voice_profiles.normalize_voice_mode(
            mode if mode is not None else getattr(ui, "page", "patrol"))
        text = friendly_spoken_text(msg)
        log_fn(f"<voice_callout> {text}")
        if voc is None:
            return True
        profile = voice_profiles.voice_profile(resolved)
        log_fn(f"<voice_profile> {profile.mode} · {profile.id} · {profile.label}")
        if isinstance(voc, board.VoiceSink) or _callable_takes_mode(voc):
            return bool(voc(text, mode=resolved))
        return bool(voc(text))

    voice_callout.accepts_mode = True  # type: ignore[attr-defined]

    sinks: dict[str, Callable[[str], object]] = {
        "screen_alert": ui.alert_sink,
        "manual_confirm": ui.alert_sink,
        "log_only": lambda msg: log_fn(f"<log_only> {msg}"),
        "voice_callout": voice_callout,
    }
    if push:
        sinks["push"] = board.make_push_sink(kind="patrol")
        sinks["cook_push"] = board.make_push_sink(kind="cook")
    return sinks


def _append_ui_event(path: str | None, event: str, /, **props) -> None:
    """CRO 埋点：本地 JSONL（跨进程锁 + 整行 fsync，坏日志自愈见 log_health）。"""
    if path:
        rec = {"ts": round(time.time(), 3), **props, "event": event}
        try:
            log_health.append_jsonl(path, rec, chain=False, fsync=True)
        except Exception:  # noqa: BLE001 — 埋点失败不阻断 UI
            pass
    # QA 全链路时间线：把语义事件（分支流/模式切换/页面事件）镜像进 qa_trace.jsonl
    try:
        qa_trace.mirror_ui_event(event, props)
    except Exception:  # noqa: BLE001 — 追踪失败不阻断 UI
        pass


def notify_cook_reminders(cook, due_timers, push_fn, *, ui_log: str | None = None,
                           async_send: bool = True,
                           image_path: str | None = None) -> bool:
    """把做菜步骤计时/独立提醒到点经飞书等推送通道发出（不阻塞 UI 主循环）。

    - 只负责推送：语音/屏幕/审计仍由主循环既有路径处理；
    - 推送内容含菜品与到点说明，可附当前台面实时帧（压缩小图）；成功/失败都写
      ui_events.cook_notify 留证；
    - async_send=True 时在 daemon 线程发送（HTTP 超时 5s 不能卡屏幕触摸）；
      测试或脚本可传 False 同步取结果。
    """
    if not callable(push_fn):
        return False
    rows = [t for t in (due_timers or []) if isinstance(t, dict)]
    if not rows:
        return False
    try:
        dish = cooking.dish_name(getattr(cook, "dish", None) or {})
    except Exception:  # noqa: BLE001 — 提醒推送不能因菜谱脏数据失败
        dish = ""
    content = notifier.cook_reminder_content(dish, rows)
    if not content:
        return False
    meta = {
        "count": len(rows),
        "fired": [t.get("at") for t in rows if t.get("kind") != "alarm"],
        "alarms": [t.get("id") for t in rows if t.get("kind") == "alarm"],
    }

    def _send() -> bool:
        ok = False
        try:
            send_with_image = getattr(push_fn, "send_with_image", None)
            if callable(send_with_image):
                ok = bool(send_with_image(content, image_path=image_path))
            else:
                ok = bool(push_fn(content))
        except Exception as e:  # noqa: BLE001 — 推送失败不影响已发生的语音/屏幕提醒
            print(f"[kitchen] 做菜提醒推送失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)
            ok = False
        _append_ui_event(ui_log, "cook_notify", ok=ok, **meta)
        return ok

    if not async_send:
        return _send()
    threading.Thread(target=_send, name="cook-notify", daemon=True).start()
    return True


def _qa_screen_snapshot(ui: "KitchenUI") -> dict:
    """提取一帧可复核的 UI 语义屏态（qa_trace ui.screen 用，不依赖 maix 画布）。"""
    now = time.time()
    try:
        buttons = sorted(ui.button_rects().keys())
    except Exception:  # noqa: BLE001
        buttons = []
    try:
        pool = list(ui.pool.active_names())
    except Exception:  # noqa: BLE001
        pool = []
    try:
        dishes = [str(d.get("name", "")) for d in (ui.dishes or [])
                  if isinstance(d, dict)]
    except Exception:  # noqa: BLE001
        dishes = []
    cook = getattr(ui, "cook", None)
    notice = ""
    try:
        if ui.notice and now <= float(getattr(ui, "notice_until", 0) or 0):
            notice = friendly_notice(ui.notice)
    except Exception:  # noqa: BLE001
        pass
    return {
        "page": str(getattr(ui, "page", "") or ""),
        "mode": str(getattr(ui, "mode", "") or ""),
        "power": str(getattr(ui, "power_state", "") or ""),
        "status": friendly_status(getattr(ui, "status", "") or ""),
        "recipe_status": friendly_status(
            getattr(ui, "recipe_status", "") or "",
            fallback="这一步暂时没成功，请再试一次。"),
        "voice_state": str(getattr(ui, "voice_state", "") or ""),
        "voice_prompt": friendly_status(getattr(ui, "voice_prompt", "") or ""),
        "omni_state": str(getattr(ui, "omni_state", "") or ""),
        "voice_mode": bool(getattr(ui, "omni_state", "")),
        "omni_status": friendly_omni_status(
            getattr(ui, "omni_status", "") or ""),
        "omni_reply": str(getattr(ui, "omni_reply", "") or "")[:300],
        "omni_question": str(getattr(ui, "omni_question", "") or "")[:80],
        "omni_return_to": str(getattr(ui, "omni_return_page", "") or ""),
        "omni_hints": list(getattr(ui, "omni_hints", None) or [])[:4],
        "first_use_visible": bool(getattr(ui, "first_use_visible", False)),
        "voice_history": len(getattr(ui, "voice_history", None) or []),
        "pool_confirm": bool(getattr(ui, "pool_confirm", False)),
        "pool": pool,
        "dishes": dishes[:8],
        "dish_idx": int(getattr(ui, "dish_idx", 0) or 0),
        "cook_name": str((getattr(cook, "dish", {}) or {}).get("name", "")
                         if isinstance(getattr(cook, "dish", None), dict)
                         else getattr(cook, "name", "") or "") if cook else "",
        "cook_idx": int(getattr(ui, "cook_idx", 0) or 0),
        "cook_step": str(getattr(ui, "cook_step", "") or "")[:200],
        "cook_total": int(getattr(ui, "cook_total", 0) or 0),
        "alert": (friendly_patrol_alert(ui.alert)[:200]
                  if getattr(ui, "alert", "") else ""),
        "notice": notice,
        "buttons": buttons,
    }


def run_ui_loop(ui: KitchenUI, capture_fn, analyze_fn, *,
                targets: list[dict] | None = None,
                log_path: str | None = None,
                state: KitchenState | None = None,
                mode: str = "home",
                interval: float = 20.0,
                rounds: int = 0,
                sinks: dict | None = None,
                on_state: Callable[[KitchenState], None] | None = None,
                need_exit: Callable[[], bool] | None = None,
                snapshot_path: str | None = None,
                resume_path: str | None = None,
                pantry_path: str | None = None,
                recognize_fn: Callable[[str], dict] | None = None,
                recommend_fn: Callable[[list], dict] | None = None,
                request_upload_fn: Callable[[str, list], object] | None = None,
                collect_upload_fn: Callable[[list], dict] | None = None,
                listen_fn: Callable[..., object] | None = None,
                live_interval: float = 0.0,
                live_frame_fn: Callable[[], str] | None = None,
                frame_diff_threshold: float = 8.0,
                voice_queue: "queue.Queue | None" = None,
                watch_pause_fn: Callable[[], None] | None = None,
                watch_resume_fn: Callable[[], None] | None = None,
                local_probe_fn: Callable[[str], dict] | None = None,
                prefilter=None,
                omni_available: bool | None = None,
                omni_start_fn: Callable[[dict], dict] | None = None,
                omni_stop_fn: Callable[[], None] | None = None,
                omni_user_asr_fn: Callable[[bytes], str] | None = None,
                omni_auto_return_sec: float = 0.0,
                voice_mode_button: bool = False,
                first_use_guide: bool = False,
                idle_dim_sec: float = 0.0,
                idle_sleep_sec: float = 0.0,
                household_power: bool = True,
                idle_sleep_audio: bool = False,
                sleep_patrol_sec: float = 0.0,
                night_patrol_sec: float = 0.0,
                dark_patrol_sec: float = 0.0,
                night_start: str = patrol_cadence.DEFAULT_NIGHT_START,
                night_end: str = patrol_cadence.DEFAULT_NIGHT_END,
                dark_luma_threshold: float = patrol_cadence.DEFAULT_DARK_LUMA_THRESHOLD,
                eco_preview_fn: Callable[[bool], None] | None = None,
                diet_path: str | None = None,
                experience_path: str | None = None,
                visual_verify_fn: Callable[[str, dict], dict] | None = None,
                visual_risk_verify_fn: Callable[[str, dict], dict] | None = None,
                visual_verify_async: bool = True,
                step_verify_min_interval: float = 45.0,
                harness_enabled: bool = True,
                background_patrol: bool = True) -> dict:
    """前台交互主循环（巡检页 + 烹饪页；统一食材池 + 用户确认 + 按压反馈）。

    烹饪页统一食材池闭环（本轮新增，替代旧的「扫完直接推荐 + 弱盘点询问态」）：
    - live_interval > 0：烹饪页按间隔抓帧刷新「实时台面」；画面内容变化（换角度/
      换食材）时在后台线程调 recognize_fn 识别并并入食材池（来源 camera）；
      确认推荐后/做菜中不再自动改池，避免推荐或步骤被台面变化打断；
    - request_upload_fn(reason, dishes) / collect_upload_fn(active_ingredients)：
      点「手机补图」先发请求，按钮变「收补图」；再点收件箱新图识别，并入来源 phone；
      collect 返回 {ingredients, recognized, added, sources, failed}；
    - listen_fn(on_tick=...) -> str | {"text": ...}：点「随口说 / 语音」同步录音/识别
      （板端接 SenseVoice；dev 可注入 fake）；先判 classify_mode_command 切页，
      不是模式口令时在烹饪页 parse_spoken_ingredients 并入来源 voice；
    - voice_queue：板端常驻语音监听线程把识别文本投队列；主循环逐条消费。
      巡检页只处理模式口令（巡检是 only-output，闲聊只记 voice_heard 不执行/不发声）；
      烹饪页处理模式口令 + 口述食材并入池 + 做菜口令（下一步/重复/换第N步/做到哪了），
      并在烹饪模式下用 voice_callout 播报回答/步骤（输入输出双向）；每次切页写
      voice_mode_switch + page_view(source=voice) 到 ui_events.jsonl；
    - 食材池非空即进入确认页（点 chip 可去掉/恢复），用户点「确认看推荐」才调
      recommend_fn；推荐后「改食材」可回确认页调整。
    所有来源按标准名去重、保留来源；事件写 log_path 同目录 ui_events.jsonl。
    """
    targets = list(targets or KITCHEN_TARGETS)
    state = state or KitchenState(mode=mode)
    state.mode = mode
    ui.mode = mode
    sinks = sinks if sinks is not None else build_sinks(ui)
    # MiniCPM-o 实时问答：可选通道（不接管巡检/步骤状态机）
    ui.omni_available = (bool(omni_available) if omni_available is not None
                         else bool(callable(omni_start_fn)))
    omni_events: queue.Queue = queue.Queue()
    omni_session: dict = {"id": None, "trigger": "", "return_page": "patrol",
                          "started_at": 0.0, "last_activity": 0.0,
                          "turn_seq": 0, "turn_done": False, "question": ""}
    pending_omni_wake: dict = {"active": False, "until": 0.0, "wake": "",
                               "source": "", "text": ""}
    handoff_req: dict = {"app": None}
    cap = _RoundCapture(capture_fn)
    need_exit = need_exit or (lambda: False)
    last_report: dict = {}
    last_reported_risk: dict = {"value": None}
    done = 0
    next_due = 0.0
    manual_patrol_pending = False
    next_live = 0.0
    next_omni_render = 0.0
    ui_log = str(Path(log_path).with_name("ui_events.jsonl")) if log_path else None
    # 三种模式：顶栏「语音」在板端可直接进入语音模式；问完自动回原主模式。
    ui.voice_mode_button = bool(voice_mode_button)
    ui.omni_auto_return_sec = max(0.0, float(omni_auto_return_sec or 0.0))
    if ui.page in ("patrol", "recipe"):
        ui.last_main_page = ui.page
    first_use_marker = (Path(log_path).with_name("first_use_seen.json")
                        if log_path else None)
    first_use_state = {"shown_at": 0.0}

    def _mark_first_use_seen(source: str = "touch") -> None:
        """记下首用三模式引导已看过（持久化到数据目录，只弹一次）。"""
        try:
            was_visible = bool(getattr(ui, "first_use_visible", False))
            ui.first_use_visible = False
            if not was_visible:
                return
            if first_use_marker is not None:
                tmp_m = first_use_marker.with_suffix(".tmp")
                tmp_m.write_text(json.dumps({"seen_at": round(time.time(), 1),
                                             "source": source}),
                                 encoding="utf-8")
                os.replace(tmp_m, first_use_marker)
            _append_ui_event(ui_log, "first_use_guide_dismissed", source=source)
        except Exception:  # noqa: BLE001 — 引导标记失败不拦主循环
            pass

    if first_use_guide and first_use_marker is not None and ui.omni_available:
        # 三模式首用引导：每台设备只弹一次（旧设备升级后也会看到一次），
        # 之后靠顶栏「语音」常驻入口；KITCHEN_FIRST_USE=1 可强制重看。
        force_guide = os.environ.get("KITCHEN_FIRST_USE", "").strip() == "1"
        if force_guide or not first_use_marker.exists():
            ui.first_use_visible = True
            first_use_state["shown_at"] = time.time()
            _append_ui_event(ui_log, "first_use_guide_shown",
                             modes=[MODE_PATROL, MODE_COOKING, MODE_VOICE])
    # 管理台「硬件状态与参数」保存到 log 同目录 household.json：运行中每 ~1s 看一次
    # mtime/size，变了就热更新状态机安全阈值与闲时省电（音色由 voice_profiles 在
    # 每次 TTS 直接读同一份文件）。CLI/env 显式指定省电参数时不覆盖省电。
    _hh_watch = {
        "dir": Path(log_path).resolve().parent if log_path else None,
        "sig": None,
        "next": 0.0,
    }

    def _hh_file_sig():
        d = _hh_watch["dir"]
        if d is None:
            return None
        try:
            st = (d / household_presets.HOUSEHOLD_FILE).stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    _hh_watch["sig"] = _hh_file_sig()

    def _maybe_reload_household() -> bool:
        d = _hh_watch["dir"]
        if d is None:
            return False
        now_m = time.monotonic()
        if now_m < _hh_watch["next"]:
            return False
        _hh_watch["next"] = now_m + 1.0
        sig = _hh_file_sig()
        gone = sig is None
        if gone:
            # 文件被删除（例如管理台恢复上一套到「无预设」）：之前有预设才回落默认参数；
            # 启动时本来就没有 household.json 的情况不重复处理。
            had_file = _hh_watch["sig"] is not None
            _hh_watch["sig"] = None
            if not had_file:
                return False
        else:
            if sig == _hh_watch["sig"]:
                return False
            _hh_watch["sig"] = sig
            if household_presets.load_active(d) is None:
                return False
        try:
            cfg = household_presets.runtime_settings(d)
            s = cfg["safety"]
            state_mod.apply_runtime_limits(
                stove_hot_threshold=s["stove_hot_threshold"],
                person_grace_sec=s["person_grace_sec"],
                away_return_grace_sec=s["away_return_grace_sec"],
                ack_sec=s["ack_sec"],
            )
            p = cfg["power"]
            if household_power:
                power_policy.reconfigure(
                    dim_after=float(p["idle_dim_sec"]),
                    sleep_after=float(p["idle_sleep_sec"]),
                )
            _hv = cfg.get("voice") or {}
            _append_ui_event(
                ui_log, "household_reloaded",
                preset=cfg.get("preset_id") or "",
                label=cfg.get("label") or ("默认参数" if gone else ""),
                stove_hot_threshold=s["stove_hot_threshold"],
                person_grace_sec=s["person_grace_sec"],
                away_return_grace_sec=s["away_return_grace_sec"],
                ack_sec=s["ack_sec"],
                idle_dim_sec=(float(p["idle_dim_sec"]) if household_power else None),
                idle_sleep_sec=(float(p["idle_sleep_sec"]) if household_power else None),
                voice_patrol=str((_hv.get("patrol") or {}).get("label") or ""),
                voice_recipe=str((_hv.get("recipe") or {}).get("label") or ""),
            )
            return True
        except Exception as e:  # noqa: BLE001 — 热更新失败不能打崩主循环，保留旧阈值
            _append_ui_event(ui_log, "household_reload_failed",
                             error=type(e).__name__)
            return False

    # QA 全链路追踪：只在 qa/prod（或显式 KITCHEN_QA_TRACE=1）写 qa_trace.jsonl。
    _qa_trace = qa_trace.for_log(log_path)
    qa_trace.set_current(_qa_trace)
    if _qa_trace is not None:
        _qa_orig_render = ui.render
        _qa_last_screen = {"fp": None}

        def _qa_traced_render():
            _qa_orig_render()
            try:
                snap = _qa_screen_snapshot(ui)
                fp = json.dumps(snap, ensure_ascii=False, sort_keys=True)
                if fp != _qa_last_screen["fp"]:
                    _qa_last_screen["fp"] = fp
                    _qa_trace.emit("ui.screen", **snap)
            except Exception:  # noqa: BLE001 — 追踪不能阻断渲染
                pass

        ui.render = _qa_traced_render
        try:
            _qa_trace.emit("run.start", profile=settings.profile(),
                           log_path=str(log_path), pid=os.getpid())
        except Exception:  # noqa: BLE001
            pass
    # 闲时省电：active -> dim -> sleep；默认 0 关闭（板端入口显式传 30/90s）。
    power_policy = IdlePowerPolicy(dim_after=idle_dim_sec, sleep_after=idle_sleep_sec)
    power_state = "active"
    # 手动熄屏（顶部 USER/OK 硬件键）：与闲时省电区分开，熄屏后不因 idle 计时结束
    # 被自动唤醒，直到再按一次键 / 触摸 / 语音唤醒 / 告警等显式用户活动。
    manual_sleep = False
    hw_key_pending = {"presses": 0, "last_ts": 0.0}
    hw_key_obj = None

    def _on_hw_key(_key_id) -> None:
        hw_key_pending["presses"] += 1

    if os.environ.get("KITCHEN_HW_KEY", "1") != "0":
        hw_key_obj = hw_key_mod.install_hw_key_listener(_on_hw_key)
        if hw_key_obj is not None:
            _append_ui_event(ui_log, "hw_key_bound", action="screen_toggle")
    power_stats = {"dim": 0, "sleep": 0, "wake": 0, "max_wake_ms": 0}
    ambient_last = {"ts": 0.0, "sig": None, "brightness": None, "file_key": None}
    cadence_last = {"tier": None, "interval": None}
    # 复盘审计：与 events.jsonl 同目录的 audit.jsonl（照片归档到 audit_photos/）
    audit = None
    if log_path:
        audit = audit_mod.AuditLog(Path(log_path).with_name("audit.jsonl"))
        ui.set_audit_store(audit.path)
    elif getattr(ui, "audit_path", None):
        audit = audit_mod.AuditLog(ui.audit_path)
    exit_armed_until = 0.0
    # SOTA 交互账本：统一记住设备刚说过的话（做菜/模式/巡检/omni），供「刚才说什么」复述
    ledger = interaction.DialogueLedger()
    ui.dialogue_ledger = ledger
    if getattr(ui, "preferences", None) is None:
        ui.preferences = interaction.PreferenceMemory(
            normalizer=cooking.normalize_ingredient)
    # 共享家里的食材本（管理台 editor 同一份 data/pantry.json）：启动载入上次食材；
    # 手机补图/口述/相机对池的增删也写回同一文件，管理台与下一轮烹饪复用。
    pantry_file = (str(pantry_path) if pantry_path
                   else (str(Path(log_path).with_name(pantry_store.DEFAULT_FILENAME))
                         if log_path else None))
    ui.bind_pantry(pantry_file)
    if pantry_file and not ui.pool.all_names():
        _pantry_items = pantry_store.load_items(pantry_file)
        if _pantry_items:
            ui.sync_from_pantry_items(_pantry_items, replace=True)
            ui.pool_confirm = True
            ui.recipe_confirmed = False
            ui.pool_page = 0
            ui.recipe_status = (f"已载入家里食材本 {len(ui.ingredients)} 样"
                                " · 核对后点「确认看推荐」")
            _append_ui_event(ui_log, "pantry_loaded",
                             count=len(ui.ingredients), source="startup")
    # SOTA 第六轮：启动加载上一次落盘的偏好与未完做菜快照；只形成「续做提议」，
    # 绝不自动开做/自动恢复计时（断电期间锅还在不在、火关没关，必须用户确认）。
    resume_file = (str(resume_path) if resume_path
                   else (str(Path(log_path).with_name(continuity.DEFAULT_FILENAME))
                         if log_path else None))
    _loaded_resume = continuity.load_resume(resume_file) if resume_file else None
    if _loaded_resume is not None:
        ui.preferences.restore(_loaded_resume.get("preferences"))
        if _loaded_resume.get("cook"):
            ui.resume_offer = _loaded_resume
            ui.recipe_status = continuity.resume_status_line(_loaded_resume)
        _offer_dish = ((_loaded_resume.get("cook") or {}).get("dishes") or [{}])
        _offer_idx = (_loaded_resume.get("cook") or {}).get("dish_idx", 0)
        try:
            _offer_dish = _offer_dish[int(_offer_idx)]
        except Exception:  # noqa: BLE001
            _offer_dish = _offer_dish[0] if _offer_dish else {}
        _loaded_age = continuity.resume_age(_loaded_resume)
        _append_ui_event(
            ui_log, "resume_loaded",
            has_cook=bool(_loaded_resume.get("cook")),
            dish=str((_offer_dish or {}).get("name", "")),
            idx=((_loaded_resume.get("cook") or {}).get("snapshot") or {}).get("idx", 0),
            total=len((_offer_dish or {}).get("steps") or []),
            preferences=(len((_loaded_resume.get("preferences") or {}).get("tags") or [])
                         + len((_loaded_resume.get("preferences") or {}).get("ingredients") or [])),
            stale=bool(_loaded_age.get("stale")),
            age_bucket=_loaded_age.get("bucket", "unknown"))
    elif resume_file and os.path.isfile(resume_file):
        _append_ui_event(ui_log, "resume_load_failed", source="startup")
    def _sync_pantry_from_file(source_tag: str = "tab") -> bool:
        """进入/切回烹饪页时把管理台或其它进程写入的最新食材本同步进内存池。

        仅在「未推荐、未做菜、未确认」的新一轮核对态替换；正在做菜/已出推荐时
        不动当前会话，避免把用户眼前步骤打断。文件不存在时不覆盖测试/内存态。
        """
        if not pantry_file or ui.cook is not None or ui.dishes or ui.recipe_confirmed:
            return False
        if not os.path.isfile(pantry_file):
            return False
        items = pantry_store.load_items(pantry_file)
        before = [(x.get("name"), tuple(x.get("sources") or []), bool(x.get("excluded")))
                  for x in ui.pool.snapshot().get("items", [])]
        ui.sync_from_pantry_items(items, replace=True)
        after = [(x.get("name"), tuple(x.get("sources") or []), bool(x.get("excluded")))
                 for x in ui.pool.snapshot().get("items", [])]
        ui.pool_confirm = bool(ui.pool.all_names())
        ui.recipe_confirmed = False
        ui.pool_page = 0
        if after and ui.page == "recipe" and not ui.dishes and ui.cook is None:
            ui.recipe_status = (f"已同步家里食材本 {len(ui.ingredients)} 样"
                                " · 核对后点「确认看推荐」")
        elif not after and before:
            ui.recipe_status = "家里食材本已空——放食材到镜头下、手机补图或随口说"
        if after != before:
            _append_ui_event(ui_log, "pantry_synced", source=source_tag,
                             count=len(ui.ingredients), before=len(before))
            return True
        return False

    # 饮食记忆：与 events/audit 同目录的 diet_log.jsonl + diet_profile.json；
    # 只加载汇总用于 UI，不自动记任何餐（只有用户明确「开饭/记一下」才入账）。
    diet_file = (str(diet_path) if diet_path
                 else (str(Path(log_path).with_name(diet_memory.DEFAULT_LOG_NAME))
                       if log_path else None))
    diet_store = diet_memory.DietMemory(diet_file)
    diet_ctrl = diet_dialogue.DietDialogue(diet_store)
    diet_day = {"date": diet_store.today()}
    try:
        _diet_health = diet_store.verify()
        _diet_ok = bool(_diet_health.get("ok"))
        ui.diet_summary = diet_store.summary() if _diet_ok else None
        ui.diet_updated_at = time.time()
        _append_ui_event(
            ui_log, "diet_loaded",
            chain_ok=_diet_ok,
            entries=int((_diet_health or {}).get("count", 0) or 0),
            meals_today=int((ui.diet_summary or {}).get("meals", 0) or 0),
            members=len((ui.diet_summary or {}).get("members", []) or []),
            has_file=bool(diet_file and os.path.isfile(diet_file)))
        if not _diet_ok:
            _append_ui_event(ui_log, "diet_load_failed", source="startup",
                             reason=str(_diet_health.get("reason", "chain") or "chain")[:80])
    except Exception:  # noqa: BLE001 — 饮食记忆坏文件不阻断主 UI
        ui.diet_summary = None
        _append_ui_event(ui_log, "diet_load_failed", source="startup",
                         reason="exception")
    # 经验记忆：append-only 摘要（读 diet_log + audit + preferences；不存照片/音频）。
    # 坏链拒读拒写；清空只清经验摘要，不动饮食记录/家庭档案/审计。
    experience_file = (str(experience_path) if experience_path
                       else (str(Path(log_path).with_name(
                           experience_memory.DEFAULT_LOG_NAME)) if log_path else None))
    experience_store = experience_memory.ExperienceMemory(
        experience_file, diet_path=diet_file,
        audit_path=(str(audit.path) if audit is not None else None),
        ui_events_path=ui_log)
    diet_ctrl = diet_dialogue.DietDialogue(diet_store, experience=experience_store)
    ui.experience_summary = None
    try:
        _exp_health = experience_store.verify()
        if _exp_health.get("ok"):
            _prefs_snapshot = (ui.preferences.filters()
                               if getattr(ui, "preferences", None) is not None else None)
            ui.experience_summary = experience_store.refresh(
                preferences=_prefs_snapshot)
        _append_ui_event(
            ui_log, "experience_loaded", chain_ok=bool(_exp_health.get("ok")),
            snapshots=int((_exp_health or {}).get("count", 0) or 0),
            stored=bool((ui.experience_summary or {}).get("stored")))
        if not _exp_health.get("ok"):
            _append_ui_event(ui_log, "experience_load_failed", source="startup",
                             reason=str(_exp_health.get("reason") or "chain")[:80])
    except Exception as e:  # noqa: BLE001 — 坏链/坏文件拒读旧经验，不阻断主 UI
        ui.experience_summary = None
        _append_ui_event(ui_log, "experience_load_failed", source="startup",
                         reason=type(e).__name__)
    # 菜谱语音输出（two-way）：走 build_sinks 注入的 voice_callout；单独线程串行播报，
    # 不阻塞主循环（否则 TTS 合成/播放会冻结实时预览和触摸响应）。
    _voice_sink = (sinks or {}).get("voice_callout")
    voice_callout = _voice_sink if callable(_voice_sink) else None
    voice_out_q: queue.Queue = queue.Queue()
    voice_out_thread: threading.Thread | None = None
    voice_playing = {"active": False}
    voice_play_lock = threading.Lock()
    recent_tts_items: list[tuple[float, str]] = []

    def _norm_echo_text(text: str) -> str:
        return "".join(ch for ch in str(text or "").lower()
                       if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    def _record_tts_text(text: str) -> None:
        """记下刚要念的文本，供常驻队列在播放窗内识别板子自己的回声。"""
        t = _norm_echo_text(text)
        if not t:
            return
        now = time.time()
        recent_tts_items.append((now, t))
        while recent_tts_items and now - recent_tts_items[0][0] > 8.0:
            recent_tts_items.pop(0)

    def _is_tts_echo(text: str) -> bool:
        """常驻 ASR 文本是否像最近 6s 内 TTS 的回声/截断碎片。

        只用于播放期间/尾音窗的丢弃判断，不拦「下一步 / 重复」这类真实短命令。
        """
        t = _norm_echo_text(text)
        if len(t) < 2:
            return False
        now = time.time()
        recent = [r for ts, r in recent_tts_items if now - ts <= 6.0]
        if not recent:
            return False
        if any(h in t for h in ("提醒", "告警", "我就在", "灶台", "水槽", "好嘞",
                                "已切到", "已回到", "有情况", "盯着")):
            return True
        for r in recent:
            if not r:
                continue
            if t in r or r in t:
                return True
            if len(t) >= 4 and any(t[i:i + 4] in r for i in range(len(t) - 3)):
                return True
        # 「巡检醒」这类 2~4 字碎片：仅当刚念过含「巡检」的应答时才算回声；
        # 明确口令（巡检 / 巡检模式 / 开始巡检）放行，避免误吞用户命令。
        if (len(t) <= 4 and "巡检" in t
                and t not in ("巡检", "巡检模式", "开始巡检", "回到巡检", "回到巡检模式")
                and any("巡检" in r for r in recent)):
            return True
        return False

    def _run_guarded_voice_play(fn, *args):
        """串行化所有 TTS 播放（菜谱队列 + 后台巡检告警）并在播放前暂停常驻监听。

        之前只有菜谱语音队列会 pause/resume，巡检后台告警直接调语音 sink：板子念
        「巡检提醒：药品瓶」会被自己的常驻麦听到 → 常驻 ASR 把「巡检提醒…」当成
        模式口令 → 又念一遍「我就在巡检模式呢…」，现场听起来就是两个不同的男声。
        统一收口：播放前 pause、播放期间/尾音窗丢弃常驻队列里的回声文本、播完留
        0.35s 尾音再 resume。
        """
        with voice_play_lock:
            if callable(watch_pause_fn):
                try:
                    watch_pause_fn()
                except Exception:
                    pass
            voice_playing["active"] = True
            try:
                return fn(*args)
            finally:
                # 实际播放一结束就放开 active；随后 0.35s 只是等扬声器尾音衰减，
                # 期间常驻监听仍处于 pause，不会把尾音录进来，也不应误吞用户在
                # 播报尾声紧接着说的真实短命令（如下一步/菜名）。
                voice_playing["active"] = False
                time.sleep(0.35)
                if callable(watch_resume_fn):
                    try:
                        watch_resume_fn()
                    except Exception:
                        pass

    if voice_callout is not None:
        def _voice_out_loop() -> None:
            while True:
                item = voice_out_q.get()
                if item is None:
                    return
                if isinstance(item, tuple):
                    if len(item) >= 3:
                        msg, mode, _enq_ts = item[0], item[1], item[2]
                    else:
                        msg, mode = item[0], (item[1] if len(item) > 1 else None)
                        _enq_ts = None
                else:
                    msg, mode, _enq_ts = item, None, None
                _record_tts_text(msg)
                _v_start = time.time()
                _v_emit = getattr(_qa_trace, "emit", None)
                if callable(_v_emit):
                    try:
                        _v_emit("voice.out.start", text=str(msg), mode=mode,
                                queue_wait=round(max(0.0, _v_start - _enq_ts), 3)
                                if _enq_ts else None,
                                page=str(getattr(ui, "page", "") or ""))
                    except Exception:  # noqa: BLE001
                        pass
                _v_ok = None
                try:
                    _v_ok = _run_guarded_voice_play(
                        _voice_callout_for_mode, voice_callout, msg, mode)
                except Exception as e:  # noqa: BLE001 — 播报失败不中断 UI/对讲
                    print(f"[kitchen] 语音播报失败：{type(e).__name__}: {e}",
                          file=__import__("sys").stderr)
                finally:
                    if callable(_v_emit):
                        try:
                            _v_emit("voice.out.end", text=str(msg), mode=mode,
                                    ok=bool(_v_ok), duration=round(time.time() - _v_start, 3),
                                    page=str(getattr(ui, "page", "") or ""))
                        except Exception:  # noqa: BLE001
                            pass
        voice_out_thread = threading.Thread(target=_voice_out_loop,
                                            name="kitchen-voice-out", daemon=True)
        voice_out_thread.start()
    prev_voice_out = getattr(ui, "voice_out", None)

    def _flush_spoken_queue() -> int:
        """清空尚未播出的桌端 TTS 队列；返回丢弃条数（不碰用户 ASR 队列）。"""
        n = 0
        while True:
            try:
                voice_out_q.get_nowait()
                n += 1
            except Exception:  # noqa: BLE001 — 队列空
                break
        return n

    def _speak(msg: str, mode: str | None = None, *, record: bool = True) -> None:
        text = friendly_spoken_text(str(msg or "").strip())
        if not text:
            return
        # 在入队时捕获当前模式（切页/口令提示按目标模式选音色）；
        # 队列异步播报期间页面再变也不会串音色。
        resolved = mode if mode is not None else (
            "recipe" if getattr(ui, "page", "patrol") == "recipe" else "patrol")
        if record:
            ledger.remember(text, source="tts", mode=resolved)
        if callable(voice_callout):
            _enq = time.time()
            if _qa_trace is not None:
                try:
                    _qa_trace.emit("voice.out.enqueue", text=text, mode=resolved,
                                   page=str(getattr(ui, "page", "") or ""),
                                   queue_size=voice_out_q.qsize() + 1)
                except Exception:  # noqa: BLE001
                    pass
            voice_out_q.put((text, resolved, _enq))

    ui.voice_out = _speak
    deferred_patrol_voice: list[str] = []
    _gc_watch = {"ts": time.time()}

    def _flush_deferred_patrol_voice() -> None:
        """Omni/录音结束后补播后台巡检期间暂存的告警语音。"""
        if not deferred_patrol_voice or ui.omni_state or ui.voice_state:
            return
        pending = list(deferred_patrol_voice)
        deferred_patrol_voice.clear()
        for msg in pending:
            _speak(msg, mode="patrol")

    # P1 轻量关系索引：仅显式「类似的 / 食材替代」口令使用；普通换菜/初始推荐不变
    rel_index = relation_index.RelationIndex()
    ui.relation_index = rel_index

    def _activity(reason: str = "") -> None:
        power_policy.note_activity(reason=reason)

    def _set_power(new_state: str, reason: str, *, now: float | None = None) -> None:
        """执行电源状态切换（背光/预览帧率/语音监听）并写省电埋点。"""
        nonlocal power_state, next_live, next_due
        if new_state == power_state:
            return
        old_state = power_state
        t0 = time.time()
        if new_state == "dim":
            ui.dim_screen()
            if callable(eco_preview_fn):
                try:
                    eco_preview_fn(True)
                except Exception:
                    pass
            power_stats["dim"] += 1
            # 清掉旧的帧签名：首次环境采样只做新基线，避免「刚暗屏就因旧基线
            # 误判有人移动立刻点亮」造成暗屏/唤醒来回抖、像 UI 在重启。
            ambient_last["sig"] = None
            ambient_last["file_key"] = None
            _append_ui_event(
                ui_log, "power_dim",
                idle_s=round(power_policy.idle_sec(now or t0), 2),
                backlight=ui.backlight_current, eco=True)
        elif new_state == "sleep":
            ui.enter_sleep_screen()
            if callable(eco_preview_fn):
                try:
                    eco_preview_fn(True)
                except Exception:
                    pass
            audio_paused = False
            if idle_sleep_audio and callable(watch_pause_fn):
                try:
                    watch_pause_fn()
                    audio_paused = True
                except Exception:
                    pass
            power_stats["sleep"] += 1
            ambient_last["sig"] = None
            ambient_last["file_key"] = None
            _append_ui_event(
                ui_log, "power_sleep",
                idle_s=round(power_policy.idle_sec(now or t0), 2),
                backlight=ui.backlight_current, eco=True,
                audio_paused=audio_paused, asr_wake=not audio_paused)
            next_live = 0.0
        elif new_state == "active":
            ui.wake_screen()
            if old_state in ("dim", "sleep"):
                if callable(eco_preview_fn):
                    try:
                        eco_preview_fn(False)
                    except Exception:
                        pass
                if idle_sleep_audio and callable(watch_resume_fn):
                    try:
                        watch_resume_fn()
                    except Exception:
                        pass
                next_live = 0.0
                # 从降频/休眠唤醒：不要等夜间档位的长间隔，立刻按基准频率补一轮巡检。
                if interval > 0:
                    next_due = min(next_due, time.time() + max(0.0, float(interval)))
                wake_ms = int(round((time.time() - t0) * 1000))
                power_stats["wake"] += 1
                power_stats["max_wake_ms"] = max(power_stats["max_wake_ms"], wake_ms)
                _append_ui_event(
                    ui_log, "power_wake", reason=reason, from_state=old_state,
                    wake_ms=wake_ms, backlight=ui.backlight_current)
            ui.render()
        power_state = new_state

    def _patrol_delay(now_t: float | None = None) -> float:
        """按电源/夜间/暗光状态计算巡检间隔，并在档位切换时写埋点。"""
        t = time.time() if now_t is None else float(now_t)
        dec = patrol_cadence.evaluate_cadence(
            interval, now=t, power_state=power_state,
            brightness=ambient_last.get("brightness"),
            sleep_patrol_sec=sleep_patrol_sec,
            night_patrol_sec=night_patrol_sec,
            dark_patrol_sec=dark_patrol_sec,
            night_start=night_start, night_end=night_end,
            dark_luma_threshold=dark_luma_threshold)
        if cadence_last["tier"] != dec.tier or cadence_last["interval"] != dec.interval:
            cadence_last["tier"] = dec.tier
            cadence_last["interval"] = dec.interval
            _append_ui_event(
                ui_log, "patrol_cadence", tier=dec.tier,
                interval=round(dec.interval, 2), base=round(float(interval), 2),
                power=power_state, night=dec.night, dark=dec.dark,
                brightness=(round(dec.brightness, 1)
                            if dec.brightness is not None else None),
                threshold=dark_luma_threshold)
        return dec.interval

    # 夜间/休眠下的轻量环境采样：每 4s 看一次 16×16 签名（亮度 + 画面变化），
    # 只有明显变化（有人进厨房/开灯）才当作活动唤醒；不跑 VLM、不重开相机。
    def _sample_ambient() -> None:
        nonlocal next_due
        if power_state == "active":
            return
        if not (sleep_patrol_sec > 0 or night_patrol_sec > 0 or dark_patrol_sec > 0):
            return
        now_t = time.time()
        if now_t - float(ambient_last["ts"]) < 4.0:
            return
        ambient_last["ts"] = now_t
        try:
            frame = _live_grab()
            if not frame:
                return
            try:
                st = os.stat(frame)
                fkey = (str(frame), int(st.st_mtime_ns), int(st.st_size))
                if fkey == ambient_last.get("file_key"):
                    return
                ambient_last["file_key"] = fkey
            except OSError:
                pass
            sig = camera_mod.frame_signature(frame)
            lum = patrol_cadence.luma_from_signature(sig)
            prev_sig = ambient_last.get("sig")
            diff = (camera_mod.signature_diff(prev_sig, sig)
                    if prev_sig else None)
            ambient_last["sig"] = sig
            ambient_last["brightness"] = lum
            if diff is not None and diff >= 14.0:
                _append_ui_event(
                    ui_log, "ambient_motion_wake", diff=round(diff, 1),
                    brightness=(round(lum, 1) if lum is not None else None))
                _user_activity("motion")
                next_due = 0.0
        except Exception:  # noqa: BLE001 — 环境采样失败不能影响照明/巡检
            return

    def _user_activity(reason: str) -> None:
        nonlocal manual_sleep
        # 手动熄屏时环境画面变化不自动点亮；告警/语音/触摸/计时仍可唤醒。
        if manual_sleep and reason == "motion":
            return
        manual_sleep = False
        _activity(reason)
        if power_state != "active":
            _set_power("active", reason)

    def _power_block_reason() -> str:
        """只拦「正在进行的交互」；环境风险/告警不再永久阻止熄屏。

        持续风险（例如画面里一直有电线）由巡检后台继续盯着；告警/风险跃变
        会通过 `_user_activity()` 唤醒屏幕并重置空闲计时，用户长时间不看屏时
        允许按 idle 计时进入 dim/sleep，避免 20s 一轮的持续告警把屏锁死在
        active 全帧率渲染（2026-12-24 板端 load 6.5–7.9 的根因之一）。
        """
        if ui.omni_state:
            return "omni_active"
        if ui.voice_state:
            return "voice_active"
        if ui.recipe_busy:
            return "recipe_busy"
        if ui.cook is not None:
            return "cooking"
        if ui.camera_scanning:
            return "camera_scanning"
        if not voice_out_q.empty() or voice_playing["active"]:
            return "voice_out"
        if handoff_req["app"]:
            return "handoff"
        return ""

    def _audit_live_photo(include_patrol: bool = True) -> str | None:
        """当前可用于证据的照片：实时台面 > 菜谱帧（菜谱事件不拿旧巡检帧冒充）。"""
        candidates = [getattr(ui, "live_frame", None),
                      getattr(ui, "recipe_frame", None)]
        if include_patrol:
            candidates.append(getattr(ui, "frame_path", None))
        for candidate in candidates:
            try:
                if candidate and Path(str(candidate)).is_file():
                    return str(candidate)
            except OSError:
                pass
        return None

    def _audit_snapshot_photo() -> Path | None:
        """无相机帧时用当前界面快照兜底（临时文件，审计归档后删除）。"""
        try:
            tmp = (Path(tempfile.gettempdir())
                   / f"kitchen-audit-ui-{os.getpid()}-{time.time_ns()}.png")
            if ui.snapshot(tmp) and tmp.is_file():
                return tmp
        except Exception:  # noqa: BLE001 — 快照失败不阻断主流程
            pass
        return None

    def _record_audit(kind: str, action: str, *, title: str = "",
                      summary: str = "", photo=None, meta: dict | None = None,
                      recipe_photo: bool = False, ts: float | None = None,
                      capture_photo: bool = True):
        """写一条复盘审计（带照片时归档副本，避免实时帧被下一帧覆盖）。

        capture_photo=False 用于纯反馈/状态事件（不抓实拍、不存界面快照）。
        """
        if audit is None:
            return None
        tmp: Path | None = None
        target = photo
        if target is None and kind != "diet" and capture_photo:
            # 饮食记录是纯文本记忆：不自动附实时照片，避免把厨房画面存进饮食历史。
            target = _audit_live_photo(include_patrol=(kind == "patrol"))
            if target is None and recipe_photo:
                tmp = _audit_snapshot_photo()
                target = tmp
        try:
            rec = audit.record(kind, action, title=title, summary=summary,
                               photo=target, meta=meta, ts=ts)
        except Exception as e:  # noqa: BLE001 — 审计失败不能让 UI 崩
            print(f"[kitchen] 审计写入失败：{type(e).__name__}: {e}",
                  file=__import__("sys").stderr)
            return None
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        try:
            ui.reload_audit()
        except Exception:  # noqa: BLE001
            pass
        return rec

    def _should_diet_preempt_mode(text: str) -> bool:
        """窄饮食/经验口令优先于“烹饪模式”的宽匹配（避免「常吃什么」被切页吞掉）。

        - 「还能吃什么」有今日饮食记录时优先回答营养缺口；没记录时仍走原烹饪模式；
        - 经验查询/清空若被 classify_mode_command 误判成菜谱，也优先由饮食对话处理。
        """
        try:
            intent = diet_dialogue.classify_diet_intent(text)
            mode_target = classify_mode_command(text)
            if intent == "diet_gap":
                if mode_target != "recipe":
                    return False
                return bool(isinstance(ui.diet_summary, dict)
                            and int(ui.diet_summary.get("meals", 0) or 0) > 0)
            if intent in ("diet_experience", "diet_experience_clear"):
                return bool(mode_target)
            return False
        except Exception:  # noqa: BLE001
            return False

    def _refresh_diet_view() -> None:
        """重算今日饮食汇总；失败时隐藏条带而不是展示旧数字。"""
        try:
            ui.diet_summary = diet_store.summary()
            ui.diet_updated_at = time.time()
        except Exception:  # noqa: BLE001
            ui.diet_summary = None

    def _handle_diet_voice(text: str, source: str = "voice", *,
                           manual: bool = False) -> str | None:
        """营养/饮食口令统一入口（全页面可用）：查询/记账/缺口推荐/透明控制。

        返回 intent 字符串表示已处理；返回 None 表示不是饮食口令，交回原流程。
        只有用户明确确认（开饭/记一下这顿）才记账；推荐态与做菜中不默认入账。
        """
        try:
            # 哈希链坏掉时拒读旧记录、拒绝继续写入（只允许「清空饮食记录」重开干净账本）
            _health = diet_store.verify()
            if not _health.get("ok"):
                _intent = diet_dialogue.classify_diet_intent(text)
                if _intent != "diet_clear":
                    msg = ("饮食记录校验没通过，先不读旧记录也不继续写入；"
                           "可以说「清空饮食记录」重来。")
                    ui_path = ui.page
                    if ui_path == "recipe":
                        ui.recipe_status = msg
                    else:
                        ui.set_status(msg)
                        ui.set_notice("饮食记录校验未通过", seconds=5.0)
                    _append_ui_event(ui_log, "diet_error", source=source,
                                     manual=bool(manual), intent="diet_corrupt",
                                     reason=str(_health.get("reason") or "chain")[:40],
                                     text=str(text or "")[:60])
                    _speak(msg, "recipe" if ui.page == "recipe" else None)
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    return "diet_corrupt"
            cur_dish = ""
            cooking_done = False
            if ui.cook is not None and ui.dishes:
                idx = min(max(0, ui.dish_idx), len(ui.dishes) - 1)
                item = ui.dishes[idx]
                if isinstance(item, dict):
                    cur_dish = str(item.get("name", "") or "")
                cooking_done = bool(getattr(ui.cook, "done", False))
            ings = list(ui.pool.active_names()) if getattr(ui, "pool", None) else []
            prefs = (ui.preferences.filters()
                     if getattr(ui, "preferences", None) else {})
            res = diet_ctrl.handle(
                text, current_dish=cur_dish, cooking_done=cooking_done,
                ingredients=ings, preferences=prefs)
        except Exception as e:  # noqa: BLE001
            _append_ui_event(ui_log, "diet_error", source=source,
                             reason=type(e).__name__)
            return None
        intent = str(res.get("intent") or "none")
        if intent == "none":
            return None
        event = str(res.get("event") or intent)
        reply = str(res.get("reply") or "")
        changed = bool(res.get("changed"))
        sm = None
        if changed:
            _refresh_diet_view()
            sm = ui.diet_summary
        else:
            sm = res.get("summary") if isinstance(res.get("summary"), dict) else ui.diet_summary
        _append_ui_event(
            ui_log, event, source=source, manual=bool(manual),
            text=str(text or "")[:60], intent=intent, changed=changed,
            meals_today=int((ui.diet_summary or {}).get("meals", 0) or 0))
        # 只对“改变了记忆”的动作写审计哈希链；查询不堆审计，只进 ui_events。
        if changed:
            rec = res.get("log") if isinstance(res.get("log"), dict) else None
            labels = diet_dialogue.format_profile_labels(
                (sm or {}).get("profile_labels") or [])
            if event == "diet_logged":
                total = (rec or {}).get("nutrition", {}).get("totals", {}) or {}
                title = f"记下这顿 · {rec.get('dish', '')}"
                summary = (f"{(rec or {}).get('servings', 2):g}人份 · 粗估约"
                           f"{int(round(float(total.get('kcal', 0) or 0)))}千卡（±30%）")
                action = "log"
            elif event == "diet_corrected":
                total = (rec or {}).get("nutrition", {}).get("totals", {}) or {}
                title = f"改份数 · {(rec or {}).get('dish', '')}"
                summary = (f"改为{(rec or {}).get('servings', 2):g}人份 · 粗估约"
                           f"{int(round(float(total.get('kcal', 0) or 0)))}千卡（±30%）")
                action = "correct"
            elif event == "diet_cleared":
                title = "清空饮食记录"
                summary = f"清除{int(res.get('count', 0) or 0)}顿；家庭营养档案保留"
                action = "clear"
            elif event == "diet_remove":
                title = "删除上一顿饮食记录"
                summary = "删除一条饮食记录（哈希链重串）"
                action = "remove"
            elif event == "diet_profile_updated":
                title = "更新营养档案"
                summary = f"当前按{len((sm or {}).get('members') or [])}人：{labels}"
                action = "profile"
            elif event == "experience_cleared":
                title = "清空饮食经验摘要"
                summary = f"清除{int(res.get('count', 0) or 0)}条经验快照；饮食记录保留"
                action = "experience_clear"
            else:
                title, summary, action = event, "", "update"
            _record_audit("diet", action, title=title, summary=summary,
                          meta={"event": event, "intent": intent,
                                "source": source,
                                "meals_today": int((ui.diet_summary or {}).get("meals", 0) or 0)})
        # 屏上反馈：烹饪页走 recipe_status，其它页走 notice/status，确保不只是“听得到”。
        if ui.page == "recipe":
            ui.recipe_status = reply[:80]
        else:
            ui.set_status(reply[:80])
            ui.set_notice(reply[:34], seconds=5.0)
        if changed:
            notice = {"diet_logged": "已记下这顿 · 今日营养已更新",
                      "diet_cleared": "饮食记录已清空",
                      "diet_corrected": "份数已更新"}.get(event, "饮食记忆已更新")
            ui.set_notice(notice, seconds=4.0)
        _speak(reply, "recipe" if ui.page == "recipe" else None)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        _activity("diet")
        if changed:
            # 经验摘要在饮食/档案变更后刷新；清空经验本身不再立刻重建快照。
            if event == "experience_cleared":
                ui.experience_summary = None
                _harness_cycle("experience_cleared", text=str(text or "")[:60])
            elif event == "diet_profile_updated":
                _harness_cycle("profile_changed", event=event,
                               text=str(text or "")[:60])
            else:
                _harness_cycle("diet_changed", event=event,
                               text=str(text or "")[:60])
        return intent

    def _flush_voice_queue() -> None:
        """丢弃常驻语音队列里的旧文本（进入/退出实时问答边界，避免旧口令延迟生效）。"""
        if voice_queue is None:
            return
        while True:
            try:
                voice_queue.get_nowait()
            except Exception:  # noqa: BLE001 — 队列异常/空都不崩
                break

    def _clear_pending_omni_wake() -> None:
        """取消「裸唤醒等 ASR 后半句」的短暂等待窗。"""
        pending_omni_wake.update(active=False, until=0.0, wake="",
                                 source="", text="")

    def _omni_hint(msg: str) -> None:
        """空闲态也把实时问答结果写回页面状态栏，避免错误只藏在隐藏变量里。"""
        msg = friendly_omni_status(msg)
        ui.set_status(msg)
        if ui.page == "recipe":
            ui.recipe_status = msg

    def _remember_voice(role: str, text: str, *, turn_id: int | None = None) -> None:
        """记录最近语音问答（仅短文本），让下次进入语音模式仍能接上上下文。"""
        txt = friendly_status(str(text or "").strip())[:120]
        if not txt:
            return
        hist = getattr(ui, "voice_history", None)
        if not isinstance(hist, list):
            ui.voice_history = hist = []
        tid = int(turn_id if turn_id is not None
                  else omni_session.get("turn_seq", 0) or 0)
        if (role == "assistant" and hist and hist[-1].get("role") == "assistant"
                and int(hist[-1].get("turn") or 0) == tid):
            hist[-1]["text"] = txt
        else:
            hist.append({"role": role, "text": txt, "turn": tid,
                         "ts": round(time.time(), 1)})
        del hist[:-10]

    def _omni_context() -> dict:
        dish = ""
        dish_obj: dict = {}
        if ui.dishes:
            idx = min(max(0, ui.dish_idx), len(ui.dishes) - 1)
            item = ui.dishes[idx]
            if isinstance(item, dict):
                dish_obj = item
                dish = str(item.get("name", "") or "")
        if not dish_obj and ui.cook is not None:
            cand = getattr(ui.cook, "dish", None)
            if isinstance(cand, dict):
                dish_obj = cand
                dish = str(cand.get("name", "") or "")
        steps = []
        raw_steps = dish_obj.get("steps") if isinstance(dish_obj, dict) else None
        if isinstance(raw_steps, (list, tuple)):
            steps = [str(s or "").strip()[:80] for s in raw_steps[:12]
                     if str(s or "").strip()]
        ret_page = (ui.page if ui.page in ("patrol", "recipe")
                    else getattr(ui, "last_main_page", "patrol") or "patrol")
        ingredient_names = list(ui.pool.active_names())
        # 本地菜谱推荐候选：语音模式问「今天吃什么/今天吃点啥」时直接给具体菜名，
        # 不依赖云端推荐，也避免模型误用「今日饮食记录」答成吃了多少热量。
        dish_suggestions: list[str] = []
        try:
            pref_filters = (ui.preferences.filters()
                            if getattr(ui, "preferences", None) is not None else {})
            rec = cooking.recommend_or_tell(ingredient_names, top_k=3, **pref_filters)
            if isinstance(rec, dict):
                for item in (rec.get("dishes") or []):
                    name = (str(item.get("name", "") or "").strip()
                            if isinstance(item, dict) else "")
                    if name and name not in dish_suggestions:
                        dish_suggestions.append(name)
        except Exception:  # noqa: BLE001 — 推荐失败不阻塞语音会话
            dish_suggestions = []
        ctx = {"page": ret_page, "voice_mode": True, "return_page": ret_page,
               "mode_label": MODE_VOICE,
               "dish": dish, "step": str(ui.cook_step or ""),
               "ingredients": ingredient_names,
               "dish_suggestions": dish_suggestions[:4],
               "steps": steps, "mins": (dish_obj.get("mins")
                                        if isinstance(dish_obj, dict) else None)}
        if steps:
            ctx["step_total"] = len(steps)
        # 近场巡检上下文 + 最近审计记录（巡检/做菜/饮食），供语音模式回答「刚才怎么样」
        try:
            risk_label = RISK_TEXT.get(ui.risk, ("待判定", ACCENT))[0]
            patrol_bits = [
                f"当前风险：{risk_label}",
                f"状态：{MODE_TEXT.get(ui.mode, ui.mode or '在家')}",
            ]
            summary_txt = friendly_patrol_summary(str(ui.summary or ""))[:70]
            if summary_txt:
                patrol_bits.append(f"最近巡检：{summary_txt}")
            if ui.alert:
                patrol_bits.append("当前告警：" + friendly_patrol_alert(ui.alert)[:60])
            ctx["patrol"] = "；".join(patrol_bits)
        except Exception:  # noqa: BLE001 — 脏巡检字段不拖累问答上下文
            pass
        try:
            if ui.audit_path:
                ui.reload_audit()
        except Exception:  # noqa: BLE001
            pass
        recent: list[str] = []
        try:
            kind_lbl = {"patrol": "巡检", "cook": "做菜", "pool": "食材",
                        "select": "选菜", "diet": "饮食"}
            for e in (getattr(ui, "audit_entries", None) or [])[:8]:
                if not isinstance(e, dict):
                    continue
                ts = float(e.get("ts") or 0)
                hm = time.strftime("%H:%M", time.localtime(ts)) if ts else "--:--"
                kind = kind_lbl.get(str(e.get("kind") or ""), "记录")
                title = friendly_status(str(e.get("title") or ""))[:24]
                summary_txt = friendly_status(str(e.get("summary") or ""))[:36]
                line = f"{hm} {kind}：{title or summary_txt}"
                if summary_txt and title and summary_txt != title:
                    line += f"（{summary_txt}）"
                recent.append(line[:90])
        except Exception:  # noqa: BLE001
            recent = []
        if recent:
            ctx["recent_records"] = recent
        try:
            sm = getattr(ui, "diet_summary", None)
            if isinstance(sm, dict):
                ctx["diet"] = nutrition.format_summary(sm, compact=True)[:90]
        except Exception:  # noqa: BLE001
            pass
        try:
            hist = getattr(ui, "voice_history", None) or []
            chat = []
            for row in hist[-6:]:
                if not isinstance(row, dict) or not row.get("text"):
                    continue
                who = "用户" if row.get("role") == "user" else "灶灵"
                chat.append(f"{who}：{str(row.get('text'))[:60]}")
            if chat:
                ctx["recent_chat"] = chat
        except Exception:  # noqa: BLE001
            pass
        try:
            prefs = (ui.preferences.snapshot()
                     if getattr(ui, "preferences", None) is not None else None)
        except Exception:  # noqa: BLE001 — 脏偏好不拖累问答上下文
            prefs = None
        if isinstance(prefs, dict) and (prefs.get("tags") or prefs.get("ingredients")):
            ctx["preferences"] = prefs
        if ui.cook is not None and ui.cook_step:
            try:
                ctx["step_index"] = int(ui.cook.idx)
                view = ui.cook.timer_view()
            except Exception:  # noqa: BLE001 — 脏计时不拖累问答上下文
                view = None
            if isinstance(view, dict) and view.get("state"):
                state = str(view.get("state") or "")
                if state == "running" and view.get("remaining") is not None:
                    try:
                        left = max(1, int(float(view["remaining"]) + 0.999))
                        ctx["timer"] = f"本步计时进行中，还剩约{cooking.fmt_duration(left)}"
                    except (TypeError, ValueError, OverflowError):
                        pass
                elif state == "paused":
                    ctx["timer"] = "本步计时已暂停"
                elif state == "idle":
                    ctx["timer"] = "本步计时尚未开始"
                elif state in ("due", "fired"):
                    ctx["timer"] = "本步计时已到点/已响过"
            try:
                _alarm = ui.cook.alarm_view()
            except Exception:  # noqa: BLE001
                _alarm = None
            if isinstance(_alarm, dict) and _alarm.get("state") == "running":
                _left = max(1, int(float(_alarm.get("remaining") or 0) + 0.999))
                ctx["reminder"] = (
                    f"独立提醒还剩约{cooking.fmt_duration(_left)}")
        return ctx

    def _omni_event(sid, kind: str, payload) -> None:
        omni_events.put((sid, kind, payload if isinstance(payload, dict) else {}))

    def _return_from_voice_mode(reason: str, *, status_msg: str = "",
                                call_stop: bool = True,
                                target_page: str | None = None,
                                quiet: bool = False) -> None:
        """退出语音模式：清会话/旧事件/旧语音，自动回到进入前的主模式并提示。"""
        _clear_pending_omni_wake()
        was_omni = bool(ui.omni_state)
        if call_stop and omni_session["id"] is not None and callable(omni_stop_fn):
            try:
                omni_stop_fn()
            except Exception as e:  # noqa: BLE001 — 结束失败不崩 UI
                print(f"[kitchen] 结束语音模式失败：{type(e).__name__}: {e}",
                      file=__import__("sys").stderr)
        omni_session["id"] = None
        omni_session["trigger"] = ""
        _flush_voice_queue()
        while True:
            try:
                omni_events.get_nowait()
            except Exception:  # noqa: BLE001
                break
        ret = (target_page or omni_session.get("return_page")
               or getattr(ui, "last_main_page", "patrol") or "patrol")
        if ret not in ("patrol", "recipe"):
            ret = "patrol"
        ui.omni_state = ""
        ui.omni_reply = ""
        ui.omni_question = ""
        ui.omni_hints = []
        ui.page = ret
        ui.last_main_page = ret
        omni_session["return_page"] = ret
        if status_msg:
            ui.omni_status = status_msg
        label = MODE_LABELS.get(ret, MODE_PATROL)
        if was_omni:
            if not quiet:
                ui.set_notice(f"已回到{label}", seconds=3.5)
                if ui.page == "patrol":
                    ui.set_status(f"已回到{label}")
                ui.render()
            _append_ui_event(ui_log, "omni_stop", reason=reason, returned_to=ret)
            _append_ui_event(ui_log, "voice_mode_return", returned_to=ret,
                             mode=ret, reason=reason)

    def _drain_omni_events() -> None:
        nonlocal next_omni_render
        need_render = False
        while True:
            try:
                sid, kind, payload = omni_events.get_nowait()
            except queue.Empty:
                break
            except Exception:  # noqa: BLE001 — 队列异常不崩 UI
                break
            if omni_session["id"] is None or sid != omni_session["id"]:
                continue
            now = time.time()
            omni_session["last_activity"] = now
            if kind == "status":
                if ui.omni_state:
                    ui.omni_status = friendly_omni_status(
                        str(payload.get("text") or ""))[:30]
            elif kind == "ready":
                if ui.omni_state:
                    ui.omni_state = "active"
                    ui.omni_status = "正在听你说…"
                    ui.omni_reply = ""
                    ui.omni_hints = ui._voice_mode_hints()
                    omni_session["turn_seq"] = int(omni_session.get("turn_seq") or 0) + 1
                    omni_session["turn_done"] = False
                    _append_ui_event(ui_log, "omni_ready", mode=ui.omni_mode,
                                     returned_to=omni_session.get("return_page"))
                    ui.render()
            elif kind == "listen":
                if ui.omni_state:
                    ui.omni_state = "active"
                    ui.omni_status = "正在听你说…"
                    ui.omni_hints = ui._voice_mode_hints()
                    # 保留上一轮回答在右栏可见；新回答的首个 text 会整段覆盖
                    omni_session["turn_seq"] = int(omni_session.get("turn_seq") or 0) + 1
                    omni_session["turn_done"] = True
            elif kind == "speaking":
                if ui.omni_state:
                    if payload.get("on"):
                        ui.omni_status = "正在回答…"
                    elif str(ui.omni_status).startswith("正在回答"):
                        ui.omni_status = "正在听你说…"
            elif kind == "interrupted":
                if ui.omni_state:
                    ui.omni_reply = ""
                    ui.omni_status = "已打断，请说新的问题…"
                    ui.recipe_status = "已打断，请说新的问题"
                    _ev = {"reason": str(payload.get("reason") or "voice")[:40]}
                    for _k in ("rms", "raw", "far", "base", "thr", "deep",
                               "probe", "aec_delay", "far_s", "near_s",
                               "locked", "adapted", "sup", "speak", "far_s", "near_s"):
                        if _k in payload:
                            _ev[_k] = payload.get(_k)
                    _append_ui_event(ui_log, "omni_interrupted", **_ev)
            elif kind == "barge_confirmed":
                if ui.omni_state:
                    _append_ui_event(
                        ui_log, "omni_barge_confirmed",
                        source=str(payload.get("source") or "followup")[:40])
            elif kind == "barge_probe":
                if ui.omni_state:
                    _safe = {k: v for k, v in payload.items()
                             if k not in ("path", "event")}
                    _append_ui_event(ui_log, "omni_barge_probe", **_safe)
            elif kind == "resumed":
                if ui.omni_state:
                    ui.omni_status = "继续刚才的回答…"
                    _append_ui_event(
                        ui_log, "omni_resumed",
                        chunks=int(payload.get("chunks") or 0),
                        reason=str(payload.get("reason") or "false_interruption")[:40])
                    need_render = True
            elif kind == "initial_question":
                if ui.omni_state:
                    ok_iq = bool(payload.get("ok"))
                    if ok_iq:
                        ui.omni_status = "正在回答你刚才的问题…"
                    else:
                        ui.omni_status = "首问没自动送达，请直接开口问"
                        ui.recipe_status = "首问没自动送达，请直接开口再问；点结束退出"
                    _append_ui_event(
                        ui_log, "omni_initial_question", ok=ok_iq,
                        source=str(payload.get("source") or "tts"),
                        chars=int(payload.get("chars") or 0),
                        units=int(payload.get("units") or 0),
                        seconds=payload.get("seconds"),
                        reason=str(payload.get("reason") or "")[:120])
            elif kind == "user_text":
                if ui.omni_state:
                    q_new = clean_voice_question(
                        str(payload.get("text") or ""))[:80]
                    if q_new:
                        ui.omni_question = q_new
                        ui.omni_reply = ""
                        ui.omni_status = "正在听你说…"
                        omni_session["question"] = q_new
                        omni_session["turn_done"] = False
                        omni_session["last_activity"] = now
                        _remember_voice("user", q_new,
                                        turn_id=int(omni_session.get("turn_seq") or 0))
                        _append_ui_event(ui_log, "omni_user_text",
                                         text=q_new[:80])
                        need_render = True
            elif kind == "text":
                if ui.omni_state:
                    txt = str(payload.get("text") or "").strip()
                    if txt:
                        first = not ui.omni_reply
                        ui.omni_reply = friendly_status(txt)[:300]
                        _remember_voice("assistant", ui.omni_reply)
                        ledger.remember(txt, source="omni",
                                        mode=str(omni_session.get("return_page") or "patrol"))
                        ui.omni_status = "正在回答…"
                        omni_session["turn_done"] = False
                        need_render = True
                        if first:
                            _append_ui_event(ui_log, "omni_text", chars=len(txt))
            elif kind == "error":
                err = str(payload.get("error") or "未知错误")
                was_active = bool(ui.omni_state)
                _err_trigger = str(omni_session.get("trigger") or "")
                _return_from_voice_mode(
                    "error", status_msg="实时问答失败，请稍后再试",
                    call_stop=True, quiet=True)
                ui.omni_status = "实时问答失败，请稍后再试"
                _omni_hint(ui.omni_status)
                ui.set_notice("语音模式失败，已回到"
                              + MODE_LABELS.get(getattr(ui, "last_main_page", "patrol"),
                                                MODE_PATROL), seconds=3.5)
                if was_active:
                    _append_ui_event(ui_log, "omni_error", error=err[:180])
                app = payload.get("handoff")
                if app and not handoff_req["app"]:
                    if _err_trigger == "voice_auto":
                        _append_ui_event(ui_log, "omni_handoff_suppressed",
                                         reason=err[:120], app=str(app),
                                         trigger="voice_auto")
                    else:
                        handoff_req["app"] = str(app)
                        _append_ui_event(ui_log, "omni_fallback_handoff",
                                         reason=err[:120], app=str(app))
                        ui.omni_status = "正在切换到实时对话…"
                        _omni_hint("正在切换到实时对话…")
                ui.render()
            elif kind == "stopped":
                if ui.omni_state:
                    status_msg = ("" if str(ui.omni_status).startswith("实时问答失败")
                                  else "已结束实时问答")
                    _return_from_voice_mode("stopped", status_msg=status_msg,
                                            call_stop=False)
                    _append_ui_event(ui_log, "omni_stopped")
                omni_session["id"] = None
                omni_session["trigger"] = ""
        if need_render and ui.omni_state:
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            next_omni_render = time.time() + 0.2

    cam_worker: dict = {"thread": None, "frame": None, "result": None, "error": None,
                        "next_at": 0.0, "last_start": 0.0, "bypass_used": False,
                        "empty_streak": 0, "err_streak": 0}
    last_cam_sig: dict = {"sig": None, "frame": None}
    # 巡检后台任务：VLM/MAP 判定可能 10–30s，绝不能阻塞 UI 主循环（否则启动即冻结实时预览）。
    patrol_job: dict = {"thread": None, "result": None, "error": None,
                        "alerts": [], "spawn_mode": mode}
    # 跨轮告警边沿门：持续同一隐患只首轮响铃/TTS/推送（600s 后才提醒一次），
    # 避免每轮巡检重复触发，导致日志膨胀、TTS 抢占、屏幕永不熄屏。
    patrol_alert_gate: dict = {"repeat_sec": 600.0}
    # 跨轮事件边沿门：画面/判定结论不变的轮次不写 events.jsonl / audit.jsonl，
    # 也不重复屏显或播报，仅更新状态机并报告「本轮无新事件」。
    patrol_event_gate: dict = {}

    def _start_omni_session(reason: str = "voice", text: str = "",
                            wake_label: str = "小灵") -> bool:
        """进入「问AI/教学模式」：显式语音口令、开放问题升级与「小灵/语音模式」唤醒共用入口。"""
        _clear_pending_omni_wake()
        voice_triggered = reason in ("voice", "voice_auto", "voice_wake")
        patrol_alive = (patrol_job["thread"] is not None
                        and patrol_job["thread"].is_alive())
        if patrol_alive and reason != "voice_wake":
            msg = "巡检中，稍后再问"
            _append_ui_event(ui_log, "omni_blocked", reason="patrol_running",
                             trigger=reason)
            if voice_triggered:
                ui.recipe_status = msg
                _speak(msg)
            else:
                ui.set_status(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return False
        if patrol_alive and reason == "voice_wake":
            # 后台巡检是自动任务，不能把用户明确唤醒「小灵」挡回去；Omni 与巡检
            # 本来就允许并发（后台巡检也会在 Omni 期间继续跑），这里只记录让路。
            _append_ui_event(ui_log, "omni_preempts_patrol", trigger=reason)
        if ui.voice_state:
            msg = "当前语音输入未结束，稍后再进实时问答"
            _append_ui_event(ui_log, "omni_blocked", reason="voice_busy",
                             trigger=reason)
            if voice_triggered:
                ui.recipe_status = msg
                _speak(msg)
            else:
                ui.set_status(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return False
        if not callable(omni_start_fn):
            msg = "问AI还没配置好，先按步骤做；需要时说「问AI」"
            _append_ui_event(ui_log, "omni_unavailable", error="not_configured",
                             trigger=reason)
            if voice_triggered:
                ui.recipe_status = msg
                _speak(msg)
            else:
                ui.omni_status = "实时问答未配置"
                _omni_hint("实时问答未配置")
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return False
        ret_page = (ui.page if ui.page in ("patrol", "recipe")
                    else getattr(ui, "last_main_page", "patrol") or "patrol")
        ui.omni_return_page = ret_page
        ui.last_main_page = ret_page
        ctx = _omni_context()
        ctx["on_event"] = _omni_event
        ctx["return_page"] = ret_page
        ctx["voice_mode"] = True
        if callable(omni_user_asr_fn):
            # 语音模式下常驻 ASR 暂停；Omni 引擎把麦克风整句片段交给本地 ASR，
            # 识别结果经 user_text 事件实时显示在右侧「你问」。
            ctx["user_asr_fn"] = omni_user_asr_fn
        q_text = str(text or "").strip()
        if reason == "voice_wake":
            ctx["trigger"] = "wake"
            ctx["wake_word"] = str(wake_label or "").strip() or "小灵"
        elif reason == "voice_auto":
            ctx["trigger"] = "auto"
        elif reason == "voice":
            ctx["trigger"] = "explicit"
        if q_text and (reason in ("voice_auto", "voice_wake")
                       or (reason == "voice"
                           and not recipe_qa.is_explicit_ai_request(q_text))):
            ctx["initial_question"] = q_text[:160]
        try:
            res = omni_start_fn(ctx)
        except Exception as e:  # noqa: BLE001 — 启动失败不崩 UI
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if not isinstance(res, dict):
            res = {}
        if res.get("ok"):
            now_s = time.time()
            omni_session["id"] = res.get("session_id")
            omni_session["trigger"] = reason
            omni_session["return_page"] = ret_page
            omni_session["started_at"] = now_s
            omni_session["last_activity"] = now_s
            omni_session["turn_seq"] = 0
            omni_session["turn_done"] = False
            omni_session["question"] = clean_voice_question(q_text) if q_text else ""
            ui.omni_mode = str(res.get("mode") or "inline")
            already = bool(res.get("already"))
            ui.omni_state = "active" if already else "connecting"
            ui.omni_status = "正在听你说…" if already else "正在连接 AI…"
            ui.omni_reply = ""
            ui.omni_return_page = ret_page
            ui.omni_question = clean_voice_question(q_text) if q_text else ""
            ui.omni_hints = ui._voice_mode_hints()
            if ui.omni_question:
                _remember_voice("user", ui.omni_question, turn_id=0)
            if getattr(ui, "first_use_visible", False):
                _mark_first_use_seen("voice_mode")
            _flush_voice_queue()
            _append_ui_event(ui_log, "omni_start", mode=ui.omni_mode,
                             trigger=reason, text=str(text or "")[:60],
                             return_to=ret_page, voice_mode=True,
                             question=ui.omni_question[:60],
                             has_initial_question=bool(ctx.get("initial_question")),
                             wake=str(wake_label or "") if reason == "voice_wake" else "")
            has_iq = bool(ctx.get("initial_question"))
            if reason == "voice_auto":
                ui.recipe_status = (
                    "正在回答你刚才的问题，不用重复；点结束退出" if has_iq
                    else "已切到问AI：可补充或直接问；点结束退出")
            elif reason == "voice":
                ui.recipe_status = (
                    "进入问AI：正在回答你的问题，不用重复；点结束退出" if has_iq
                    else "进入问AI：直接说话，可问这一步怎么做/火候；点结束退出")
            elif reason == "voice_wake":
                _wake_name = str(wake_label or "").strip() or "小灵"
                if _wake_name == "小灵":
                    ui.recipe_status = (
                        "小灵已唤醒：正在回答你的问题，不用重复；点结束退出" if has_iq
                        else "小灵已唤醒：我在听，直接说问题；点结束退出")
                else:
                    ui.recipe_status = (
                        f"{_wake_name}已开启：正在回答你的问题，不用重复；点结束退出" if has_iq
                        else f"{_wake_name}已开启：我在听，直接说问题；点结束退出")
            elif reason == "button":
                ui.recipe_status = (
                    f"进入语音模式 · {brand.SKILL_VOICE_DESC}")
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return True
        if res.get("handoff"):
            app = str(res["handoff"])
            handoff_reason = str(res.get("reason") or "")
            if reason == "voice_auto":
                # 自动升级可能来自环境噪声：失败不切应用，留在灶灵里提示。
                _append_ui_event(ui_log, "omni_handoff_suppressed",
                                 reason=handoff_reason[:120], app=app,
                                 trigger=reason)
                res = {"ok": False, "error": handoff_reason or "实时问答不可用"}
            else:
                handoff_req["app"] = app
                _append_ui_event(ui_log, "omni_fallback_handoff",
                                 reason=handoff_reason[:120], app=app,
                                 trigger=reason)
                ui.omni_status = "正在切换到实时对话…"
                _omni_hint("正在切换到实时对话…")
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return True
        err = str(res.get("error") or "未知错误")
        # 用户态只说可恢复结论；原始异常串写进 ui_events/qa_trace 排障。
        msg = "实时问答不可用，请稍后再试"
        ui.omni_status = msg
        _append_ui_event(ui_log, "omni_unavailable", error=err[:160],
                         trigger=reason)
        if voice_triggered:
            ui.recipe_status = msg
            _omni_hint(msg)
            _speak(msg)
        else:
            _omni_hint(msg)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return False

    def _complete_omni_wake_start(orig_text: str, source: str, wake_label: str,
                                  followup: str) -> bool:
        """把唤醒（及可能拆出来的后续问题）真正送进 Omni。"""
        q = str(followup or "").strip()
        # 裸唤醒词后如果只剩「问AI」这类显式口令，不算首问；避免让模型回答「问AI」。
        if q and recipe_qa.is_explicit_ai_request(q) and len(q) <= 12:
            q = ""
        _clear_pending_omni_wake()
        _ok = _start_omni_session("voice_wake", q, wake_label=wake_label)
        _append_ui_event(ui_log, "voice_ai_request", text=str(orig_text or ""),
                         source=source, trigger="wake", wake=wake_label,
                         has_followup=bool(q), ok=bool(_ok))
        return bool(_ok)

    def _tick_pending_omni_wake() -> None:
        """裸唤醒等待窗到点仍没有后续语音：按原行为启动 Omni 实时聆听。"""
        if not pending_omni_wake.get("active"):
            return
        if time.monotonic() < float(pending_omni_wake.get("until") or 0.0):
            return
        if ui.omni_state or ui.voice_state:
            _clear_pending_omni_wake()
            return
        info = dict(pending_omni_wake)
        _clear_pending_omni_wake()
        _append_ui_event(ui_log, "voice_wake_timeout",
                         wake=str(info.get("wake") or ""),
                         grace_s=OMNI_WAKE_FOLLOWUP_GRACE_S)
        _complete_omni_wake_start(
            str(info.get("text") or ""), str(info.get("source") or "ambient"),
            str(info.get("wake") or "小灵"), "")

    def _handle_omni_wake(text: str, source: str) -> bool:
        """「小灵」/「语音模式」是 Omni 双向实时会话的唤醒入口。

        - 「小灵，<问题>」/「语音模式，<问题>」：把后续话语作为 initial_question
          连同当前厨房上下文直接送进 Omni，用户不用重复第二遍；
        - 裸「小灵」/「语音模式」：常驻 ASR 常把带逗号的句子拆成两段（先只识别出
          唤醒词，1.7–2.5s 后才来问题窗口）。ambient 来源先等一个短窗
          OMNI_WAKE_FOLLOWUP_GRACE_S，把拆出来的问题合并成首问再启动；超时无后续
          才按裸唤醒启动（模型回「我在，你说」并保持聆听）。
        - 手动按钮/触摸来源不等待（一次 listen 已结束），直接启动。
        未命中/「灶灵」唤醒不走此函数，仍由原有本地确定性路由处理。
        """
        wake_text = str(text or "")
        woke, rest = voice_attention.strip_omni_wake_word(wake_text)
        wake_label = "小灵"
        if not woke:
            woke, rest = voice_attention.strip_voice_mode_wake(wake_text)
            wake_label = "语音模式"
        if not woke:
            return False
        rest = str(rest or "").strip()
        _append_ui_event(ui_log, "voice_wake", text=wake_text,
                         source=source, ok=True, wake=wake_label,
                         has_followup=bool(rest))
        _user_activity("voice")
        if ui.omni_state:
            msg = "已经在实时对话里了，直接说就行。"
            ui.recipe_status = msg
            ui.set_status(msg)
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return True
        q = rest
        if q and recipe_qa.is_explicit_ai_request(q) and len(q) <= 12:
            q = ""
        if (not q and source == "ambient" and voice_queue is not None
                and OMNI_WAKE_FOLLOWUP_GRACE_S > 0):
            pending_omni_wake.update(
                active=True,
                until=time.monotonic() + OMNI_WAKE_FOLLOWUP_GRACE_S,
                wake=wake_label, source=source, text=wake_text)
            msg = ("语音模式：在听，请接着说…" if wake_label == "语音模式"
                   else f"{wake_label}：在听，请说问题…")
            ui.set_status(msg)
            if ui.page == "recipe":
                ui.recipe_status = msg
            _append_ui_event(ui_log, "voice_wake_pending", text=wake_text,
                             source=source, wake=wake_label,
                             grace_s=OMNI_WAKE_FOLLOWUP_GRACE_S)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return True
        return _complete_omni_wake_start(wake_text, source, wake_label, q)

    def _live_grab() -> str | None:
        """实时抓一帧：优先用注入的轻量抓帧器，否则复用台面目标抓帧。"""
        if live_frame_fn is not None:
            return live_frame_fn()
        return capture_fn(targets[0] if targets else {"id": "counter"})

    def _recognize(frame: str):
        if recognize_fn is not None:
            return recognize_fn(frame)
        from kitchen import cooking
        return cooking.recognize_ingredients(frame)

    def _recommend(ing: list) -> dict:
        prefs = (ui.preferences.filters()
                 if getattr(ui, "preferences", None) is not None else {})
        if recommend_fn is not None:
            rec = recommend_fn(ing)
            if prefs and isinstance(rec, dict):
                dishes = rec.get("dishes") or []
                if isinstance(dishes, list):
                    kept, removed = ui.preferences.filter_dishes(dishes)
                    if removed:
                        rec = dict(rec)
                        rec["dishes"] = kept
                        if not kept:
                            rec["message"] = (
                                f"按现在忌口（避开{ui.preferences.note()}）"
                                "没找到能做的菜。")
            return rec
        return cooking.recommend_or_tell(ing, top_k=4, **prefs)

    def _start_cam_recognize(frame: str) -> bool:
        """满足「画面有变化」才启动后台识别，避免同一画面每轮烧模型。

        另设冷却窗口：空识别/失败后即使相机有噪声或手在镜头前晃动，
        也不能每 0.25s 重新拉起 VLM（会把弱 CPU 板子拖死）；冷却期内
        每次冷却窗口最多放行一次明显换场景（签名差 ≥30），连续晃动
        用完这次额度后必须等冷却结束，避免 7 秒拉起 8 次 VLM。
        """
        t = cam_worker["thread"]
        if t is not None and t.is_alive():
            return False
        try:
            sig = camera_mod.frame_signature(frame)
        except Exception:  # noqa: BLE001 — 测帧签名失败仍允许识别
            sig = None
        prev = last_cam_sig["sig"]
        diff = None
        if sig is not None and prev is not None:
            try:
                diff = camera_mod.signature_diff(prev, sig)
            except Exception:  # noqa: BLE001
                diff = None
        now = time.time()
        if diff is not None and diff < frame_diff_threshold:
            return False
        if now < float(cam_worker.get("next_at") or 0.0):
            # 冷却期内每次最多放行一次明显换场景；连续晃动把额度用掉后必须等冷却
            if (diff is None or diff < 30.0
                    or bool(cam_worker.get("bypass_used"))):
                return False
            cam_worker["bypass_used"] = True
        else:
            cam_worker["bypass_used"] = False
        cam_worker["last_start"] = now
        last_cam_sig["sig"] = sig
        last_cam_sig["frame"] = frame

        def _job():
            try:
                cam_worker["result"] = _recognize(frame)
                cam_worker["error"] = None
            except Exception as e:  # noqa: BLE001 — 后台失败交给主循环如实显示
                cam_worker["result"] = None
                cam_worker["error"] = e

        th = threading.Thread(target=_job, name="kitchen-cam-recognize", daemon=True)
        cam_worker["thread"] = th
        cam_worker["frame"] = frame
        cam_worker["result"] = None
        cam_worker["error"] = None
        th.start()
        ui.camera_scanning = True
        ui.recipe_status = "正在看台面食材…"
        _append_ui_event(ui_log, "camera_recognize_start")
        return True

    def _poll_cam_result() -> bool:
        th = cam_worker["thread"]
        if th is None or th.is_alive():
            return False
        res = cam_worker["result"]
        err = cam_worker["error"]
        frame = cam_worker["frame"]
        cam_worker["thread"] = None
        cam_worker["result"] = None
        cam_worker["error"] = None
        ui.camera_scanning = False
        if ui.omni_state:
            _append_ui_event(ui_log, "camera_result_discarded", reason="omni_active")
            return False
        if ui.page != "recipe":
            return False
        if ui.recipe_confirmed or ui.cook is not None or ui.voice_state:
            _append_ui_event(ui_log, "camera_result_discarded",
                             reason="confirmed_or_busy")
            return False
        if err is not None:
            last_cam_sig["sig"] = None
            cam_worker["err_streak"] = int(cam_worker.get("err_streak") or 0) + 1
            # 允许同场景重试一次；连续失败则冷却，避免 VLM 超时把 UI 拖死。
            cam_worker["next_at"] = (time.time() + 10.0
                                     if cam_worker["err_streak"] >= 2 else 0.0)
            ui.camera_message = "暂时没看清台面——换个角度或再试一次"
            ui.recipe_status = "相机识别失败——可换角度，或用手机补图/随口说"
            _append_ui_event(ui_log, "camera_recognize_failed", error=type(err).__name__)
            ui.render()
            return True
        ing = res.get("ingredients", []) if isinstance(res, dict) else res
        if isinstance(ing, str):
            ing = [ing]
        elif not isinstance(ing, (list, tuple, set)):
            ing = []
        ing = [str(x).strip() for x in ing if str(x).strip()]
        if ing:
            cam_worker["empty_streak"] = 0
            cam_worker["err_streak"] = 0
            cam_worker["bypass_used"] = False
            cam_worker["next_at"] = time.time() + 8.0
            added = ui.add_ingredients(ing, "camera")
            if frame:
                ui.set_live_frame(frame, now=time.time())
            ui.camera_message = "相机看到：" + "、".join(ing[:4])
            ui.recipe_status = f"相机看到 {len(ing)} 样 · 核对后点「确认看推荐」"
            _append_ui_event(ui_log, "camera_recognized", count=len(ing),
                             ingredients=ing, added=len(added), source="camera")
            _record_audit("pool", "add", title=f"相机识别 · {len(ing)} 样",
                          summary="、".join(ing[:8]), photo=frame or None,
                          meta={"source": "camera", "ingredients": ing,
                                "added": added,
                                "active": ui.pool.active_names(),
                                **({"feedback": ui.feedback_meta(
                                    "recognized", source="camera")} if added else {})})
        else:
            cam_worker["empty_streak"] = int(cam_worker.get("empty_streak") or 0) + 1
            cam_worker["err_streak"] = 0
            # 空识别退避：连续看不到食材时逐步拉长重扫间隔（8s→12s→16s，封顶20s）
            cam_worker["next_at"] = time.time() + min(
                20.0, 8.0 + 4.0 * (cam_worker["empty_streak"] - 1))
            ui.camera_message = "没看到食材——换个角度或换样食材"
            if not ui.pool.all_names():
                ui.recipe_status = "还没看到食材——手机补图或随口说"
            _append_ui_event(ui_log, "camera_recognized_empty")
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return True

    ui.set_status("待机")
    ui.render()
    if snapshot_path:
        ui.snapshot(snapshot_path)

    def _confirm_and_recommend(source: str = "button", trigger_text: str = "") -> bool:
        """用户确认食材池后出推荐（点击与语音确认共用同一门；未经确认绝不推荐）。"""
        names = ui.pool.active_names()
        if not names:
            ui.recipe_status = "至少留一样食材：点已去掉的可恢复，再用手机补图/随口说"
            _append_ui_event(ui_log, "pool_confirm_blocked", reason="empty",
                             source=source)
            if source != "button":
                _speak("还没选食材。先补图，或说还有哪些食材。")
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return False
        ui.recipe_busy = True
        ui.recipe_status = "正在按确认的食材池出推荐…"
        ui.render()
        t0 = time.time()
        ok = False
        try:
            rec = _recommend(names)
            dishes = rec.get("dishes", []) if isinstance(rec, dict) else []
            msg = rec.get("message", "") if isinstance(rec, dict) else ""
            had_resume = ui.resume_offer is not None
            ui.set_dishes(dishes, msg)
            if dishes and had_resume:
                ui.resume_offer = None
                _append_ui_event(ui_log, "resume_superseded", source=source)
            if not dishes:
                ui.pool_confirm = True
                ui.recipe_confirmed = False
                ui.recipe_message = friendly_recipe_text(msg)
                ui.recipe_status = "没找到能做的菜——点掉不对的食材，或手机补图/随口说"
                _speak(msg or ui.recipe_status)
            else:
                ok = True
                dish_names = "、".join(
                    str(d.get("name", "")) for d in dishes[:3]
                    if isinstance(d, dict) and str(d.get("name", "")).strip())
                if source == "button":
                    _speak(f"可以做{dish_names}。点开始教学。"
                           if dish_names else "找到可以做的菜了，点开始教学。")
                else:
                    _speak(f"可以做{dish_names}。说「第一个」或菜名，我就开始做。"
                           if dish_names else "找到可以做的菜了，说「第一个」或菜名就开始。")
            _append_ui_event(ui_log, "pool_confirmed", ingredients=names,
                             sources=ui.pool.snapshot()["items"],
                             dishes=len(dishes),
                             ms=int((time.time() - t0) * 1000),
                             source=source, trigger=str(trigger_text or "")[:40])
            dish_names = [str(d.get("name", "")) for d in dishes
                          if isinstance(d, dict) and str(d.get("name", "")).strip()]
            _record_audit("pool", "confirm",
                          title=f"确认食材池 · {len(names)} 样",
                          summary="、".join(names),
                          meta={"ingredients": names,
                                "sources": ui.pool.snapshot()["items"],
                                "via": source, "text": str(trigger_text or "")[:80]},
                          recipe_photo=True)
            _record_audit("select", "recommend",
                          title=(f"推荐 {len(dishes)} 道菜" if dishes
                                 else "没找到能做的菜"),
                          summary="、".join(dish_names[:4]) or msg or ui.recipe_status,
                          meta={"ingredients": names, "dishes": dish_names[:6],
                                "message": msg, "via": source},
                          recipe_photo=True)
        except Exception as e:  # noqa: BLE001 — 推荐失败如实显示，不崩 UI
            ui.recipe_busy = False
            ui.pool_confirm = True
            ui.recipe_confirmed = False
            ui.recipe_status = social.recommend_error_message()
            _append_ui_event(ui_log, "pool_confirm_failed",
                             error=type(e).__name__, source=source)
            _record_audit("select", "recommend_failed",
                          title="推荐失败",
                          summary="推荐没成功，食材还在，请稍后再试",
                          meta={"ingredients": names,
                                "error": f"{type(e).__name__}: {e}"[:160]},
                          recipe_photo=True)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return ok

    def _apply_voice_mode(text: str, target: str, source: str) -> None:
        nonlocal next_live
        old_page = ui.page
        changed = old_page != target
        if changed:
            ui.page = target
            ui.last_main_page = target
            if target == "recipe":
                last_cam_sig["sig"] = None
                last_cam_sig["frame"] = None
                cam_worker["next_at"] = 0.0
                cam_worker["empty_streak"] = 0
                next_live = 0.0
            _append_ui_event(ui_log, "page_view", page=target, source="voice",
                             layout=LAYOUT_VERSION)
        if target == "recipe":
            # 管理台可能刚更新了家里食材本：语音进入/回到烹饪时先同步再走确认门
            _sync_pantry_from_file("voice")
        _append_ui_event(ui_log, "voice_mode_switch", text=text, target=target,
                         source=source, from_page=old_page, changed=changed)
        _record_audit("patrol" if target == "patrol" else "select", "mode_switch",
                      title=f"切到{'巡检' if target == 'patrol' else '烹饪'}",
                      summary=str(text or "")[:60],
                      meta={"source": source, "from_page": old_page,
                            "target": target, "changed": changed},
                      recipe_photo=(target == "recipe"))
        ui.voice_prompt = ""
        if target == "patrol":
            ui.set_status(f"语音切到巡检：{text[:12]}" if changed
                          else f"已在巡检（{text[:10]}）")
            ui.set_notice("已回到巡检模式 · 我继续盯着灶台" if changed
                          else "就在巡检模式 · 灶台水槽都盯着", seconds=4.0)
            _speak("好嘞，回到巡检模式。我继续帮你看着灶台和水槽，有情况马上叫你。"
                   if changed else "我就在巡检模式呢，灶台和水槽都盯着。")
        else:
            handled = False
            cooking = bool(ui.cook is not None and ui.cook_step)
            smart_start = classify_intent(text) == "cook_start"
            if smart_start:
                if cooking:
                    # 正在做菜：只答进度，不把当前菜/步骤重置掉；屏上也继续显示做菜进度，
                    # 不能被「已在烹饪模式」提示条遮住。
                    ui.set_notice("", seconds=0)
                    out = ui.cook.handle("还要多久")
                    ui.recipe_status = str(out.get("voice") or "")[:44]
                    handled = True
                elif ui.dishes:
                    names = [str(d.get("name", "")) for d in ui.dishes
                             if isinstance(d, dict) and str(d.get("name", "")).strip()]
                    choice = classify_recipe_choice(text, names)
                    if choice and choice[0] in ("start", "choose"):
                        idx = choice[1] if (choice[0] == "choose"
                                            and choice[1] is not None) else ui.dish_idx
                        _voice_start_dish(idx, text, source)
                        handled = True
                    else:
                        names_txt = "、".join(names[:3])
                        msg = (f"可以做{names_txt}。说「第一个」或菜名，我直接开始做。"
                               if names_txt else "说「第一个」或菜名就开始做。")
                        ui.recipe_status = (f"可以做{names_txt[:20]}" if names_txt
                                            else "请说第几个或菜名")
                        ui.set_notice("已进入烹饪模式 · 说「第一个」或菜名", seconds=4.0)
                        _append_ui_event(ui_log, "voice_recipe_prompt", text=text,
                                         source=source)
                        _speak(msg)
                        handled = True
                elif ui.pool_confirm and ui.pool.active_names():
                    # 语音「今天吃什么」= 明确确认当前食材池 → 直接出推荐，不绕过确认门
                    ui.set_notice("", seconds=0)
                    _confirm_and_recommend(source="voice_mode", trigger_text=text)
                    handled = True
            if not handled:
                if cooking:
                    dish = ui.dishes[ui.dish_idx] if ui.dishes else {}
                    dname = (str(dish.get("name", "")) if isinstance(dish, dict)
                             else "") or "这道菜"
                    step = str(ui.cook_step or "")
                    ui.set_notice(
                        f"已回到烹饪模式 · 继续第{ui.cook.idx}步" if changed
                        else f"就在烹饪模式 · 继续第{ui.cook.idx}步", seconds=4.0)
                    ui.recipe_status = (f"{dname} · 第{ui.cook.idx}/"
                                        f"{ui.cook_total}步")
                    _speak(f"好嘞，回到烹饪模式。继续做{dname}，第{ui.cook.idx}步：{step}。"
                           if changed else
                           f"我们在烹饪模式呢，继续做{dname}，第{ui.cook.idx}步：{step}。")
                else:
                    has_offer = ui.resume_offer is not None and ui.cook is None
                    if changed and has_offer:
                        status = continuity.resume_status_line(ui.resume_offer)
                        ui.set_notice(status, seconds=4.0)
                        ui.recipe_status = status
                        msg = (f"好嘞，已进入烹饪模式。"
                               f"{continuity.resume_offer_spoken(ui.resume_offer)}")
                    elif changed:
                        ui.set_notice("已切到烹饪模式 · 放食材到镜头下，或直接说",
                                      seconds=4.0)
                        hint = social.continuity_line(
                            getattr(ui, "audit_entries", []))
                        if hint:
                            msg = (f"好嘞，已进入烹饪模式。{hint}"
                                   "把食材放到镜头下面，我帮你看看今天能做啥；"
                                   "也可以直接跟我说还有哪些食材。")
                        elif is_food_tendency(text):
                            msg = ("好嘞，已进入烹饪模式。今天想吃什么？把食材放到镜头下面，"
                                   "我帮你看看能做啥；也可以直接跟我说还有哪些食材。")
                        else:
                            msg = ("好嘞，已进入烹饪模式。把食材放到镜头下面，我会自己认；"
                                   "也可以直接跟我说还有哪些食材，或者点确认看推荐。")
                        ui.recipe_status = social.recipe_landing_status(
                            getattr(ui, "audit_entries", []),
                            default="已进入烹饪模式 · 放食材到镜头下，或直接说还有哪些食材")
                    elif has_offer:
                        status = continuity.resume_status_line(ui.resume_offer)
                        ui.set_notice(status, seconds=4.0)
                        ui.recipe_status = status
                        msg = continuity.resume_offer_spoken(ui.resume_offer)
                    else:
                        ui.set_notice("已在烹饪模式 · 放食材到镜头下或直接说", seconds=4.0)
                        msg = "我们在烹饪模式呢。把食材放镜头下，或者直接告诉我还有啥。"
                        ui.recipe_status = "已在烹饪模式 · 放食材到镜头下或直接说"
                    _speak(msg)
        ui.voice_state = ""
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)

    def _sync_cook_ui(res: dict | None = None) -> None:
        """把 CookSession 的结果同步到 UI（语音指令/按钮共用同一状态）。"""
        cook = ui.cook
        if cook is None:
            return
        dish = ui.dishes[ui.dish_idx] if ui.dishes else {}
        name = str(dish.get("name", "") if isinstance(dish, dict) else "") or "这道菜"
        if cook.done or (isinstance(res, dict) and res.get("done")):
            ui.cook_step = f"{name} 做好了，趁热吃。"
            ui.cook_idx = ui.cook_total = len(cook.steps)
            ui.recipe_status = "完成 · 开饭啦"
        else:
            ui.cook_total = len(cook.steps)
            ui.cook_idx = cook.idx
            ui.cook_step = (cook.steps[cook.idx - 1]
                            if 1 <= cook.idx <= len(cook.steps) else "")
            if isinstance(res, dict) and res.get("timer_cmd"):
                ui.recipe_status = str(
                    res.get("screen") or res.get("voice")
                    or ui.recipe_status)[:44]
            elif isinstance(res, dict) and (res.get("prev_info")
                                            or res.get("qa")):
                ui.recipe_status = str(res.get("screen") or res.get("voice")
                                       or ui.recipe_status)[:80]
            else:
                ui.recipe_status = f"{name} · 第{ui.cook_idx}/{ui.cook_total}步"

    def _voice_start_dish(idx: int, text: str, source: str) -> str:
        """语音选菜后自动开做：选中菜并直接进第 1 步（与点击「开始教学」等价）。"""
        if not ui.dishes:
            return "empty"
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = 0
        if not 0 <= idx < len(ui.dishes):
            idx = 0
        if ui.resume_offer is not None:
            ui.resume_offer = None
            _append_ui_event(ui_log, "resume_superseded",
                             source=source, via="start_dish",
                             text=str(text or ""))
        ui.dish_idx = idx
        ui.similar_seen.clear()
        ui.similar_steps = 0
        ui.cook = None
        ui.cook_step = ""
        ui.cook_idx = ui.cook_total = 0
        ui.cook_next()
        item = ui.dishes[ui.dish_idx]
        dname = str(item.get("name", "") if isinstance(item, dict) else "") or "这道菜"
        _append_ui_event(ui_log, "voice_select", text=text, idx=ui.dish_idx,
                         dish=dname, source=source)
        _record_audit("select", "choose", title=f"语音选菜 · {dname}",
                      summary=str(text or "")[:60],
                      meta={"dish": dname, "idx": ui.dish_idx,
                            "total": len(ui.dishes), "source": source,
                            "text": str(text or "")},
                      recipe_photo=True)
        _append_ui_event(ui_log, "recipe_start", dish=dname, via="voice",
                         text=text, source=source)
        _record_audit("cook", "start", title=f"开始做 · {dname}",
                      summary=ui.cook_step,
                      meta={"dish": dname, "idx": ui.cook_idx,
                            "total": ui.cook_total, "via": "voice",
                            "source": source, "text": str(text or "")},
                      recipe_photo=True)
        _harness_cycle(
            "step_change", trigger="voice_start", dish=dname,
            step_idx=ui.cook_idx, step_total=ui.cook_total,
            step_text=ui.cook_step, text=str(text or "")[:60],
            frame=(getattr(ui, "live_frame", None) or getattr(ui, "frame_path", None)))
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return "cook"

    def _voice_similar_dish(text: str, source: str) -> str:
        """P1-A 语音换一道类似的：仅推荐态替换当前位，不重拍/不调 VLM/不做菜中换。"""
        if ui.cook is not None and ui.cook_step:
            msg = "正在做菜，先做完或说「取消做菜」再换类似的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "recipe_similar_dish", text=str(text or ""),
                             source=source, ok=False, reason="cooking")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "cooking"
        if not (ui.dishes and ui.recipe_confirmed):
            msg = "还没推荐菜呢——说「今天吃什么」先看看，再说换一道类似的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "recipe_similar_dish", text=str(text or ""),
                             source=source, ok=False, reason="no_dishes")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "empty"
        if int(getattr(ui, "similar_steps", 0) or 0) >= 5:
            msg = "没有更多类似的，试试「换一道」或「改食材」。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "recipe_similar_dish", text=str(text or ""),
                             source=source, ok=False, reason="exhausted",
                             steps=int(getattr(ui, "similar_steps", 0) or 0))
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "exhausted"
        try:
            idx = max(0, min(int(ui.dish_idx), len(ui.dishes) - 1))
        except (TypeError, ValueError, OverflowError):
            idx = 0
        ui.dish_idx = idx
        anchor = ui.dishes[idx] if isinstance(ui.dishes[idx], dict) else {}
        anchor_name = str(anchor.get("name") or "").strip()
        if not anchor_name:
            msg = "当前这道菜信息不完整，先说「换一道」重新看看。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "recipe_similar_dish", text=str(text or ""),
                             source=source, ok=False, reason="invalid_anchor")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "empty"
        prefs = (ui.preferences.filters()
                 if getattr(ui, "preferences", None) is not None else {})
        avail = list(ui.ingredients or ui.pool.active_names() or [])
        exclude = set(getattr(ui, "similar_seen", set()) or set())
        exclude.add(anchor_name)
        for i, item in enumerate(ui.dishes):
            if i != idx and isinstance(item, dict):
                nm = str(item.get("name") or "").strip()
                if nm:
                    exclude.add(nm)
        hits = rel_index.similar(
            anchor_name, limit=1, exclude=exclude,
            avoid_ingredients=prefs.get("avoid_ingredients") or (),
            avoid_tags=prefs.get("avoid_tags") or (),
            available=avail)
        if not hits:
            msg = "没有更多类似的，试试「换一道」或「改食材」。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "recipe_similar_dish", text=str(text or ""),
                             source=source, ok=False, exhausted=True,
                             reason="no_candidate", anchor=anchor_name)
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "exhausted"
        hit = hits[0]
        raw = rel_index.get_recipe(hit["dish"]) or {}
        new_dish = dict(raw)
        new_dish["name"] = hit["dish"]
        new_dish["used"] = list(hit.get("shared_ingredients") or [])
        new_dish["missing"] = list(hit.get("missing") or [])
        new_dish["similar_to"] = anchor_name
        new_dish["similar_score"] = hit.get("score", 0.0)
        ui.dishes[idx] = new_dish
        ui.dish_idx = idx
        ui.cook = None
        ui.cook_step = ""
        ui.cook_idx = ui.cook_total = 0
        ui.similar_seen.add(anchor_name)
        ui.similar_seen.add(hit["dish"])
        ui.similar_steps = int(getattr(ui, "similar_steps", 0) or 0) + 1
        shared = list(hit.get("shared_ingredients") or [])
        shared_txt = "、".join(shared)
        missing = list(hit.get("missing") or [])
        needs = list(new_dish.get("needs") or [])
        if avail:
            if not missing and needs:
                avail_note = f"，现有食材能直接做，{len(needs)}/{len(needs)}样都有"
            else:
                avail_note = f"，还差{'、'.join(missing[:3])}"
        else:
            avail_note = ""
        msg = (f"好，换成{hit['dish']}。和{anchor_name}共有{shared_txt}"
               f"{avail_note}。说「开始」或报菜名就开做。")
        ui.recipe_status = msg[:80]
        _speak(msg)
        _append_ui_event(
            ui_log, "recipe_similar_dish", text=str(text or ""), source=source,
            ok=True, idx=idx, anchor=anchor_name, dish=hit["dish"],
            shared=shared, score=hit.get("score", 0.0), missing=missing,
            steps=ui.similar_steps)
        _record_audit(
            "select", "similar_dish",
            title=f"换一道类似的 · {hit['dish']}",
            summary=(f"和{anchor_name}共有{shared_txt}"
                     + (f"，还差{'、'.join(missing[:3])}" if missing
                        else "，现有食材可做" if avail else ""))[:160],
            meta={"dish": hit["dish"], "anchor": anchor_name,
                  "shared": shared, "score": hit.get("score", 0.0),
                  "missing": missing, "available": avail[:8],
                  "source": source, "text": str(text or "")[:80],
                  "steps": ui.similar_steps},
            recipe_photo=True)
        _activity("similar_dish")
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return "similar_dish"

    def _voice_substitute_hint(text: str, source: str, target: str) -> str:
        """P1-B 食材替代提示：语音+屏显+审计；不改池、不改步骤、不自动换菜。"""
        prefs = (ui.preferences.filters()
                 if getattr(ui, "preferences", None) is not None else {})
        rows = rel_index.substitutes(
            target, limit=2,
            avoid_ingredients=prefs.get("avoid_ingredients") or ())
        msg = format_substitute_reply(target, rows)
        if ui.page == "recipe":
            ui.recipe_status = msg[:80]
        else:
            ui.set_status(msg[:80])
        _append_ui_event(
            ui_log, "recipe_substitute_hint", text=str(text or ""),
            source=source, target=target, found=bool(rows),
            candidates=[str(r.get("ingredient") or "") for r in rows],
            group=(rows[0].get("group") if rows else ""))
        _record_audit(
            "select", "substitute",
            title=(f"食材替代建议 · {target} → {rows[0]['ingredient']}"
                   if rows else f"食材替代 · {target}（无可靠替代）"),
            summary=msg[:160],
            meta={"target": target, "found": bool(rows),
                  "candidates": rows[:2], "source": source,
                  "text": str(text or "")[:80]},
            recipe_photo=(ui.page == "recipe"))
        _speak(msg, "recipe" if ui.page == "recipe" else None)
        _activity("substitute_hint")
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return "substitute_hint"

    def _voice_change_dish(text: str, source: str) -> None:
        """语音换一道：只换推荐、不开做（与点「换一道」等价）。"""
        if not ui.dishes:
            return
        ui.next_dish()
        item = ui.dishes[ui.dish_idx]
        dname = str(item.get("name", "") if isinstance(item, dict) else "") or "这道菜"
        _speak(f"好，换到{dname}。说「开始」或报菜名就开做。")
        _append_ui_event(ui_log, "recipe_switch_dish", idx=ui.dish_idx,
                         dish=dname, source=source, text=str(text or ""))
        _record_audit("select", "switch_dish",
                      title=f"换一道 · {dname}", summary=ui.recipe_status,
                      meta={"dish": dname, "idx": ui.dish_idx,
                            "total": len(ui.dishes), "source": source,
                            "text": str(text or "")},
                      recipe_photo=True)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)

    # ------------------------------------------------ SOTA 第六轮：跨重启续做
    resume_sig = {"sig": None}

    def _cook_sinks_ui() -> dict:
        return {"voice": ui.voice_out} if callable(ui.voice_out) else {}

    def _apply_offer_base(offer: dict) -> dict | None:
        """把续做快照里的食材池/候选菜装回 UI，但不创建 CookSession、不自动开做。"""
        c = offer.get("cook") if isinstance(offer, dict) else None
        if not isinstance(c, dict):
            return None
        dishes = [dict(d) for d in (c.get("dishes") or [])
                  if isinstance(d, dict) and str(d.get("name") or "").strip()]
        if not dishes:
            return None
        idx = c.get("dish_idx", 0)
        try:
            idx = max(0, min(int(idx), len(dishes) - 1))
        except (TypeError, ValueError, OverflowError):
            idx = 0
        pool_snap = c.get("pool") if isinstance(c.get("pool"), dict) else {}
        pool = IngredientPool()
        items = pool_snap.get("items") if isinstance(pool_snap.get("items"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            for src in (item.get("sources") or ["camera"]):
                src = str(src) if str(src) in SOURCE_LABELS else "camera"
                pool.add([name], src)
            if item.get("excluded"):
                pool.remove(name)
        if not pool.all_names():
            for name in (c.get("ingredients") or []):
                if isinstance(name, str) and name.strip():
                    pool.add([name], "camera")
        ui.pool = pool
        ui.ingredients = pool.active_names()
        ui.dishes = dishes
        ui.dish_idx = idx
        ui.pool_confirm = False
        ui.recipe_confirmed = True
        ui.pool_page = 0
        return c

    def _resume_timer_note(timer, view) -> str:
        if timer:
            try:
                sec = int(timer.get("sec", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                sec = 0
            if sec > 0:
                return (f"本步计时按现在重新计{cooking.fmt_duration(sec)}，"
                        "到点我叫你。")
        if isinstance(view, dict) and view.get("state") == "fired":
            return "本步计时之前已经响过了。"
        return ""

    def _continue_resume_from_offer(text: str, source: str) -> str:
        offer = ui.resume_offer if isinstance(ui.resume_offer, dict) else None
        c = _apply_offer_base(offer) if offer is not None else None
        if offer is None or c is None:
            ui.resume_offer = None
            msg = "上次的续做记录不完整，先不乱接；说「今天吃什么」开始新的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "resume_continue", text=str(text or ""),
                             source=source, ok=False, reason="invalid")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "resume"
        snap = c.get("snapshot") or {}
        try:
            cook = CookSession.restore(snap, ui.dishes, _cook_sinks_ui())
        except Exception:  # noqa: BLE001 — 坏快照不能打崩板端
            cook = None
        if cook is None or cook.done or cook.idx < 1:
            ui.resume_offer = None
            msg = "上次的续做记录不完整，先不乱接；说「今天吃什么」开始新的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "resume_continue", text=str(text or ""),
                             source=source, ok=False, reason="invalid_cook")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "resume"
        ui.cook = cook
        ui.cook.ledger = ledger
        timer = ui.cook.rearm_current()
        view = ui.cook.timer_view()
        dish = ui.dishes[ui.dish_idx]
        dname = str(dish.get("name", "")) or "这道菜"
        conflict = []
        if getattr(ui, "preferences", None) is not None:
            conflict = ui.preferences.conflicts(dish)
        timer_note = _resume_timer_note(timer, view)
        conflict_note = (f"不过正在做的这道含{'、'.join(conflict)}，"
                         "要停就点结束或说「结束烹饪模式」。" if conflict else "")
        resume_now = time.time()
        age = continuity.resume_age(offer, now=resume_now)
        stale = bool(age.get("stale"))
        age_bucket = age.get("bucket", "unknown")
        ui.cook_total = len(ui.cook.steps)
        ui.cook_idx = ui.cook.idx
        ui.cook_step = (ui.cook.steps[ui.cook.idx - 1]
                        if 1 <= ui.cook.idx <= len(ui.cook.steps) else "")
        ui.resume_offer = None
        ui.pool_confirm = False
        ui.recipe_confirmed = True
        if stale:
            ui.set_notice(f"已续做 · 第{ui.cook_idx}/{ui.cook_total}步 · 先确认食材和火候",
                          seconds=4.0)
        else:
            ui.set_notice(f"已续做 · {dname} · 第{ui.cook_idx}/{ui.cook_total}步",
                          seconds=4.0)
        ui.recipe_status = f"{dname} · 第{ui.cook_idx}/{ui.cook_total}步"
        msg = continuity.resume_voice_text(
            offer, timer_note=timer_note, conflict_note=conflict_note,
            now=resume_now)
        _append_ui_event(ui_log, "resume_continue", text=str(text or ""),
                         source=source, ok=True, dish=dname,
                         idx=ui.cook_idx, total=ui.cook_total,
                         timer_rearmed=bool(timer), conflict=conflict,
                         stale=stale, age_bucket=age_bucket)
        _record_audit("cook", "resume", title=f"续做 · {dname}",
                      summary=ui.cook_step,
                      meta={"dish": dname, "idx": ui.cook_idx,
                            "total": ui.cook_total, "via": "voice",
                            "source": source, "text": str(text or ""),
                            "timer_rearmed": bool(timer),
                            "conflict": conflict,
                            "stale": stale, "age_bucket": age_bucket},
                      recipe_photo=True)
        _speak(msg)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return "resume"

    def _restart_current_dish(text: str, source: str, from_idx: int,
                              from_offer: bool) -> str:
        if not ui.dishes:
            return "resume_restart"
        dish = ui.dishes[ui.dish_idx] if isinstance(ui.dishes[ui.dish_idx], dict) else {}
        dname = str(dish.get("name", "")) or "这道菜"
        ui.resume_offer = None
        ui.cook = None
        ui.cook_step = ""
        ui.cook_idx = ui.cook_total = 0
        ui.cook_next()
        if ui.cook is not None:
            ui.cook.ledger = ledger
        conflict = []
        if getattr(ui, "preferences", None) is not None:
            conflict = ui.preferences.conflicts(dish)
        ui.set_notice(f"从头开始 · {dname}", seconds=4.0)
        if ui.cook is not None and not ui.cook.done:
            ui.recipe_status = f"{dname} · 第{ui.cook_idx}/{ui.cook_total}步"
        _append_ui_event(ui_log, "resume_restart", text=str(text or ""),
                         source=source, dish=dname, from_idx=from_idx,
                         from_offer=from_offer, idx=ui.cook_idx,
                         total=ui.cook_total)
        _record_audit("cook", "restart", title=f"从头开始 · {dname}",
                      summary=ui.cook_step,
                      meta={"dish": dname, "idx": ui.cook_idx,
                            "total": ui.cook_total, "from_idx": from_idx,
                            "from_offer": from_offer, "via": "voice",
                            "source": source, "text": str(text or ""),
                            "conflict": conflict},
                      recipe_photo=True)
        if conflict:
            _speak(f"提醒：这道含{'、'.join(conflict)}，"
                   "要停就点结束或说「结束烹饪模式」。")
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return "resume_restart"

    def _capture_continuity() -> dict:
        prefs = (ui.preferences.snapshot()
                 if getattr(ui, "preferences", None) is not None
                 else {"tags": [], "ingredients": []})
        active = (ui.cook is not None and bool(ui.cook_step)
                  and not bool(getattr(ui.cook, "done", False))
                  and bool(ui.dishes))
        if active:
            try:
                idx = max(0, min(int(ui.dish_idx), len(ui.dishes) - 1))
            except (TypeError, ValueError, OverflowError):
                idx = 0
            return continuity.build_state(
                preferences=prefs, cook=ui.cook, dish=ui.dishes[idx],
                dishes=ui.dishes, dish_idx=idx, pool=ui.pool.snapshot(),
                ingredients=list(ui.ingredients or []),
                recipe_confirmed=ui.recipe_confirmed)
        if ui.resume_offer is not None and ui.cook is None:
            # 未消费的续做提议还在：只更新偏好，不能把上次的 cook 冲掉
            return continuity.with_preferences(ui.resume_offer, prefs)
        return continuity.build_state(preferences=prefs)

    def _persist_continuity() -> None:
        if not resume_file:
            return
        state = _capture_continuity()
        # 保存时间与进度保存时间不算内容签名：否则每轮循环都会重复写盘/刷事件
        sig_src = {k: v for k, v in state.items()
                   if k not in ("saved_at", "cook_saved_at")}
        try:
            sig = json.dumps(sig_src, sort_keys=True, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return
        if sig == resume_sig["sig"]:
            return
        cook_obj = state.get("cook")
        if isinstance(cook_obj, dict):
            try:
                cook_sig = json.dumps(cook_obj, sort_keys=True, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                cook_sig = None
            prev_cook_sig = resume_sig.get("cook_sig")
            snap_ts = state.get("cook_saved_at") or 0.0
            if (cook_sig is not None and prev_cook_sig is not None
                    and cook_sig == prev_cook_sig
                    and resume_sig.get("cook_saved_at")):
                # 只改偏好/重复落盘：保留上次进度保存时间
                state["cook_saved_at"] = resume_sig["cook_saved_at"]
            elif (cook_sig is not None and prev_cook_sig is not None
                  and cook_sig != prev_cook_sig):
                # 做菜进度本身变了：刷新进度保存时间
                state["cook_saved_at"] = time.time()
            elif snap_ts <= 0:
                # 首次落盘且状态里没有可信进度时间：用当前时间兜底
                state["cook_saved_at"] = time.time()
            # 首次落盘但状态自带 cook_saved_at（如刚加载的旧续做提议）：原样保留
            resume_sig["cook_sig"] = cook_sig
            resume_sig["cook_saved_at"] = state["cook_saved_at"]
        else:
            resume_sig["cook_sig"] = None
            resume_sig["cook_saved_at"] = 0.0
            state["cook_saved_at"] = 0.0
        empty = (not state["preferences"]["tags"]
                 and not state["preferences"]["ingredients"]
                 and not state.get("cook"))
        existed = os.path.isfile(resume_file)
        if empty and not existed:
            resume_sig["sig"] = sig
            return
        if continuity.save_resume(resume_file, state):
            resume_sig["sig"] = sig
            cook_sec = state.get("cook") or {}
            snap = cook_sec.get("snapshot") or {}
            _append_ui_event(
                ui_log, "resume_cleared" if empty else "resume_saved",
                has_cook=bool(state.get("cook")),
                dish=str(snap.get("name", "")),
                idx=snap.get("idx", 0),
                preferences=(len(state["preferences"]["tags"])
                             + len(state["preferences"]["ingredients"])))

    def _open_cook_dialog_window() -> None:
        """一次有效语音交互/唤醒后开启 30s 接力窗，后续追问可自然直达。"""
        if (ui.page == "recipe" and ui.cook is not None and ui.cook_step):
            ui.cook_voice_until = time.time() + COOK_DIALOG_WINDOW_SEC

    def _handle_recipe_voice(text: str, source: str, *, manual: bool,
                             confidence=None) -> str:
        """烹饪页语音输入（双向）：做菜/选菜口令 > 增删食材；输出由 _speak 播报。"""
        event_source = source if source == "ambient" else "voice"
        qa_trace.emit("flow.recipe.enter", text=str(text or ""), source=source,
                      manual=bool(manual), page=ui.page,
                      cook=bool(ui.cook is not None), cook_idx=ui.cook_idx,
                      window=bool(time.time() < float(getattr(ui, "cook_voice_until", 0.0) or 0.0)))
        if _handle_omni_wake(text, source):
            return "ai"
        # SOTA 注意力门控：常驻监听只对「显式唤醒」或正在进行的烹饪对话接力窗
        # 放开非严格/修复链路；纯环境声严格只认整句口令与锚定问句，未知直接沉默。
        _focus_now = time.time()
        window_active = bool(
            ui.page == "recipe" and ui.cook is not None and ui.cook_step
            and _focus_now < float(getattr(ui, "cook_voice_until", 0.0) or 0.0))
        directed = manual or window_active
        # 只有「手动点语音」或「明确唤醒词」才算显式请求，允许出现没听懂的修复播报。
        # 接力窗内只是放宽识别（可接续追问），绝不把环境噪声升级成 TTS 修复话术。
        explicit_request = manual
        if not manual:
            _woke, _wake_rest = voice_attention.strip_wake_word(text)
            if _woke:
                if not _wake_rest.strip(" ，,。.!！?？"):
                    msg = "我在。直接说「现在炒的咋样了」「2分钟后叫我」，或者「下一步」。"
                    ui.recipe_status = msg
                    _append_ui_event(ui_log, "voice_wake", text=str(text or ""),
                                     source=source, ok=True)
                    _speak(msg)
                    _open_cook_dialog_window()
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    return "wake"
                text = _wake_rest
                directed = True
                explicit_request = True
        # SOTA：用户叫停播报——清空未播队列 + 可选 sink stop 钩子；只给视觉反馈，不再 TTS
        if interaction.is_stop_request(text):
            cleared = _flush_spoken_queue()
            sink_stopped = False
            stop_fn = getattr(voice_callout, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                    sink_stopped = True
                except Exception:  # noqa: BLE001 — 不可中断当前播放也不能崩
                    sink_stopped = False
            ui.recipe_status = "好，后面的先不播了。"
            _append_ui_event(ui_log, "voice_stop", text=str(text or ""),
                             source=source, cleared=cleared,
                             sink_stopped=sink_stopped)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "stop"
        # SOTA：复述设备刚说过的话（跨模式共享账本；复述本身不覆盖原记忆）
        if interaction.is_recap_request(text):
            last = ledger.last()
            if last is None and ui.cook is not None and getattr(
                    ui.cook, "last_utterance", ""):
                last = {"text": ui.cook.last_utterance, "source": "cooking"}
            msg = interaction.recap_reply(last)
            ui.recipe_status = msg
            _append_ui_event(ui_log, "voice_recap", text=str(text or ""),
                             source=source, found=bool(last),
                             from_source=(last or {}).get("source", ""))
            _speak(msg, record=False)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "recap"
        # P1 显式「问AI / 教学模式」：只有明确口令才进入生成式实时问答，
        # 环境噪声/普通闲聊绝不会自动拉起模型。
        if recipe_qa.is_explicit_ai_request(text):
            if ui.omni_state:
                msg = "已经在问AI模式里了，直接说就行。"
                ui.recipe_status = msg
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "ai"
            _ok = _start_omni_session("voice", str(text or ""))
            _append_ui_event(ui_log, "voice_ai_request", text=str(text or ""),
                             source=source, ok=bool(_ok))
            return "ai"
        # P1 关系索引：相似换菜 / 食材替代提示（窄口令）；先于营养、续做、偏好和普通换菜
        if is_similar_dish_command(text):
            return _voice_similar_dish(text, source)
        _sub_target = parse_substitute_request(text)
        if _sub_target:
            return _voice_substitute_hint(text, source, _sub_target)
        # 家庭饮食记忆：营养查询/开饭记账/缺口推荐/份数纠正/清空；高优先于续做与偏好，
        # 但排在“停/复述”之后；非饮食口令返回 None，继续走原菜谱流程。
        _diet_intent = _handle_diet_voice(text, source, manual=manual)
        if _diet_intent is not None:
            return _diet_intent
        # SOTA 第六轮：跨重启续做 / 进度查询 / 从头开始 / 丢弃续做提议。
        # 先于偏好与 cook 处理：既不让「继续做」被当未知/忌口，也不改旧「继续=下一步」。
        cooking_now = ui.cook is not None and bool(ui.cook_step)
        had_offer = ui.resume_offer is not None and ui.cook is None
        if continuity.is_resume_status_query(text):
            if cooking_now:
                dish = (ui.dishes[ui.dish_idx] if ui.dishes else {})
                dname = (str(dish.get("name", "")) if isinstance(dish, dict)
                         else "") or "这道菜"
                msg = continuity.current_step_summary(
                    dname, ui.cook.idx, ui.cook_total, ui.cook_step)
                try:
                    view = ui.cook.timer_view()
                except Exception:  # noqa: BLE001
                    view = None
                if isinstance(view, dict):
                    if view.get("state") == "running" and view.get("remaining") is not None:
                        left = max(1, int(view["remaining"] + 0.999))
                        msg += f"本步计时还有约{cooking.fmt_duration(left)}。"
                    elif view.get("state") == "paused":
                        _rem = view.get("remaining")
                        if _rem is not None and float(_rem) > 0:
                            left = max(1, int(float(_rem) + 0.999))
                            msg += (f"本步计时已暂停，还剩约"
                                    f"{cooking.fmt_duration(left)}。"
                                    "说「继续计时」恢复。")
                        else:
                            msg += ("本步计时已暂停，暂停时已经到点了。"
                                    "说「继续计时」我马上提醒。")
                    elif view.get("state") == "fired":
                        msg += "本步计时已经响过了。"
            elif had_offer:
                msg = continuity.resume_offer_text(ui.resume_offer)
            else:
                msg = "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
            ui.recipe_status = msg
            _status_age = (continuity.resume_age(ui.resume_offer)
                           if had_offer else None)
            _append_ui_event(ui_log, "resume_status_query",
                             text=str(text or ""), source=source,
                             has_offer=bool(had_offer), cooking=cooking_now,
                             stale=bool((_status_age or {}).get("stale")),
                             age_bucket=(_status_age or {}).get("bucket", ""))
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "resume_status"
        if continuity.is_resume_dismiss_request(text):
            if cooking_now:
                msg = "正在做菜；要停就说「结束烹饪模式」，我不擅自把进度丢掉。"
                ui.recipe_status = msg
                _append_ui_event(ui_log, "resume_dismissed",
                                 text=str(text or ""), source=source,
                                 ok=False, reason="cooking")
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "resume"
            if had_offer:
                ui.resume_offer = None
                msg = "好，上次那道先不续做了；想重新开始就说「今天吃什么」。"
                ui.recipe_status = msg
                ui.set_notice("已丢弃上次续做 · 忌口偏好保留", seconds=4.0)
                _append_ui_event(ui_log, "resume_dismissed",
                                 text=str(text or ""), source=source, ok=True)
                _record_audit("cook", "dismiss_resume", title="不续做了",
                              summary=msg,
                              meta={"source": source, "via": "voice",
                                    "text": str(text or "")},
                              recipe_photo=True)
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "resume_dismiss"
            msg = "现在没有待续做的菜；说「今天吃什么」开始新的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "resume_dismissed",
                             text=str(text or ""), source=source,
                             ok=False, reason="no_offer")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "resume_dismiss"
        allow_resume = not (cooking_now and continuity.is_continue_next_phrase(text))
        if allow_resume and continuity.is_resume_request(text):
            if cooking_now:
                dish = (ui.dishes[ui.dish_idx] if ui.dishes else {})
                dname = (str(dish.get("name", "")) if isinstance(dish, dict)
                         else "") or "这道菜"
                msg = continuity.current_step_summary(
                    dname, ui.cook.idx, ui.cook_total, ui.cook_step)
                ui.recipe_status = msg
                _append_ui_event(ui_log, "resume_active_info",
                                 text=str(text or ""), source=source,
                                 dish=dname, idx=ui.cook.idx,
                                 total=ui.cook_total)
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "resume"
            if had_offer:
                return _continue_resume_from_offer(text, source)
            msg = "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "resume_continue", text=str(text or ""),
                             source=source, ok=False, reason="no_offer")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "resume"
        if allow_resume and continuity.is_restart_request(text):
            if cooking_now:
                from_idx = ui.cook.idx
                return _restart_current_dish(text, source, from_idx, False)
            if had_offer:
                offer = ui.resume_offer
                c = _apply_offer_base(offer)
                if c is not None:
                    try:
                        from_idx = int((c.get("snapshot") or {}).get("idx", 0))
                    except (TypeError, ValueError, OverflowError):
                        from_idx = 0
                    return _restart_current_dish(text, source, from_idx, True)
                ui.resume_offer = None
                msg = "上次的续做记录不完整，先不乱接；说「今天吃什么」开始新的。"
                ui.recipe_status = msg
                _append_ui_event(ui_log, "resume_restart",
                                 text=str(text or ""), source=source,
                                 ok=False, reason="invalid")
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "resume_restart"
            msg = "现在没有在做的菜，也没有可重来的上次进度；说「今天吃什么」开始新的。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "resume_restart",
                             text=str(text or ""), source=source,
                             ok=False, reason="no_offer")
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "resume_restart"
        # SOTA 第五轮：饮食偏好/忌口记忆（跨轮）——推荐态与做菜态都先接住；
        # 食材确认页的“不要X”若是在移池内食材，留给旧的口述移除流程，不抢话。
        pref = None
        if getattr(ui, "preferences", None) is not None:
            pool_removal_intent = False
            if (ui.pool_confirm and not ui.dishes and ui.cook is None):
                try:
                    pool_removal_intent = bool(parse_spoken_removals(text))
                except Exception:  # noqa: BLE001 — 脏输入不拦偏好识别
                    pool_removal_intent = False
            if not pool_removal_intent:
                pref = ui.preferences.apply(
                    text,
                    known_dishes=[str(d.get("name", "")) for d in ui.dishes
                                  if isinstance(d, dict)],
                    known_ingredients=cooking.known_ingredients())
        if pref is not None:
            action = pref.get("action")
            changed = bool(pref.get("changed"))
            msg = pref["message"]
            cooking_now = ui.cook is not None and bool(ui.cook_step)
            removed_n = 0
            kept_n = None
            conflict = []
            try:
                cur_dish_idx = max(0, min(int(ui.dish_idx),
                                          len(ui.dishes) - 1)) if ui.dishes else 0
            except (TypeError, ValueError, OverflowError):
                cur_dish_idx = 0
            if (cooking_now and changed and action in ("set", "clear")):
                dish = (ui.dishes[cur_dish_idx]
                        if ui.dishes else getattr(ui.cook, "dish", {}))
                conflict = ui.preferences.conflicts(dish)
                if conflict:
                    msg += (f"不过正在做的这道含{'、'.join(conflict)}，"
                            "要停就点结束或说「结束烹饪模式」。")
            elif (not cooking_now and action == "set" and changed
                  and ui.dishes and ui.recipe_confirmed):
                old_cur = ui.dishes[cur_dish_idx]
                kept, removed = ui.preferences.filter_dishes(ui.dishes)
                removed_n = len(removed)
                if removed and kept:
                    try:
                        new_idx = kept.index(old_cur)
                    except ValueError:
                        new_idx = 0
                    ui.dishes = kept
                    ui.dish_idx = new_idx
                    kept_n = len(kept)
                    msg += f"已避开{removed_n}道，剩下{kept_n}道。"
                elif removed and not kept:
                    kept_n = 0
            ui.recipe_status = msg
            _append_ui_event(ui_log, "voice_preference",
                             text=str(text or ""), source=source,
                             action=action, changed=changed,
                             avoid_tags=list(ui.preferences.filters()["avoid_tags"]),
                             avoid_ingredients=list(
                                 ui.preferences.filters()["avoid_ingredients"]),
                             removed_dishes=removed_n, remaining=kept_n,
                             cooking=cooking_now, conflict=conflict)
            if changed:
                _record_audit(
                    "select", "preference",
                    title=f"忌口更新 · 避开{ui.preferences.note() or '无'}",
                    summary=msg[:160],
                    meta={"action": action, "source": source,
                          "text": str(text or ""),
                          "tags": list(ui.preferences.filters()["avoid_tags"]),
                          "ingredients": list(
                              ui.preferences.filters()["avoid_ingredients"])},
                    recipe_photo=True)
                _harness_cycle("preference_changed", action=action,
                               source=source, text=str(text or "")[:60])
            _speak(msg)
            if kept_n == 0 and removed_n:
                # 现有推荐全被新忌口排掉：按当前食材池与新忌口自动重算，不让用户卡空页
                _confirm_and_recommend(source="voice", trigger_text=text)
                return "preference"
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "preference"
        # 第十轮：自然进度/独立提醒/取消——做菜中交给 CookSession；未开做时诚实回话，
# 不落进食材解析（否则「2分钟后叫我」会被当成报食材）。
        _prog_q = interaction.is_cooking_progress_query(text)
        _set_req = interaction.parse_timer_set_request(text)
        _cancel_req = interaction.is_timer_cancel_request(text)
        if ((_prog_q or _set_req is not None or _cancel_req)
                and not (ui.cook is not None and ui.cook_step)):
            if _prog_q:
                msg = "还没开始做菜——说「开始做」后，我边做边报进度和剩余时间。"
            elif _cancel_req:
                msg = "现在没有正在走的计时或提醒。"
            elif isinstance(_set_req, dict) and _set_req.get("kind") == "vague":
                msg = "要多久后叫你？说「2分钟后叫我」，一次最多30分钟。"
            else:
                msg = "还没开始做菜；说「开始做」后再叫我，我给你计时提醒。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "voice_cook_cmd", text=str(text or ""),
                             source=source, idx=0, done=False, deduped=False,
                             undo=False, prev_info=False, recap=False,
                             qa=False, intent="timer" if not _prog_q else "progress",
                             ignored=False, needs_cook=True)
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "cook_timer"
        # 第八/九轮：计时暂停/恢复/加时只在做菜中有效；未开做时诚实回话（与 VoiceFlow 同口径）
        _ext_req = interaction.is_timer_extend_request(text)
        if (interaction.is_timer_pause_request(text)
                or interaction.is_timer_resume_request(text)
                or _ext_req):
            if not (ui.cook is not None and ui.cook_step):
                _is_pause = interaction.is_timer_pause_request(text)
                _is_resume = interaction.is_timer_resume_request(text)
                if _is_pause:
                    msg = "现在没有正在做的菜，没有可暂停的计时。"
                    _tev = "cook_timer_pause"
                elif _is_resume:
                    msg = "现在没有正在做的菜，也没有暂停中的计时。"
                    _tev = "cook_timer_resume"
                else:
                    msg = "现在没有正在做的菜，也没有可加时的计时。"
                    _tev = "cook_timer_extend"
                ui.recipe_status = msg
                _append_ui_event(
                    ui_log, _tev,
                    text=str(text or ""), source=source, ok=False,
                    reason="not_cooking", remaining=None, paused_for=None,
                    added_sec=None, stale=False)
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "cook_timer"
        # 0) 做菜中：换一道优先；其余交给 CookSession（下一步/重复/换第N步/进度）
        if ui.cook is not None and ui.cook_step:
            if interaction.is_pool_edit_request(text):
                msg = "正在做菜，先不切走；做完或说「结束烹饪模式」再改食材。"
                ui.recipe_status = msg
                _append_ui_event(ui_log, "voice_edit_pool", text=str(text or ""),
                                 source=source, changed=False,
                                 reason="cooking")
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "edit_pool"
            if is_change_dish_command(text) and ui.dishes:
                _voice_change_dish(text, source)
                return "change_dish"
            before_idx, before_done = ui.cook.idx, bool(ui.cook.done)
            _dish_obj = (ui.dishes[ui.dish_idx] if ui.dishes else {})
            _dish_name = (str(_dish_obj.get("name", ""))
                          if isinstance(_dish_obj, dict) else "") or ""
            # SOTA：确定性 L1/L2/L1.5 未命中时，用上下文路由（步骤词重叠 +
            # 截断尾 + 疑问语气 + ASR 置信度/代理）决定是否自动升级 Omni；
            # 不再是只看 is_open_question；烹饪模式下带步骤锚定的问句即使
            # 30s 接力窗已过也允许升级，无锚定环境噪声仍永不升级。
            _route = context_router.decide(
                text, step=str(ui.cook_step or ""), dish=_dish_name,
                confidence=confidence, in_dialog_window=directed,
                manual=manual, cooking_mode=True)
            _regex_open = recipe_qa.is_open_question(text)
            _auto_ai = (((directed and _regex_open) or bool(_route.get("escalate")))
                        and callable(omni_start_fn) and not ui.omni_state)
            _route_meta = {
                "route_score": float(_route.get("score") or 0.0),
                "route_escalate": bool(_route.get("escalate")),
                "route_reasons": ",".join(_route.get("reasons") or [])[:160],
                "asr_confidence": _route.get("asr_confidence"),
                "asr_conf_source": str(_route.get("asr_conf_source") or ""),
            }
            res = ui.cook.handle(text,
                                 allow_unknown_repair=(explicit_request and not _auto_ai),
                                 strict=not directed,
                                 suppress_ai_deferral=_auto_ai)
            if res.get("ignored") and _auto_ai:
                # 手动/唤醒/对话接力窗的开放问题或上下文问句：确定性问答没命中
                # → 自动升级问AI，保持当前步骤不前进；环境噪声(directed=False)永不拉起。
                _trigger = "auto" if _regex_open else "context_auto"
                _ok = _start_omni_session("voice_auto", text)
                _append_ui_event(ui_log, "voice_ai_request", text=text,
                                 source=source, trigger=_trigger,
                                 ok=bool(_ok), **_route_meta)
                return "ai"
            if res.get("ignored"):
                # P0：环境噪声/空识别不播报、不改状态，只留日志（屏幕/复盘可查）
                _append_ui_event(ui_log, "voice_cook_cmd", text=text, source=source,
                                 idx=ui.cook.idx, done=bool(ui.cook.done),
                                 deduped=False, undo=False, prev_info=False,
                                 recap=False, timer_paused=False,
                                 timer_resumed=False, timer_extended=False,
                                 qa=False, intent="", ignored=True,
                                 **_route_meta)
                _append_ui_event(ui_log, "voice_ignored_noise", text=text,
                                 source=source, idx=ui.cook.idx,
                                 done=bool(ui.cook.done))
                return "ignored"
            _unknown_repair = bool(res.get("unknown"))
            _sync_cook_ui(res)
            if res.get("social"):
                _append_ui_event(ui_log, "voice_social", text=text,
                                 source=source,
                                 context=("cook_done" if ui.cook.done
                                          else "cooking"))
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "social"
            _append_ui_event(ui_log, "voice_cook_cmd", text=text, source=source,
                             idx=ui.cook.idx, done=bool(ui.cook.done),
                             deduped=bool(res.get("deduped")),
                             undo=bool(res.get("undo")),
                             prev_info=bool(res.get("prev_info")),
                             recap=bool(res.get("recap")),
                             timer_paused=bool(res.get("timer_paused")),
                             timer_resumed=bool(res.get("timer_resumed")),
                             timer_extended=bool(res.get("timer_extended")),
                             qa=bool(res.get("qa")),
                             intent=str(res.get("intent") or ""),
                             unknown=_unknown_repair,
                             ignored=False,
                             **_route_meta)
            if res.get("timer_cmd"):
                _timer_cmd = str(res.get("timer_cmd"))
                _timer_ev = {
                    "pause": "cook_timer_pause",
                    "resume": "cook_timer_resume",
                    "extend": "cook_timer_extend",
                    "set": "cook_timer_set",
                    "cancel": "cook_timer_cancel",
                }.get(_timer_cmd, "cook_timer_resume")
                _append_ui_event(ui_log, _timer_ev, text=str(text or ""),
                                 source=source, ok=bool(res.get("ok")),
                                 reason=str(res.get("reason") or ""),
                                 remaining=res.get("remaining"),
                                 paused_for=res.get("paused_for"),
                                 added_sec=res.get("added_sec"),
                                 alarm_sec=res.get("alarm_sec"),
                                 timer_cancelled=bool(res.get("timer_cancelled")),
                                 alarm_cancelled=bool(res.get("alarm_cancelled")),
                                 stale=bool(res.get("stale")))
                if res.get("ok"):
                    _tdish = ui.dishes[ui.dish_idx] if ui.dishes else {}
                    _tname = (str(_tdish.get("name", ""))
                              if isinstance(_tdish, dict) else "") or "这道菜"
                    _tmeta = {"dish": _tname, "idx": ui.cook_idx,
                              "total": ui.cook_total, "via": "voice",
                              "source": source,
                              "text": str(text or "")[:60],
                              "reason": str(res.get("reason") or "")}
                    for _k in ("remaining", "paused_for", "added_sec", "alarm_sec"):
                        if res.get(_k) is not None:
                            try:
                                _tmeta[_k] = round(float(res[_k]), 1)
                            except (TypeError, ValueError, OverflowError):
                                pass
                    if res.get("stale"):
                        _tmeta["stale"] = True
                    if res.get("ad_hoc"):
                        _tmeta["ad_hoc"] = True
                    if res.get("timer_cancelled"):
                        _tmeta["timer_cancelled"] = True
                    if res.get("alarm_cancelled"):
                        _tmeta["alarm_cancelled"] = True
                    _audit_action = {"pause": "timer_pause",
                                     "resume": "timer_resume",
                                     "extend": "timer_extend",
                                     "set": "timer_set",
                                     "cancel": "timer_cancel"}.get(
                                         _timer_cmd, "timer_resume")
                    _audit_title = {"pause": "暂停计时",
                                    "resume": "继续计时",
                                    "extend": "计时加时",
                                    "set": "设置提醒",
                                    "cancel": "取消提醒"}.get(
                                        _timer_cmd, "继续计时")
                    _record_audit(
                        "cook", _audit_action,
                        title=_audit_title,
                        summary=str(res.get("voice") or "")[:80],
                        meta=_tmeta, recipe_photo=True)
            if ui.cook.idx != before_idx or bool(ui.cook.done) != before_done:
                dish = ui.dishes[ui.dish_idx] if ui.dishes else {}
                dname = str(dish.get("name", "") if isinstance(dish, dict) else "") or "这道菜"
                if ui.cook.done and not before_done:
                    ui.set_notice(COOK_DONE_NOTICE, seconds=4.0)
                    _record_audit("cook", "done", title=f"做好了 · {dname}",
                                  summary=ui.cook_step,
                                  meta={"dish": dname, "idx": ui.cook_idx,
                                        "total": ui.cook_total, "via": "voice",
                                        "text": text},
                                  recipe_photo=True)
                    _harness_cycle(
                        "user_done", trigger="voice", dish=dname,
                        step_idx=ui.cook_idx, step_total=ui.cook_total,
                        step_text=ui.cook_step, text=str(text or "")[:60],
                        frame=(getattr(ui, "live_frame", None)
                               or getattr(ui, "frame_path", None)))
                else:
                    _record_audit("cook", "step",
                                  title=f"{dname} · 第{ui.cook_idx}/{ui.cook_total}步",
                                  summary=ui.cook_step,
                                  meta={"dish": dname, "idx": ui.cook_idx,
                                        "total": ui.cook_total, "via": "voice",
                                        "text": text},
                                  recipe_photo=True)
                    _harness_cycle(
                        "step_change", trigger="voice", dish=dname,
                        step_idx=ui.cook_idx, step_total=ui.cook_total,
                        step_text=ui.cook_step, text=str(text or "")[:60],
                        frame=(getattr(ui, "live_frame", None)
                               or getattr(ui, "frame_path", None)))
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            # unknown 修复不算「被理解」：不得续开/刷新 30s 对话接力窗，否则
            # 环境声会在窗外/窗内反复触发「听不懂」修复甚至自回声循环。
            return "unknown" if _unknown_repair else "cook"
        # 0.3) 非做菜态问“上一步是什么”：没有步骤就诚实说，不误落入食材解析
        if interaction.is_prev_step_question(text):
            msg = "现在还没开始做菜，没有上一步；说第几个或菜名开始做。"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "voice_cook_cmd", text=str(text or ""),
                             source=source, idx=0, done=False, deduped=False,
                             undo=False, prev_info=True, recap=False, empty=True)
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "prev_info"
        # 0.4) 非做菜态：推荐后说“改食材/上一步”= 回到食材核对（SOTA 对话回退），不吞成未知
        if interaction.is_pool_edit_request(text) or interaction.is_undo_request(text):
            is_undo = interaction.is_undo_request(text)
            if not ui.pool.all_names():
                msg = ("还没开始做菜，也没有食材可改——先放食材到镜头下，或说「还有西红柿、鸡蛋」。"
                       if is_undo else
                       "还没有食材可核对——先放食材到镜头下，或说「还有西红柿、鸡蛋」。")
                ui.recipe_status = msg
                _append_ui_event(ui_log, "voice_edit_pool", text=str(text or ""),
                                 source=source, changed=False,
                                 reason="empty_pool")
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "edit_pool"
            if ui.pool_confirm and not ui.dishes:
                msg = "现在就在食材核对页：点食材可去掉或恢复，确认后说「确认看推荐」。"
                ui.recipe_status = msg
                _append_ui_event(ui_log, "voice_edit_pool", text=str(text or ""),
                                 source=source, changed=False,
                                 reason="already_pool_confirm")
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "edit_pool"
            lead = "好，退回上一步：" if is_undo else "好，改食材："
            msg = lead + "回到食材核对，点食材可去掉或恢复；确认后说「确认看推荐」。"
            ui.begin_pool_edit()
            ui.recipe_status = msg
            _append_ui_event(ui_log, "pool_edit", via="voice",
                             undo=is_undo, text=str(text or ""),
                             source=source, items=len(ui.pool.all_names()))
            _record_audit("pool", "edit", title="语音改食材",
                          summary=f"回到核对 · {len(ui.pool.all_names())} 样",
                          meta={"ingredients": ui.pool.all_names(),
                                "excluded": ui.pool.excluded_names(),
                                "via": "voice", "source": source,
                                "text": str(text or "")},
                          recipe_photo=True)
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "edit_pool"
        # 0.5) 非做菜态收到纯感谢/夸奖：回一句人话，不误判成食材/未知指令
        if manual and social.is_social_ack(text):
            phase = ("choosing" if ((ui.dishes and ui.recipe_confirmed)
                                   or (ui.pool_confirm and ui.pool.active_names()))
                     else "idle")
            msg = social.ack_reply(phase)
            ui.recipe_status = msg
            _append_ui_event(ui_log, "voice_social", text=text, source=source,
                             context=phase)
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "social"
        # SOTA：可解释推荐——为什么推荐这道（透明给出 used / missing / 时间）
        if (ui.dishes and ui.recipe_confirmed
                and interaction.is_reason_request(text)):
            try:
                cur_idx = int(ui.dish_idx)
            except (TypeError, ValueError, OverflowError):
                cur_idx = 0
            cur_idx = max(0, min(cur_idx, len(ui.dishes) - 1))
            why_idxs = interaction.option_indices(text)
            idx = why_idxs[0] if why_idxs else cur_idx
            if not (0 <= idx < len(ui.dishes)):
                msg = f"只有 {len(ui.dishes)} 道菜，说第1到第{len(ui.dishes)}个。"
                ui.recipe_status = msg
                _append_ui_event(ui_log, "recipe_why", text=str(text or ""),
                                 source=source, idx=idx, out_of_range=True)
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "explain"
            dish = ui.dishes[idx] if isinstance(ui.dishes[idx], dict) else {}
            msg = interaction.explain_recommendation(
                dish, ui.ingredients or ui.pool.active_names())
            pref_note = (ui.preferences.note()
                         if getattr(ui, "preferences", None) is not None else "")
            if pref_note:
                msg += f"（已按你的忌口避开{pref_note}）"
            ui.recipe_status = msg
            _append_ui_event(ui_log, "recipe_why", text=str(text or ""),
                             source=source, idx=idx,
                             dish=str(dish.get("name", "")))
            _speak(msg)
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "explain"
        # 1) 推荐态：语音选菜/换菜/拒绝/开做，和点击走同一状态机
        if ui.dishes and ui.recipe_confirmed:
            # SOTA：选项对比/选项问答（问细节不等于下单，绝不误开做）
            if interaction.is_compare_request(text):
                idxs = interaction.option_indices(text)
                try:
                    cur_idx = int(ui.dish_idx)
                except (TypeError, ValueError, OverflowError):
                    cur_idx = 0
                cur_idx = max(0, min(cur_idx, len(ui.dishes) - 1))
                if len(idxs) < 2:
                    idxs = [cur_idx] + ([i for i in range(len(ui.dishes))
                                         if i != cur_idx][:1]
                                        if len(ui.dishes) > 1 else [])
                msg = interaction.compare_options(
                    ui.dishes, idxs,
                    ui.ingredients or ui.pool.active_names())
                ui.recipe_status = msg
                _append_ui_event(ui_log, "recipe_compare",
                                 text=str(text or ""), source=source,
                                 indices=[i + 1 for i in idxs],
                                 count=len(ui.dishes))
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "compare"
            if interaction.is_option_inquiry(text):
                idxs = interaction.option_indices(text)
                try:
                    cur_idx = int(ui.dish_idx)
                except (TypeError, ValueError, OverflowError):
                    cur_idx = 0
                cur_idx = max(0, min(cur_idx, len(ui.dishes) - 1))
                opt_idx = idxs[0] if idxs else cur_idx
                if not (0 <= opt_idx < len(ui.dishes)):
                    msg = f"只有 {len(ui.dishes)} 道菜，说第1到第{len(ui.dishes)}个。"
                    ui.recipe_status = msg
                    _append_ui_event(ui_log, "recipe_option_info",
                                     text=str(text or ""), source=source,
                                     idx=opt_idx, out_of_range=True)
                    _speak(msg)
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    return "option_info"
                dish = ui.dishes[opt_idx] if isinstance(
                    ui.dishes[opt_idx], dict) else {}
                msg = interaction.describe_option(
                    opt_idx, dish,
                    ui.ingredients or ui.pool.active_names())
                ui.recipe_status = msg
                _append_ui_event(ui_log, "recipe_option_info",
                                 text=str(text or ""), source=source,
                                 idx=opt_idx,
                                 dish=str(dish.get("name", "")))
                _speak(msg)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                return "option_info"
            names = [str(d.get("name", "")) for d in ui.dishes
                     if isinstance(d, dict)]
            choice = classify_recipe_choice(text, names)
            if choice:
                action, arg = choice
                if action == "choose":
                    if arg is not None and 0 <= arg < len(ui.dishes):
                        return _voice_start_dish(arg, text, source)
                    msg = f"只有 {len(ui.dishes)} 道菜，说第几个或菜名。"
                    ui.recipe_status = msg
                    _append_ui_event(ui_log, "voice_select_out_of_range",
                                     text=text, count=len(ui.dishes), source=source)
                    _speak(msg)
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    return "empty"
                if action == "start":
                    return _voice_start_dish(ui.dish_idx, text, source)
                if action == "change":
                    _voice_change_dish(text, source)
                    return "change_dish"
                if action == "reject":
                    dname = ""
                    if arg is not None and 0 <= arg < len(ui.dishes):
                        item = ui.dishes[arg]
                        dname = str(item.get("name", "") if isinstance(item, dict) else "")
                    msg = (f"好，不做{dname}。说别的菜名或「换一道」。"
                           if dname else "好，先不选——说别的菜名或「换一道」。")
                    ui.recipe_status = msg
                    _append_ui_event(ui_log, "voice_select_rejected", text=text,
                                     idx=arg, dish=dname, source=source)
                    _speak(msg)
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    return "rejected"
                if action in ("recommend", "confirm"):
                    names_txt = "、".join(names[:3])
                    msg = (f"可以做{names_txt}。说第几个或菜名，我直接开始。"
                           if names_txt else "说第几个或菜名，我直接开始。")
                    ui.recipe_status = (f"可以做{names_txt[:20]}" if names_txt
                                        else "请说第几个或菜名")
                    _append_ui_event(ui_log, "voice_recipe_prompt", text=text,
                                     source=source)
                    _speak(msg)
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    return "summary"
            # 推荐态开放问题（手动或显式唤醒）：确定性选择/理由都没命中 → 自动转问AI
            if (directed and recipe_qa.is_open_question(text)
                    and callable(omni_start_fn) and not ui.omni_state):
                _ok = _start_omni_session("voice_auto", text)
                _append_ui_event(ui_log, "voice_ai_request", text=text,
                                 source=source, trigger="auto", ok=bool(_ok))
                return "ai"
            # 已确认推荐后，常驻监听里的闲聊/插话不得静默改池或换菜
            if not manual:
                _append_ui_event(ui_log, "voice_heard", text=text, source=source)
                ui.render()
                return "ignored"
            # 手动语音仍可改池（显式用户操作），继续走下面的增删逻辑回到确认页
        # 2) 食材确认页：语音「确认/开始」当成显式确认，不绕过确认门
        if (ui.pool_confirm and ui.pool.active_names()
                and not ui.dishes and ui.cook is None):
            choice = classify_recipe_choice(text, [])
            if choice and choice[0] in ("confirm", "start", "recommend", "change"):
                _confirm_and_recommend(source="voice", trigger_text=text)
                return "confirm"
        # 2.5) 烹饪页开放问题：确定性口令/问答都没命中 → 自动升级问AI（带当前上下文）
        if (directed and recipe_qa.is_open_question(text)
                and callable(omni_start_fn) and not ui.omni_state):
            _ok = _start_omni_session("voice_auto", text)
            _append_ui_event(ui_log, "voice_ai_request", text=text,
                             source=source, trigger="auto", ok=bool(_ok))
            return "ai"
        # 3) 随口增/删食材：否定分句去掉池内对应项，肯定分句并入 voice 来源
        items = parse_spoken_ingredients(text)
        removals = parse_spoken_removals(text)
        removed = []
        for name in removals:
            if name in ui.pool.all_names() and not ui.pool.is_excluded(name):
                ui.toggle_pool_item(name)
                removed.append(name)
        if removed:
            ui.pool_confirm = True
            ui.ingredients = ui.pool.active_names()
            _append_ui_event(ui_log, "voice_removed", text=text,
                             ingredients=removed, source=event_source)
            _record_audit("pool", "remove", title=f"口述去掉 · {len(removed)} 样",
                          summary="、".join(removed),
                          meta={"source": event_source, "text": text,
                                "ingredients": removed,
                                "active": ui.pool.active_names()},
                          recipe_photo=True)
        if items:
            added = ui.add_ingredients(items, "voice")
            if removed:
                ui.recipe_status = (f"去掉{'、'.join(removed)}，加入{'、'.join(items)}"
                                    " · 核对后说「确认看推荐」")
            else:
                ui.recipe_status = (f"口述加入：{'、'.join(items)}"
                                    " · 核对后点「确认看推荐」")
            _append_ui_event(ui_log, "voice_added", text=text,
                             ingredients=items, added=len(added),
                             source=event_source)
            _record_audit("pool", "add", title=f"口述入池 · {len(items)} 样",
                          summary="、".join(items),
                          meta={"source": event_source, "text": text,
                                "ingredients": items, "added": added,
                                "active": ui.pool.active_names(),
                                **({"feedback": ui.feedback_meta(
                                    "recognized", source="voice")} if added else {})},
                          recipe_photo=True)
            if removed:
                _speak(f"好，去掉{'、'.join(removed)}，已加入{'、'.join(items)}。"
                       "核对后说「确认看推荐」。")
            else:
                _speak(f"已加入{'、'.join(items)}。核对后说「确认看推荐」。")
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "added"
        if removed:
            ui.recipe_status = (f"口述去掉：{'、'.join(removed)}"
                                " · 核对后说「确认看推荐」")
            _speak(f"好，去掉{'、'.join(removed)}。核对后说「确认看推荐」。")
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            return "removed"
        if manual:
            if text:
                ui.recipe_status = f"没听出食材：{text[:14]}——再说一次「还有西红柿、鸡蛋」"
                _append_ui_event(ui_log, "voice_empty", text=text, source=source)
                _speak("没听出食材。请说还有西红柿、鸡蛋。")
            else:
                ui.recipe_status = "没听清——再说一次「还有西红柿、鸡蛋」"
                _append_ui_event(ui_log, "voice_empty", text="", source=source)
                _speak("没听清，请再说一次还有哪些食材。")
        else:
            _append_ui_event(ui_log, "voice_heard", text=text, source=source)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        return "empty"

    def _handle_manual_text(raw, source: str) -> str:
        text = raw.get("text", "") if isinstance(raw, dict) else str(raw or "")
        text = str(text or "").strip()
        confidence = raw.get("confidence") if isinstance(raw, dict) else None
        _res = _handle_manual_text_inner(text, source, confidence)
        qa_trace.emit("flow.branch", branch="manual_voice", text=text,
                      source=source, outcome=str(_res), page=ui.page,
                      cook_idx=ui.cook_idx, pool=list(ui.pool.active_names()))
        return _res

    def _handle_manual_text_inner(text: str, source: str, confidence) -> str:
        if _handle_omni_wake(text, source):
            return "ai"
        # 显式问AI口令优先于模式口令：否则「教学模式」会被「模式」后缀误判成切菜谱页。
        if recipe_qa.is_explicit_ai_request(text):
            _ok = _start_omni_session("voice", text)
            _append_ui_event(ui_log, "voice_ai_request", text=text,
                             source=source, trigger="explicit", ok=bool(_ok))
            return "ai"
        target = (None if _should_diet_preempt_mode(text)
                  else classify_mode_command(text))
        if target:
            _apply_voice_mode(text, target, source)
            return "mode"
        if ui.page == "recipe":
            outcome = _handle_recipe_voice(text, source, manual=True,
                                           confidence=confidence)
            if outcome not in ("ignored", "empty", "ai", "unknown"):
                _open_cook_dialog_window()
            return outcome
        # 巡检页常驻 only-output；但用户明确点的饮食口令（今天营养怎么样/记一下这顿）
        # 是窄意图查询，提供即时回答，不打开巡检页闲聊。
        _diet_intent = _handle_diet_voice(text, source, manual=True)
        if _diet_intent is not None:
            return _diet_intent
        if (recipe_qa.is_open_question(text) and callable(omni_start_fn)
                and not ui.omni_state):
            _ok = _start_omni_session("voice_auto", text)
            _append_ui_event(ui_log, "voice_ai_request", text=text,
                             source=source, trigger="auto", ok=bool(_ok))
            return "ai"
        # 巡检页 only-output：除模式切换外，手动语音不执行任何操作、不播报
        if text:
            ui.set_status(f"没听出模式：{text[:12]}——说「巡检/烹饪/今天吃什么」")
            _append_ui_event(ui_log, "voice_empty", text=text, source=source)
        else:
            ui.set_status("没听清——说「巡检/烹饪/今天吃什么」")
            _append_ui_event(ui_log, "voice_empty", text="", source=source)
        return "empty"

    def _drain_voice_queue() -> None:
        if voice_queue is None:
            return
        if ui.omni_state:
            _clear_pending_omni_wake()
            _flush_voice_queue()
            return
        while True:
            try:
                raw = voice_queue.get_nowait()
            except queue.Empty:
                break
            except Exception:  # noqa: BLE001 — 队列异常不崩 UI
                break
            _asr_ts = None
            _queued_ts = None
            if isinstance(raw, dict):
                text = str(raw.get("text") or "").strip()
                confidence = raw.get("confidence")
                _asr_ts = raw.get("asr_ts")
                _queued_ts = raw.get("queued_ts")
            else:
                text = str(raw or "").strip()
                confidence = None
            if not text or not text.strip("。.，,！!？? "):
                continue
            if _qa_trace is not None:
                try:
                    _qa_trace.emit(
                        "voice.input", source="ambient", text=text,
                        confidence=confidence, asr_ts=_asr_ts,
                        queued_ts=_queued_ts,
                        queue_delay=(round(time.time() - float(_queued_ts), 3)
                                     if _queued_ts else None),
                        page=str(getattr(ui, "page", "") or ""),
                        power=power_state, tts_active=bool(voice_playing["active"]))
                except Exception:  # noqa: BLE001
                    pass
            # TTS 实际播放期间，常驻队列里只丢弃像板子自己回声的文本
            # （实测「巡检提醒药品瓶罐」满屏触发切页播报）；真实短命令「下一步 /
            # 重复 / 菜名」一律放行，播完的尾音由 watch pause 隔开。
            if voice_playing["active"] and _is_tts_echo(text):
                _append_ui_event(ui_log, "voice_echo_dropped", text=text[:60],
                                 source="ambient")
                qa_trace.emit("flow.echo_dropped", text=text[:60], page=ui.page)
                continue
            if pending_omni_wake.get("active"):
                # 刚识别到裸「语音模式/小灵」，这条是 ASR 拆出来的后续问题窗口：
                # 合并成首问直接启动 Omni，不再先回一句「我在，你说」再丢问题。
                _pw = str(pending_omni_wake.get("wake") or "语音模式")
                _p_orig = str(pending_omni_wake.get("text") or text)
                _pw_o, _pr_o = voice_attention.strip_omni_wake_word(text)
                _pw_v, _pr_v = voice_attention.strip_voice_mode_wake(text)
                if _pw_o or _pw_v:
                    _wl = "小灵" if _pw_o else "语音模式"
                    _wr = str((_pr_o if _pw_o else _pr_v) or "").strip()
                    if not _wr:
                        # 重叠窗口再次识别到同一个裸唤醒词：只顺延等待窗。
                        pending_omni_wake["until"] = (
                            time.monotonic() + OMNI_WAKE_FOLLOWUP_GRACE_S)
                        continue
                    _clear_pending_omni_wake()
                    _append_ui_event(ui_log, "voice_wake_followup",
                                     text=_wr[:80], source="ambient", wake=_wl,
                                     wake_text=_p_orig[:40])
                    _ok_f = _complete_omni_wake_start(_p_orig, "ambient", _wl, _wr)
                    qa_trace.emit("flow.branch", branch="voice_mode_followup",
                                  text=text, wake=_wl, ok=bool(_ok_f), page=ui.page)
                    continue
                _clear_pending_omni_wake()
                _append_ui_event(ui_log, "voice_wake_followup", text=text[:80],
                                 source="ambient", wake=_pw,
                                 wake_text=_p_orig[:40])
                _ok_f = _complete_omni_wake_start(_p_orig, "ambient", _pw, text)
                qa_trace.emit("flow.branch", branch="voice_mode_followup",
                              text=text, wake=_pw, ok=bool(_ok_f), page=ui.page)
                continue
            if voice_attention.is_omni_wake_word(text):
                _q_ok = _handle_omni_wake(text, "ambient")
                qa_trace.emit("flow.branch", branch="omni_wake", text=text,
                              ok=bool(_q_ok), page=ui.page)
                continue
            # 「语音模式/打开语音模式/语音模式，<问题>」与「小灵」同级：任意页面、
            # 巡检/烹饪/休眠降亮下都直接唤醒并进入 Omni，不得被模式分类或休眠门控拦下。
            if voice_attention.is_voice_mode_wake(text):
                _q_ok = _handle_omni_wake(text, "ambient")
                qa_trace.emit("flow.branch", branch="voice_mode_wake", text=text,
                              ok=bool(_q_ok), page=ui.page)
                continue
            _woke_ai, _wake_ai_rest = voice_attention.strip_wake_word(text)
            _ai_text = _wake_ai_rest if _woke_ai and _wake_ai_rest else text
            # 显式问AI口令优先于模式口令，避免「教学模式」被当成切页。
            if recipe_qa.is_explicit_ai_request(_ai_text):
                _user_activity("voice")
                _ok = _start_omni_session("voice", _ai_text)
                _append_ui_event(ui_log, "voice_ai_request", text=text,
                                 source="ambient", ok=bool(_ok))
                qa_trace.emit("flow.branch", branch="ai_explicit", text=text,
                              ok=bool(_ok), page=ui.page)
                continue
            target = (None if _should_diet_preempt_mode(text)
                      else classify_mode_command(text, ambient=True))
            if target:
                _user_activity("voice")
                _page_before = ui.page
                _apply_voice_mode(text, target, "ambient")
                qa_trace.emit("flow.branch", branch="mode_switch", text=text,
                              target=target, page_before=_page_before,
                              page_after=ui.page, cook_idx=ui.cook_idx)
                continue
            # 饮食口令（查询/记账/缺口/清空/档案）是窄意图命令，任何页面都明确响应；
            # 其它闲聊仍遵守巡检页 only-output，只记 voice_heard 不执行/不播报。
            _diet_intent = _handle_diet_voice(text, "ambient", manual=False)
            if _diet_intent is not None:
                _user_activity("voice")
                qa_trace.emit("flow.branch", branch="diet", text=text,
                              outcome=str(_diet_intent), page=ui.page)
                continue
            if ui.page == "recipe" and not ui.voice_state:
                # 烹饪页：常驻监听可继续口述食材/做菜口令（输入输出双向）；
                # 任一次被理解的口语/唤醒都会续上 30s 对话接力窗，后续开放追问
                # 不用再点「问AI」/「语音」；窗口外未知噪声仍严格沉默。
                _page_before = ui.page
                _outcome = _handle_recipe_voice(text, "ambient", manual=False,
                                                confidence=confidence)
                qa_trace.emit("flow.branch", branch="recipe_voice", text=text,
                              outcome=str(_outcome), page_before=_page_before,
                              page_after=ui.page, cook_idx=ui.cook_idx,
                              cook_step=ui.cook_step, dish_idx=ui.dish_idx,
                              pool=list(ui.pool.active_names()))
                if _outcome not in ("ignored", "empty", "unknown"):
                    _user_activity("voice")
                if _outcome not in ("ignored", "empty", "ai", "unknown"):
                    _open_cook_dialog_window()
            else:
                # 巡检页 only-output：常驻监听里的非模式口令只记日志，不执行、不播报
                _append_ui_event(ui_log, "voice_heard", text=text, source="ambient")
                qa_trace.emit("flow.branch", branch="patrol_ignored", text=text,
                              page=ui.page)

    def _voice_capture(source: str) -> None:
        if listen_fn is None:
            if ui.page == "recipe":
                ui.recipe_status = "语音输入还没准备好——放食材到镜头下，或点「手机补图」"
            else:
                ui.set_status("语音输入还没准备好——先用屏幕按钮操作")
            _append_ui_event(ui_log, "voice_unavailable")
            ui.render()
            return
        if voice_queue is not None:
            while True:
                try:
                    voice_queue.get_nowait()
                except Exception:  # noqa: BLE001
                    break
        _cap_t0 = time.time()
        qa_trace.emit("voice.capture_start", source=source, page=ui.page)
        ui.voice_state = "listening"
        ui.recipe_busy = True
        if ui.page == "patrol":
            ui.voice_prompt = "请说：烹饪 / 开始巡检 / 或直接提问"
            ui.set_status("正在听模式口令…")
            ui.recipe_status = "正在听…"
        else:
            if ui.cook is not None and ui.cook_step:
                ui.voice_prompt = "请说：进度、下一步、几分钟叫我，或直接提问"
                ui.recipe_status = "请说：现在炒的咋样了 / 2分钟后叫我 / 取消"
            else:
                ui.voice_prompt = "请说：还有西红柿、鸡蛋；也可直接提问"
                ui.recipe_status = "请说：食材、口令或问题"
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)
        t0 = time.time()

        def _tick(msg):
            ui.recipe_status = str(msg)[:44]
            if ui.page == "patrol":
                ui.set_status(str(msg)[:44])
            ui.render()

        _cap_text = ""
        _cap_err = ""
        try:
            raw = listen_fn(on_tick=_tick)
            _cap_text = str(raw.get("text", "") if isinstance(raw, dict)
                            else (raw or ""))
            # 手动录音已结束：先退出语音态，再交给路由/Omni 启动；
            # 否则「语音」入口说「问AI」或开放问题会被 voice_busy 门禁拒绝。
            ui.voice_state = ""
            ui.recipe_status = "正在识别语音…"
            if ui.page == "patrol":
                ui.set_status("正在识别语音…")
            ui.render()
            _handle_manual_text(raw, source)
        except Exception as e:  # noqa: BLE001 — 语音失败不崩 UI
            _cap_err = type(e).__name__
            ui.voice_state = ""
            if ui.page == "recipe":
                ui.recipe_status = social.voice_error_message("recipe")
            else:
                ui.set_status(social.voice_error_message("patrol"))
            _append_ui_event(ui_log, "voice_failed", error=type(e).__name__)
        qa_trace.emit("voice.capture_end", source=source, text=_cap_text,
                      duration=round(time.time() - _cap_t0, 3),
                      error=_cap_err, page=ui.page)
        ui.voice_state = ""
        ui.recipe_busy = False
        _append_ui_event(ui_log, "voice_input", ms=int((time.time() - t0) * 1000),
                         source=source)
        ui.render()
        if snapshot_path:
            ui.snapshot(snapshot_path)

    # ------------------------------------------------ SOTA: KitchenAgentHarness + 经验记忆 + 按需视觉验证
    # 薄层统一循环：observe → decide → act → verify → remember。
    # 现有巡检状态机 / CookSession / 饮食记忆继续确定性执行，这里只做统一上下文、
    # 动作注册、按需验证与经验记忆刷新；不每个 tick 跑模型。
    visual_job = {"thread": None, "results": queue.Queue(), "last_result": None,
                  "step_last_ts": -1e9, "step_last_key": ""}
    visual_verifier = None
    if visual_verify_fn is not None or visual_risk_verify_fn is not None:
        # 冷却在 board 层按“步骤类验证”统一节流；风险变化不因步骤冷却被跳过。
        visual_verifier = visual_verify_mod.SelectiveVisualVerifier(
            call_fn=visual_verify_fn, risk_call_fn=visual_risk_verify_fn,
            min_interval=0.0)

    def _finish_visual_result(res: dict, reason: str, frame: str | None = None) -> None:
        if not isinstance(res, dict):
            return
        visual_job["last_result"] = res
        status = str(res.get("status") or "")
        checked = bool(res.get("checked"))
        matches = res.get("matches") if res.get("matches") is not None else res.get("risk")
        _append_ui_event(
            ui_log, "visual_verify", reason=str(reason or ""),
            kind=str(res.get("kind") or ""), status=status,
            checked=checked, matches=str(matches or "unknown"),
            confidence=str(res.get("confidence") or "未知"),
            observation=str(res.get("observation") or res.get("evidence") or "")[:80],
            hint=str(res.get("hint") or res.get("summary") or "")[:80],
            latency_ms=int(res.get("latency_ms") or 0))
        if status in ("checked", "error") and (checked or status == "error"):
            try:
                if str(res.get("kind") or "") == "risk_verify" or reason == "risk_change":
                    _record_audit(
                        "patrol", "verify", title="风险画面复核",
                        summary=friendly_patrol_detail(
                            res.get("summary") or res.get("observation") or "",
                            fallback="画面核对暂时看不清")[:160],
                        meta={"reason": reason, "status": status,
                              "risk_before": res.get("risk_before"),
                              "risk_after": res.get("risk_after"),
                              "risk": res.get("risk"), "matches": res.get("matches"),
                              "consistent": res.get("consistent"),
                              "confidence": res.get("confidence"),
                              "evidence": str(res.get("evidence") or "")[:160],
                              "trigger": res.get("trigger")},
                        recipe_photo=False)
                else:
                    _record_audit(
                        "cook", "verify", title="步骤画面核对",
                        summary=friendly_patrol_detail(
                            res.get("hint") or res.get("observation") or "",
                            fallback="画面核对暂时看不清")[:160],
                        meta={"reason": reason, "status": status,
                              "dish": res.get("dish"), "idx": res.get("step_idx"),
                              "total": res.get("step_total"),
                              "matches": res.get("matches"),
                              "confidence": res.get("confidence"),
                              "observation": str(res.get("observation") or "")[:160],
                              "trigger": res.get("trigger")},
                        recipe_photo=False)
            except Exception:  # noqa: BLE001 — 审计失败不影响视觉验证结果
                pass
        # 画面明确不符/看不清时给一条短提示，不覆盖步骤大字。
        if status == "checked" and ui.page == "recipe" and str(matches or "") in (
                "no", "danger", "warn", "unknown"):
            raw_tip = str(res.get("hint") or res.get("observation")
                          or res.get("summary") or "").strip()
            tip = (friendly_patrol_detail(raw_tip, fallback="画面暂时看不清")
                   if raw_tip else "画面看不清")[:22]
            try:
                ui.set_notice(f"画面核对：{tip}", seconds=4.0)
            except Exception:  # noqa: BLE001
                pass

    def _action_verify_visual_async(payload: dict) -> dict:
        req = dict(payload or {})
        if visual_verifier is None:
            return {"checked": False, "status": "skipped",
                    "reason": "no_verifier", "matches": "unknown"}
        reason = str(req.get("reason") or req.get("trigger") or "")
        if reason not in agent_harness.KitchenAgentHarness.VERIFY_REASONS:
            return {"checked": False, "status": "skipped",
                    "reason": "reason_not_allowed", "matches": "unknown"}
        frame = req.get("frame") or req.get("frame_path")
        try:
            has_frame = bool(frame and Path(str(frame)).is_file())
        except OSError:
            has_frame = False
        if not has_frame:
            return {"checked": False, "status": "skipped",
                    "reason": "no_frame", "matches": "unknown"}
        t = visual_job.get("thread")
        if t is not None and t.is_alive():
            return {"checked": False, "status": "skipped",
                    "reason": "busy", "matches": "unknown"}
        now = time.time()
        if reason != "risk_change":
            key = (f"{req.get('dish') or ''}:{req.get('step_idx') or 0}:"
                   f"{str(req.get('step_text') or '')[:80]}:{req.get('trigger') or reason}")
            ivl = max(0.0, float(step_verify_min_interval or 0.0))
            if ivl > 0 and now - float(visual_job.get("step_last_ts") or -1e9) < ivl:
                return {"checked": False, "status": "skipped",
                        "reason": "duplicate" if key == visual_job.get("step_last_key")
                        else "cooldown", "matches": "unknown"}
            visual_job["step_last_ts"] = now
            visual_job["step_last_key"] = key

        def _run_one() -> dict:
            if reason == "risk_change":
                return visual_verifier.verify_risk(
                    str(frame),
                    risk_before=str(req.get("risk_before") or ""),
                    risk_after=str(req.get("risk_after") or "unknown"),
                    trigger="risk_change")
            return visual_verifier.verify_step(
                str(frame), dish=str(req.get("dish") or ""),
                step_idx=int(req.get("step_idx") or 0),
                step_total=int(req.get("step_total") or 0),
                step_text=str(req.get("step_text") or ""),
                trigger=reason)

        if not visual_verify_async:
            res = _run_one()
            _finish_visual_result(res, reason, frame=str(frame))
            return res

        def _job() -> None:
            try:
                out = _run_one()
            except Exception as e:  # noqa: BLE001 — 后台失败转结构化结果，不崩 UI
                out = {"checked": False, "status": "error",
                       "reason": "verifier_exception", "matches": "unknown",
                       "confidence": "未知", "observation": "",
                       "hint": "", "error": f"{type(e).__name__}: {e}"[:160]}
            visual_job["results"].put((out, reason, str(frame)))

        th = threading.Thread(target=_job, name="kitchen-visual-verify", daemon=True)
        visual_job["thread"] = th
        th.start()
        return {"checked": False, "status": "pending", "reason": "scheduled",
                "matches": "unknown", "trigger": reason}

    def _drain_visual_verify_results() -> int:
        drained = 0
        while True:
            try:
                out, reason, frame = visual_job["results"].get_nowait()
            except queue.Empty:
                break
            except Exception:  # noqa: BLE001
                break
            drained += 1
            _finish_visual_result(out, reason, frame=frame)
        t = visual_job.get("thread")
        if t is not None and not t.is_alive() and visual_job["results"].empty():
            visual_job["thread"] = None
        return drained

    def _harness_observe() -> agent_harness.SessionContext:
        dish = ""
        if ui.dishes:
            try:
                item = ui.dishes[min(max(0, ui.dish_idx), len(ui.dishes) - 1)]
                if isinstance(item, dict):
                    dish = str(item.get("name", "") or "")
            except Exception:  # noqa: BLE001
                dish = ""
        sm = ui.diet_summary if isinstance(ui.diet_summary, dict) else {}
        ings = (list(ui.pool.active_names()) if getattr(ui, "pool", None)
                else list(ui.ingredients or []))
        prefs = (ui.preferences.filters()
                 if getattr(ui, "preferences", None) is not None else {})
        exp = (ui.experience_summary
               if isinstance(ui.experience_summary, dict) else None)
        return agent_harness.SessionContext(
            page=str(ui.page or "patrol"), mode=str(state.mode or "home"),
            risk=str(getattr(ui, "risk", "") or "unknown"),
            acknowledged=bool(ui.acknowledged), alert_active=bool(ui.alert),
            alert_text=str(ui.alert or "")[:80], dish=dish,
            dish_idx=int(ui.dish_idx or 0), dishes_count=len(ui.dishes or []),
            cook_active=bool(ui.cook is not None and ui.cook_step),
            cook_idx=int(ui.cook_idx or 0), cook_total=int(ui.cook_total or 0),
            cook_done=bool(ui.cook is not None and getattr(ui.cook, "done", False)),
            step_text=str(ui.cook_step or "")[:200], ingredients=ings,
            pool_confirm=bool(ui.pool_confirm),
            recipe_confirmed=bool(ui.recipe_confirmed),
            pending_meal=bool(getattr(diet_ctrl, "_pending_log", None)),
            profile_members=list(diet_store.members() or []),
            profile_labels=[str(x) for x in (sm.get("profile_labels") or [])],
            meals_today=int(sm.get("meals", 0) or 0),
            gaps_today=[str(x) for x in (sm.get("gaps") or [])],
            preference_tags=[str(x) for x in (prefs.get("avoid_tags") or [])],
            preference_ingredients=[str(x) for x in
                                    (prefs.get("avoid_ingredients") or [])],
            experience_summary=(experience_memory.ExperienceMemory.format_summary(exp)
                                if exp else ""),
        )

    def _current_dish_name() -> str:
        if not ui.dishes:
            return ""
        try:
            item = ui.dishes[min(max(0, ui.dish_idx), len(ui.dishes) - 1)]
            return str(item.get("name", "") or "") if isinstance(item, dict) else ""
        except Exception:  # noqa: BLE001
            return ""

    def _harness_action_start_cook(payload: dict) -> dict:
        if not ui.dishes:
            return {"executed": False, "skipped": True, "reason": "no_dishes"}
        idx = payload.get("idx")
        if idx is not None:
            try:
                ui.dish_idx = max(0, min(len(ui.dishes) - 1, int(idx)))
            except (TypeError, ValueError):
                pass
        ui.cook = None
        ui.cook_step = ""
        ui.cook_idx = ui.cook_total = 0
        ui.cook_next()
        return {"executed": True, "dish": _current_dish_name(),
                "idx": int(ui.cook_idx or 0),
                "total": int(ui.cook_total or 0),
                "step": str(ui.cook_step or "")}

    def _harness_action_cook_next(payload: dict) -> dict:
        if not ui.dishes:
            return {"executed": False, "skipped": True, "reason": "no_dishes"}
        ui.cook_next()
        return {"executed": True, "dish": _current_dish_name(),
                "idx": int(ui.cook_idx or 0),
                "total": int(ui.cook_total or 0),
                "done": bool(ui.cook is not None and getattr(ui.cook, "done", False)),
                "step": str(ui.cook_step or "")}

    def _harness_action_log_meal(payload: dict) -> dict:
        text = str(payload.get("text") or "").strip()
        if not text:
            dish = str(payload.get("dish") or _current_dish_name()).strip()
            if not dish:
                return {"executed": False, "skipped": True, "reason": "no_dish"}
            text = f"记一下这顿 {dish}"
            servings = payload.get("servings")
            if servings:
                try:
                    text += f" {float(servings):g}人份"
                except (TypeError, ValueError):
                    pass
        prefs = (ui.preferences.filters()
                 if getattr(ui, "preferences", None) is not None else {})
        ings = list(ui.pool.active_names()) if getattr(ui, "pool", None) else []
        res = diet_ctrl.handle(
            text, current_dish=_current_dish_name(),
            cooking_done=bool(ui.cook is not None and getattr(ui.cook, "done", False)),
            ingredients=ings, preferences=prefs)
        changed = bool(res.get("changed"))
        if changed:
            _refresh_diet_view()
            try:
                _prefs = (ui.preferences.filters()
                          if getattr(ui, "preferences", None) is not None else None)
                ui.experience_summary = experience_store.refresh(preferences=_prefs)
            except Exception:  # noqa: BLE001 — 经验坏链不阻断记账
                pass
        return {"executed": True, "intent": res.get("intent"),
                "changed": changed, "reply": str(res.get("reply") or "")[:160],
                "log": res.get("log")}

    def _harness_action_gap_recommend(payload: dict) -> dict:
        ings = list(payload.get("ingredients") or (
            ui.pool.active_names() if getattr(ui, "pool", None) else []))
        prefs = (ui.preferences.filters()
                 if getattr(ui, "preferences", None) is not None else {})
        res = diet_ctrl.handle(
            "还能吃什么", current_dish=_current_dish_name(),
            ingredients=ings, preferences=prefs)
        return {"executed": True, "intent": res.get("intent"),
                "changed": bool(res.get("changed")),
                "reply": str(res.get("reply") or "")[:200]}

    def _harness_action_acknowledge_alert(payload: dict) -> dict:
        nonlocal state
        state = acknowledge(state, time.time())
        if on_state is not None:
            on_state(state)
        ui.alert = None
        ui.acknowledged = True
        ui.set_status("已确认：我在这里（90s 内降级）")
        src = str((payload or {}).get("source") or "harness")
        voice_ack = "好，记下了，我在这里。"
        ui.emit_feedback("ack", source=src, voice=voice_ack)
        _append_ui_event(ui_log, "ack")
        _record_audit("patrol", "ack", title="我在这里",
                      summary="用户确认在场，90 秒内降级",
                      meta={"mode": state.mode,
                            "feedback": ui.feedback_meta(
                                "ack", source=src, voice=voice_ack)},
                      recipe_photo=True)
        ui.render()
        return {"executed": True, "acknowledged": True, "mode": state.mode}

    def _refresh_experience(reason: str = "") -> dict | None:
        try:
            prefs = (ui.preferences.filters()
                     if getattr(ui, "preferences", None) is not None else None)
            sm = experience_store.refresh(preferences=prefs)
            ui.experience_summary = sm
            return sm
        except Exception as e:  # noqa: BLE001 — 坏链拒写并如实记录
            if not experience_store.verify().get("ok"):
                ui.experience_summary = None
            _append_ui_event(ui_log, "experience_refresh_failed",
                             reason=f"{type(e).__name__}", source=str(reason or ""))
            return None

    def _harness_remember_hook(payload: dict) -> dict:
        _append_ui_event(
            ui_log, "harness_cycle", kind=str(payload.get("kind") or ""),
            remembered=bool(payload.get("remembered")),
            actions=list(payload.get("actions") or []),
            verify_checked=int(payload.get("verify_checked") or 0),
            verify_issues=int(payload.get("verify_issues") or 0),
            available_actions=list(payload.get("available_actions") or []),
            action_views=dict(payload.get("action_views") or {}))
        return {"logged": True}

    harness = None
    if harness_enabled:
        harness = agent_harness.KitchenAgentHarness(
            observe_fn=_harness_observe,
            actions={
                "start_cook": _harness_action_start_cook,
                "cook_next": _harness_action_cook_next,
                "log_meal": _harness_action_log_meal,
                "gap_recommend": _harness_action_gap_recommend,
                "acknowledge_alert": _harness_action_acknowledge_alert,
            },
            verifier=visual_verifier,
            experience=experience_store,
            remember_fn=_harness_remember_hook)
        # 视觉动作在 board 上走单飞后台线程（VLM ~8.5s/帧不能阻塞 640×480 触摸/预览）
        harness.bind({"verify_visual": _action_verify_visual_async})
        _append_ui_event(
            ui_log, "harness_ready", loop=list(["observe", "decide", "act",
                                                "verify", "remember"]),
            actions=[a["name"] for a in harness.actions.describe()],
            has_verifier=bool(visual_verifier is not None),
            has_experience=True,
            visual_async=bool(visual_verify_async),
            public_actions=list(harness.PUBLIC_ACTIONS),
            available_actions=list(harness.available_actions()))

    def _harness_cycle(kind: str, **payload) -> dict | None:
        if harness is None:
            return None
        event = {"kind": str(kind or "")}
        event.update(payload)
        try:
            res = harness.run_cycle(event)
            for act_res in (res.get("actions") or []):
                if (act_res.get("action") == "remember_experience"
                        and act_res.get("ok")):
                    out = act_res.get("result") if isinstance(
                        act_res.get("result"), dict) else {}
                    sm = out.get("summary")
                    if isinstance(sm, dict):
                        ui.experience_summary = sm
                    elif out.get("error"):
                        _append_ui_event(ui_log, "experience_refresh_failed",
                                         reason=str(out.get("error"))[:80],
                                         source=str(kind or ""))
            return res
        except Exception as e:  # noqa: BLE001 — harness 异常不能拖垮主 UI
            _append_ui_event(ui_log, "harness_error", kind=str(kind or ""),
                             error=type(e).__name__)
            return None

    def _handle_hw_key_press() -> None:
        """顶部 USER/OK 键：亮屏/熄屏切换，不退出应用（不改 app.need_exit）。"""
        nonlocal manual_sleep
        now_k = time.time()
        if now_k - float(hw_key_pending["last_ts"] or 0.0) < 0.25:
            return
        hw_key_pending["last_ts"] = now_k
        page = str(getattr(ui, "page", "") or "")
        if power_state == "sleep":
            manual_sleep = False
            _user_activity("key")
            _append_ui_event(ui_log, "hw_key_toggle", action="wake", page=page)
        else:
            manual_sleep = True
            _activity("key")
            _set_power("sleep", "key")
            _append_ui_event(ui_log, "hw_key_toggle", action="sleep", page=page)

    while not need_exit() and (rounds == 0 or done < rounds):
        _persist_continuity()
        if hw_key_pending["presses"]:
            hw_key_pending["presses"] = 0
            _handle_hw_key_press()
        try:
            _today = diet_store.today()
            if _today != diet_day["date"]:
                # 跨零点：今日营养条切到新的一天（不删旧记录，30 天滚动保留）
                diet_day["date"] = _today
                _refresh_diet_view()
                _append_ui_event(ui_log, "diet_day_rollover", date=_today,
                                 meals_today=int((ui.diet_summary or {}).get("meals", 0) or 0))
                ui.render()
        except Exception:  # noqa: BLE001
            pass
        if exit_armed_until and time.time() > exit_armed_until:
            exit_armed_until = 0.0
            if ui.exit_confirm:
                ui.exit_confirm = False
                ui.set_status("待机")
                ui.render()
        _poll_cam_result()
        _drain_visual_verify_results()
        _drain_voice_queue()
        _tick_pending_omni_wake()
        _drain_omni_events()
        if (ui.omni_state and omni_session["id"] is not None
                and ui.omni_auto_return_sec > 0 and not handoff_req["app"]):
            _idle_s = time.time() - float(omni_session.get("last_activity")
                                           or time.time())
            _limit_s = (ui.omni_auto_return_sec if ui.omni_state == "active"
                        else max(ui.omni_auto_return_sec * 2.0, 15.0))
            if _idle_s > _limit_s:
                _ret_to = str(omni_session.get("return_page") or "patrol")
                _append_ui_event(ui_log, "omni_auto_return",
                                 returned_to=_ret_to,
                                 idle_s=round(_idle_s, 1))
                _return_from_voice_mode("auto_timeout", call_stop=True)
        if getattr(ui, "first_use_visible", False):
            if ui.omni_state:
                _mark_first_use_seen("voice_mode")
            elif (first_use_state["shown_at"]
                  and time.time() - first_use_state["shown_at"] > 20.0):
                _mark_first_use_seen("timeout")
                ui.render()
        _flush_deferred_patrol_voice()
        _maybe_reload_household()
        if handoff_req["app"]:
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            break
        # 先取触摸：有输入时跳过本轮巡检派发/实时预览整屏重绘，按压反馈直接落地，
        # 不再等 0.5s 预览节拍（板端按钮响应从 ~250–370ms 降到约 100–160ms）。
        pt = ui.consume_touch()
        if pt:
            _clear_pending_omni_wake()
        if pt and power_state != "active":
            _user_activity("touch")
            continue
        # 厨房计时承诺：主循环周期 tick 做菜会话里的计时器（到点只播报一次，幂等）。
        # 实时问答/手动录音期间不抢扬声器/麦克风；退出该状态后按真实墙钟补响。
        if ui.cook is not None and not ui.omni_state and not ui.voice_state:
            try:
                due_timers = ui.cook.tick()
                if due_timers:
                    _user_activity("cook_timer")
                    fired = [t.get("at") for t in due_timers
                             if isinstance(t, dict)
                             and t.get("kind") != "alarm"]
                    alarms = [t for t in due_timers
                              if isinstance(t, dict)
                              and t.get("kind") == "alarm"]
                    ui.emit_feedback("timer_due", source="cook_timer",
                                     voice="计时到了。")
                    if alarms:
                        _append_ui_event(
                            ui_log, "cook_alarm",
                            alarms=[t.get("id") for t in alarms],
                            fired=fired,
                            feedback="timer_due")
                        _record_audit(
                            "cook", "timer_due",
                            title="提醒到点",
                            summary="；".join(
                                str(t.get("voice") or "")[:80]
                                for t in alarms)[:160],
                            capture_photo=False,
                            meta={"alarms": [t.get("id") for t in alarms],
                                  "fired": fired,
                                  "feedback": ui.feedback_meta(
                                      "timer_due", source="cook_timer")})
                    if fired:
                        _append_ui_event(
                            ui_log, "cook_timer",
                            fired=fired,
                            feedback="timer_due")
                        _record_audit("cook", "timer_due", title="计时到点",
                                      summary=f"计时到点：{fired[:3]}",
                                      capture_photo=False,
                                      meta={"fired": fired,
                                            "feedback": ui.feedback_meta(
                                                "timer_due", source="cook_timer")})
                    _cook_push = (sinks or {}).get("cook_push") if isinstance(sinks, dict) else None
                    _cook_img = (getattr(ui, "live_frame", None)
                                 or getattr(ui, "recipe_frame", None)
                                 or getattr(cap, "frame", None))
                    notify_cook_reminders(ui.cook, due_timers, _cook_push,
                                          ui_log=ui_log, image_path=_cook_img)
            except Exception as e:  # noqa: BLE001 — 脏计时/异常不能打崩 UI 主循环
                _append_ui_event(ui_log, "cook_timer_error",
                                 error=f"{type(e).__name__}: {e}"[:120])
        # 巡检完成回收（主线程统一改 state / UI；worker 只做取帧+MVP 判定）
        job = patrol_job
        just_finished = False
        if job["thread"] is not None and not job["thread"].is_alive():
            just_finished = True
            job["thread"].join(timeout=0)
            job["thread"] = None
            err = job["error"]
            if err:
                _user_activity("patrol_failed")
                _append_ui_event(ui_log, "patrol_failed", error=str(err)[:120])
                _record_audit("patrol", "failed", title="巡检失败",
                              summary="巡检没成功，稍后会自动再确认",
                              photo=cap.frame or _audit_live_photo(),
                              meta={"error": str(err)[:240]})
                ui.set_status("巡检暂时没成功，稍后会自动再确认")
                done += 1
            else:
                report = job["result"] or {}
                nxt = report.pop("next_state", None)
                if nxt is not None:
                    # 保留巡检期间用户手动改的模式 / “我在这里”确认窗
                    if state.mode != job["spawn_mode"]:
                        nxt.mode = state.mode
                    nxt.acked_until = max(nxt.acked_until, state.acked_until)
                    state = nxt
                    if on_state is not None:
                        on_state(state)
                last_report = report
                manual_run = bool(job.get("manual"))
                no_new = bool(report.get("no_new_events")) and not manual_run
                if no_new:
                    # 同画面且判定结论未变化：保留上次屏显与审计，不重复告警/播报，
                    # 只把状态栏更新为「本轮无新事件」，避免静态画面刷屏刷日志。
                    if ui.page == "patrol":
                        ui.set_status("待机 · 本轮无新事件")
                else:
                    ui.set_report(report, frame=cap.frame, state=state)
                    risk = str(report.get("risk") or "unknown")
                    _prev_reported_risk = last_reported_risk["value"]
                    last_reported_risk["value"] = risk
                    # 安全告警/风险跃变必须唤醒屏幕；正常 safe 巡检和「持续同一风险」
                    # 的后续轮次在休眠中静默完成（否则 screen 永远 active 全帧率渲染）。
                    risk_changed = risk != _prev_reported_risk
                    new_alert = bool(job["alerts"])
                    if new_alert or (risk in ("warn", "danger", "unknown")
                                     and risk_changed):
                        _user_activity("patrol_alert" if new_alert else "patrol_risk")
                    if job["alerts"]:
                        ui.alert_sink(job["alerts"][-1])
                    if ui.page == "patrol":
                        ui.set_status("待机")
                    # 声光电屏反馈：只在风险等级跃变到 warn/danger/unknown 时触发，
                    # 避免持续 danger 每轮重复闪灯/响铃造成告警轰炸。
                    _risk_fb_meta = None
                    if risk in ("warn", "danger", "unknown") and risk != _prev_reported_risk:
                        _cue = feedback_mod.cue_for_risk(risk)
                        _fb_voice = friendly_patrol_summary(
                            report.get("summary") or "")[:80]
                        ui.emit_feedback(_cue, source="patrol", voice=_fb_voice)
                        _risk_fb_meta = ui.feedback_meta(
                            _cue, source="patrol", voice=_fb_voice)
                    risk_label = RISK_TEXT.get(risk, ("待判定",))[0]
                    details = []
                    for item in (report.get("detail") or [])[:6]:
                        if not isinstance(item, dict):
                            continue
                        details.append({
                            "target": item.get("target_label") or item.get("target_id") or "",
                            "normal": bool(item.get("normal")),
                            "summary": str(item.get("summary") or "")[:120],
                            "hazards": item.get("hazards", []),
                        })
                    _record_audit("patrol", "round",
                                  title=f"巡检 · {risk_label}" + (" · 手动" if manual_run else ""),
                                  summary=str(report.get("summary") or ""),
                                  photo=cap.frame or _audit_live_photo(),
                                  meta={"risk": risk,
                                        "abnormal": report.get("abnormal", []),
                                        "points": report.get("points"),
                                        "detail": details, "mode": job.get("spawn_mode"),
                                        "prefilter": report.get("prefilter"),
                                        "vlm_calls": report.get("vlm_calls"),
                                        "model_contrib": report.get("model_contrib"),
                                        "new_events": report.get("new_events"),
                                        "suppressed_events": report.get("suppressed_events"),
                                        "frame_unchanged": report.get("frame_unchanged"),
                                        "manual": manual_run,
                                        "feedback": _risk_fb_meta})
                    # 风险状态变化才触发按需画面复核（首轮 warn/danger 也算安全相关变化）
                    if ((_prev_reported_risk is not None and risk != _prev_reported_risk)
                            or (_prev_reported_risk is None and risk in ("warn", "danger"))):
                        _harness_cycle(
                            "risk_change",
                            frame=(cap.frame or getattr(ui, "live_frame", None)
                                   or getattr(ui, "frame_path", None)),
                            risk_before=str(_prev_reported_risk or "unknown"),
                            risk_after=risk, trigger="patrol")
                done += 1
            job.update({"result": None, "error": None, "alerts": [], "manual": False})
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            next_due = time.time() + max(0.0, _patrol_delay())
        _sample_ambient()
        _bg_patrol_page = ui.page != "patrol"
        _patrol_page_enabled = (
            ui.page == "patrol"
            or (background_patrol and (ui.page in ("recipe", "audit") or bool(ui.omni_state))))
        if (pt is None and time.time() >= next_due and _patrol_page_enabled
                and patrol_job["thread"] is None and not just_finished):
            if not _bg_patrol_page:
                ui.set_status("巡检中…")
                ui.render()
            cap.next_round()
            if _bg_patrol_page:
                # 烹饪页/Omni/复盘页后台巡检：在主线程复用实时台面帧（同一个相机源），
                # 不在巡检线程二次开相机/抢帧；抓不到帧就稍后重试，不打断当前页面。
                try:
                    _bg_frame = _live_grab()
                except Exception as e:  # noqa: BLE001
                    _bg_frame = None
                    _append_ui_event(ui_log, "patrol_bg_capture_failed",
                                     error=f"{type(e).__name__}: {e}"[:120])
                if not _bg_frame:
                    _append_ui_event(ui_log, "patrol_bg_frame_missing")
                    next_due = time.time() + min(max(1.0, interval), 5.0)
                    time.sleep(0.05)
                    continue
                cap.frame = _bg_frame
            spawn_mode = state.mode
            spawn_state = replace(state)
            alerts: list[str] = []

            def _queue_alert(msg, _alerts=alerts):
                _alerts.append(str(msg))
                return True

            wsinks = dict(sinks or {})
            if "screen_alert" in wsinks:
                wsinks["screen_alert"] = _queue_alert
            if "manual_confirm" in wsinks:
                wsinks["manual_confirm"] = _queue_alert
            # 巡检告警是安全播报：固定男声，即使巡检返回时用户已切到烹饪页
            if "voice_callout" in wsinks:
                _patrol_voice = interaction.wrap_spoken_sink(
                    _pin_voice_mode(wsinks["voice_callout"], "patrol"),
                    ledger, source="patrol_alert", mode="patrol")

                def _defer_patrol_voice_if_busy(msg, _fn=_patrol_voice):
                    # 正在念菜谱步骤/Omni 对话时，后台巡检告警先排队，别插进半句里。
                    if (ui.omni_state or ui.voice_state
                            or voice_playing["active"] or voice_play_lock.locked()
                            or not voice_out_q.empty()):
                        if len(deferred_patrol_voice) >= 8:
                            deferred_patrol_voice.pop(0)
                        deferred_patrol_voice.append(str(msg))
                        _append_ui_event(ui_log, "patrol_voice_deferred",
                                         text=str(msg)[:80])
                        return True
                    # 后台巡检告警也走统一播放护栏：暂停常驻监听、播放后留尾音，
                    # 否则板子会把自己念的「巡检提醒…」听成模式口令再回一句。
                    _record_tts_text(msg)
                    return _run_guarded_voice_play(_fn, msg)

                wsinks["voice_callout"] = _defer_patrol_voice_if_busy

            def _run_patrol(_state=spawn_state, _mode=spawn_mode, _sinks=wsinks):
                try:
                    patrol_job["result"] = patrol(
                        cap, analyze_fn, _sinks, log_path=log_path,
                        targets=targets, state=_state, mode=_mode,
                        local_probe_fn=local_probe_fn, prefilter=prefilter,
                        alert_gate=patrol_alert_gate,
                        event_gate=patrol_event_gate)
                except Exception as e:  # noqa: BLE001 — 巡检异常不能打崩 UI/预览
                    patrol_job["error"] = f"{type(e).__name__}: {e}"

            spawn_manual = bool(manual_patrol_pending)
            manual_patrol_pending = False
            patrol_job.update({"spawn_mode": spawn_mode, "alerts": alerts,
                               "result": None, "error": None,
                               "manual": spawn_manual})
            th = threading.Thread(target=_run_patrol, name="kitchen-patrol", daemon=True)
            patrol_job["thread"] = th
            th.start()
        # 实时台面预览：巡检页与烹饪页都刷新（不再只在烹饪页）；
        # 烹饪页画面变化时才在后台识别并入食材池，巡检页只预览不烧模型。
        if (pt is None and live_interval > 0 and time.time() >= next_live
                and power_state == "active" and ui.page != "audit"):
            try:
                frame = _live_grab()
                if frame:
                    ui.set_live_frame(frame, now=time.time())
                    discovery = (ui.page == "recipe" and not ui.recipe_confirmed
                                 and not (ui.cook is not None and ui.cook_step)
                                 and not ui.voice_state and not ui.omni_state
                                 and not voice_playing["active"]
                                 and voice_out_q.empty())
                    if discovery and (cam_worker["thread"] is None
                                      or not cam_worker["thread"].is_alive()):
                        _start_cam_recognize(frame)
                else:
                    ui.set_live_frame(None, now=time.time(), error="实时画面准备中…")
            except Exception as e:  # noqa: BLE001 — 抓帧失败保留上一帧、不崩循环
                print(f"[kitchen] 实时抓帧失败：{type(e).__name__}: {e}",
                      file=__import__("sys").stderr)
                ui.set_live_frame(None, now=time.time(),
                                  error="画面暂时不可用，稍后再看")
            # 抓帧/装帧期间如果用户已点屏，优先处理触摸，跳过本轮整屏重绘。
            if pt is None:
                pt = ui.consume_touch()
            if pt is None:
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
            next_live = time.time() + max(0.05, live_interval)
        if pt is None:
            pt = ui.consume_touch()
        if pt:
            was_inactive = power_state != "active"
            _user_activity("touch")
            if was_inactive:
                # 暗屏/休眠第一下只负责点亮，避免盲触误触按钮。
                continue
            if getattr(ui, "first_use_visible", False):
                _mark_first_use_seen("touch")
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            act = ui.hit(pt)
            if act is None:
                continue
            # 按压反馈：先画按下态 80ms 再执行动作
            ui.pressed = act
            ui.render()
            time.sleep(0.08)
            ui.pressed = None
            if act == "exit":
                if time.time() <= exit_armed_until:
                    _append_ui_event(ui_log, "exit")
                    break
                exit_armed_until = time.time() + 3.0
                ui.exit_confirm = True
                _append_ui_event(ui_log, "exit_armed")
                ui.set_status("再点一次「确认退出」返回 launcher（3 秒内）")
                ui.render()
                continue
            exit_armed_until = 0.0
            ui.exit_confirm = False
            if ui.omni_state and act == "tab_audit":
                _return_from_voice_mode("audit_tab", call_stop=True)
                ui.page = "audit"
                ui.reload_audit()
                _append_ui_event(ui_log, "page_view", page="audit", source="tab",
                                 layout=LAYOUT_VERSION)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act == "tab_audit":
                if ui.page != "audit":
                    ui.page = "audit"
                    ui.reload_audit()
                    _append_ui_event(ui_log, "page_view", page="audit", source="tab",
                                     layout=LAYOUT_VERSION)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act in ("audit_prev", "audit_next"):
                delta = 1 if act == "audit_prev" else -1
                ui.audit_step(delta)
                _append_ui_event(ui_log, "audit_step", direction=act, idx=ui.audit_idx)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act == "audit_filter":
                flt = ui.audit_cycle_filter()
                _append_ui_event(ui_log, "audit_filter", filter=flt)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act.startswith("audit_row:"):
                try:
                    row_idx = int(act.split(":", 1)[1])
                except (ValueError, IndexError):
                    continue
                picked = ui.audit_select(row_idx)
                if picked is not None:
                    _append_ui_event(ui_log, "audit_select", idx=row_idx,
                                     kind=picked.get("kind", ""))
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act.startswith("pool_chip:"):
                name = act.split(":", 1)[1]
                res = ui.toggle_pool_item(name)
                _append_ui_event(ui_log, "pool_item_toggle", name=name, active=res)
                _record_audit("pool", "toggle",
                              title=f"{'恢复' if res else '去掉'} {name}",
                              summary=f"当前 {len(ui.pool.active_names())} 样",
                              meta={"name": name, "active": bool(res),
                                    "excluded": ui.pool.excluded_names(),
                                    "active_list": ui.pool.active_names()},
                              recipe_photo=True)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if ui.omni_state and act in ("omni_stop", "tab_patrol",
                                          "tab_recipe", "voice_btn"):
                if act == "voice_btn":
                    continue
                if act == "omni_stop":
                    _return_from_voice_mode("button", call_stop=True)
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                    continue
                _target = "patrol" if act == "tab_patrol" else "recipe"
                _return_from_voice_mode("mode_tab", call_stop=True,
                                        target_page=_target)
                if _target == "recipe":
                    last_cam_sig["sig"] = None
                    last_cam_sig["frame"] = None
                    cam_worker["next_at"] = 0.0
                    cam_worker["empty_streak"] = 0
                    next_live = 0.0
                    _sync_pantry_from_file("voice_tab")
                _append_ui_event(ui_log, "page_view", page=_target,
                                 source="voice_mode_tab",
                                 layout=LAYOUT_VERSION)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act == "omni_stop":
                _return_from_voice_mode("button", call_stop=True)
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                continue
            if act == "voice_btn":
                if (getattr(ui, "voice_mode_button", False) and ui.omni_available
                        and callable(omni_start_fn) and not ui.voice_state):
                    _start_omni_session("button", "")
                else:
                    _voice_capture("voice_btn")
            elif act in ("tab_patrol", "tab_recipe"):
                page = "patrol" if act == "tab_patrol" else "recipe"
                if ui.page != page:
                    ui.page = page
                    ui.last_main_page = page
                    if page == "recipe":
                        last_cam_sig["sig"] = None
                        last_cam_sig["frame"] = None
                        cam_worker["next_at"] = 0.0
                        cam_worker["empty_streak"] = 0
                        next_live = 0.0
                        _sync_pantry_from_file("tab")
                        entries = getattr(ui, "audit_entries", [])
                        if (ui.resume_offer is not None and ui.cook is None
                                and not ui.dishes):
                            # 续做提示优先于食材本同步提示；共享食材本仍留在池里可核对
                            status = continuity.resume_status_line(ui.resume_offer)
                            ui.recipe_status = status
                            ui.set_notice(status, seconds=4.0)
                            _tab_age = continuity.resume_age(ui.resume_offer)
                            _append_ui_event(ui_log, "resume_offer_shown",
                                             has_cook=True,
                                             dish=((ui.resume_offer.get("cook") or {})
                                                   .get("snapshot") or {}).get("name", ""),
                                             idx=((ui.resume_offer.get("cook") or {})
                                                  .get("snapshot") or {}).get("idx", 0),
                                             source="tab",
                                             stale=bool(_tab_age.get("stale")),
                                             age_bucket=_tab_age.get("bucket", "unknown"))
                        elif (social.continuity_line(entries)
                                and not ui.pool.active_names()
                                and not ui.dishes and ui.cook is None):
                            ui.recipe_status = social.recipe_landing_status(entries)
                    _append_ui_event(ui_log, "page_view", page=page, source="tab",
                                     layout=LAYOUT_VERSION)
                ui.render()
            elif act == "patrol":
                _append_ui_event(ui_log, "patrol_manual")
                manual_patrol_pending = True
                next_due = 0.0
            elif act == "toggle_mode":
                mode = "away" if mode == "home" else "home"
                state.mode = mode
                ui.mode = mode
                if mode == "away":
                    _grace = max(1.0, float(state_mod.AWAY_RETURN_GRACE_SEC))
                    _msg = (f"好，已切到离开厨房模式。灶台还热的话，"
                            f"{_grace:g} 秒内没看到人回来，我就升级告警并喊你；"
                            "平时继续巡检，你不用守着屏幕。")
                    _notice = "已切到离开厨房模式 · 灶台仍盯着"
                    _cue_key = "mode_away"
                else:
                    _msg = ("好，回到在家模式。我就在灶台边守着，"
                            "有明火离人或异常会马上提醒你。")
                    _notice = "已切到在家模式 · 我继续盯着灶台"
                    _cue_key = "mode_home"
                ui.set_status(f"已切到{MODE_TEXT[mode]}")
                ui.set_notice(_notice, seconds=4.0)
                ui.emit_feedback(_cue_key, source="button", voice=_msg)
                _speak(_msg, "patrol")
                _append_ui_event(ui_log, "mode_toggle", mode=mode,
                                 feedback=_cue_key)
                _record_audit("patrol", "mode_toggle",
                              title=f"切到{MODE_TEXT[mode]}",
                              summary=f"手动切换：{MODE_TEXT[mode]}",
                              meta={"mode": mode,
                                    "feedback": ui.feedback_meta(
                                        _cue_key, source="button", voice=_msg)},
                              recipe_photo=True)
                ui.render()
            elif act == "ack":
                _ack_res = None
                if harness is not None:
                    _ack_res = harness.actions.dispatch(
                        "acknowledge_alert", {"source": "button"})
                if not (_ack_res and _ack_res.get("ok")):
                    state = acknowledge(state, time.time())
                    if on_state is not None:
                        on_state(state)
                    ui.alert = None
                    ui.acknowledged = True
                    ui.set_status("已确认：我在这里（90s 内降级）")
                    _ack_voice = "好，记下了，我在这里。"
                    ui.emit_feedback("ack", source="button", voice=_ack_voice)
                    _append_ui_event(ui_log, "ack")
                    _record_audit("patrol", "ack", title="我在这里",
                                  summary="用户确认在场，90 秒内降级",
                                  meta={"mode": state.mode,
                                        "feedback": ui.feedback_meta(
                                            "ack", source="button",
                                            voice=_ack_voice)},
                                  recipe_photo=True)
                _harness_cycle("ack", trigger="button")
                ui.render()
            elif act in ("pool_prev", "pool_next"):
                pages = ui.pool_page_count()
                delta = -1 if act == "pool_prev" else 1
                new_page = max(0, min(pages - 1, ui.pool_page + delta))
                if new_page != ui.pool_page:
                    ui.pool_page = new_page
                    _append_ui_event(ui_log, "pool_page",
                                     page=new_page + 1, pages=pages)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
            elif act == "recipe_edit_pool":
                ui.begin_pool_edit()
                next_live = 0.0
                _append_ui_event(ui_log, "pool_edit", items=len(ui.pool.all_names()))
                _record_audit("pool", "edit", title="改食材",
                              summary=f"回到核对 · {len(ui.pool.all_names())} 样",
                              meta={"ingredients": ui.pool.all_names(),
                                    "excluded": ui.pool.excluded_names()},
                              recipe_photo=True)
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
            elif act == "recipe_confirm":
                _confirm_and_recommend("button")
                continue
            elif act == "recipe_upload_btn":
                if not ui.upload_waiting:
                    if request_upload_fn is None and collect_upload_fn is None:
                        ui.recipe_status = "手机补图还没准备好——先用「随口说」告诉我还有哪些食材"
                        _append_ui_event(ui_log, "upload_unavailable")
                        ui.render()
                        continue
                    reason = (f"当前识别到 {len(ui.pool.active_names())} 样食材"
                              if ui.pool.active_names() else "台面暂未识别到食材")
                    dish_names = [str(d.get("name", "")) for d in ui.dishes[:4]
                                  if isinstance(d, dict)]
                    if request_upload_fn is not None:
                        try:
                            request_upload_fn(reason, dish_names)
                            _append_ui_event(ui_log, "upload_requested",
                                             reason=reason,
                                             ingredients=len(ui.pool.active_names()))
                        except Exception as e:  # noqa: BLE001 — 请求失败不假装已发
                            ui.upload_waiting = False
                            ui.recipe_status = social.upload_request_error_message()
                            _append_ui_event(ui_log, "upload_request_failed",
                                             error=type(e).__name__)
                            ui.render()
                            continue
                    if collect_upload_fn is None:
                        ui.upload_waiting = False
                        ui.recipe_status = "已请手机拍照，但板子还没接好收件箱——先用「随口说」补充食材"
                    else:
                        ui.upload_waiting = True
                        ui.recipe_status = "已发补图请求：手机拍冰箱/橱柜上传，好了点「收补图」"
                    _append_ui_event(ui_log, "upload_waiting")
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
                else:
                    if collect_upload_fn is None:
                        ui.upload_waiting = False
                        ui.recipe_status = "手机补图还没接好收件箱——先用「随口说」告诉我还有哪些食材"
                        ui.render()
                        continue
                    ui.recipe_busy = True
                    ui.recipe_status = "正在收手机补拍图并识别…"
                    ui.render()
                    try:
                        merged = collect_upload_fn(ui.pool.active_names())
                        if not isinstance(merged, dict):
                            merged = {}
                        recognized = [str(x).strip() for x in (merged.get("recognized") or [])
                                      if str(x).strip()]
                        sources = int(merged.get("sources", 0) or 0)
                        failed = int(merged.get("failed", 0) or 0)
                        if sources == 0 and not recognized:
                            ui.upload_waiting = True
                            ui.recipe_status = "还没收到新图——手机上传后再点「收补图」"
                            _append_ui_event(ui_log, "upload_empty")
                        elif recognized:
                            added = ui.add_ingredients(recognized, "phone")
                            ui.upload_waiting = False
                            ui.recipe_status = f"手机图并入 {len(recognized)} 样 · 核对后点「确认看推荐」"
                            if failed:
                                ui.recipe_status += f"（{failed} 张没看清）"
                            _append_ui_event(ui_log, "upload_merged", sources=sources,
                                             added=len(added), failed=failed,
                                             recognized=recognized, source="phone")
                            _record_audit("pool", "add",
                                          title=f"手机补图 · {len(recognized)} 样",
                                          summary="、".join(recognized[:8]),
                                          meta={"source": "phone", "sources": sources,
                                                "ingredients": recognized,
                                                "added": added, "failed": failed,
                                                "active": ui.pool.active_names(),
                                                **({"feedback": ui.feedback_meta(
                                                    "recognized", source="phone")}
                                                   if added else {})},
                                          recipe_photo=True)
                        else:
                            ui.upload_waiting = True
                            ui.recipe_status = (f"补拍图没看清（{failed} 张）——再拍一张，"
                                                "或点「随口说」")
                            _append_ui_event(ui_log, "upload_merge_failed", sources=sources,
                                             added=0, failed=failed)
                    except Exception as e:  # noqa: BLE001 — 合并失败如实显示，不崩 UI
                        ui.upload_waiting = True
                        ui.recipe_status = social.upload_merge_error_message()
                        _append_ui_event(ui_log, "upload_merge_failed",
                                         error=type(e).__name__)
                    ui.recipe_busy = False
                    ui.render()
                    if snapshot_path:
                        ui.snapshot(snapshot_path)
            elif act == "recipe_voice_btn":
                _voice_capture("recipe_voice_btn")
            elif act == "recipe_step":
                was_cook = ui.cook is not None and bool(ui.cook_step)
                was_done = bool(ui.cook and ui.cook.done)
                _cook_act = None
                if harness is not None:
                    _cook_act = harness.actions.dispatch("cook_next",
                                                          {"via": "button"})
                if not (_cook_act and _cook_act.get("ok")
                        and isinstance(_cook_act.get("result"), dict)
                        and _cook_act["result"].get("executed")):
                    ui.cook_next()
                dname = (str(ui.dishes[ui.dish_idx].get("name", ""))
                         if ui.dishes and isinstance(ui.dishes[ui.dish_idx], dict)
                         else "这道菜")
                if not ui.dishes:
                    _append_ui_event(ui_log, "recipe_step_blocked", reason="no_dishes")
                elif not was_cook:
                    _append_ui_event(ui_log, "recipe_start", dish=dname)
                    _record_audit("cook", "start", title=f"开始做 · {dname}",
                                  summary=ui.cook_step,
                                  meta={"dish": dname, "idx": ui.cook_idx,
                                        "total": ui.cook_total, "via": "button"},
                                  recipe_photo=True)
                elif was_done:
                    _append_ui_event(ui_log, "recipe_restart", idx=ui.cook_idx)
                    _record_audit("cook", "restart", title=f"再做一遍 · {dname}",
                                  summary=ui.cook_step,
                                  meta={"dish": dname, "idx": ui.cook_idx,
                                        "total": ui.cook_total, "via": "button"},
                                  recipe_photo=True)
                else:
                    _append_ui_event(ui_log, "recipe_next", idx=ui.cook_idx,
                                     total=ui.cook_total, done=bool(ui.cook and ui.cook.done))
                    done_now = bool(ui.cook and ui.cook.done)
                    _record_audit("cook", "done" if done_now else "step",
                                  title=(f"做好了 · {dname}" if done_now else
                                         f"{dname} · 第{ui.cook_idx}/{ui.cook_total}步"),
                                  summary=ui.cook_step,
                                  meta={"dish": dname, "idx": ui.cook_idx,
                                        "total": ui.cook_total, "via": "button",
                                        "done": done_now},
                                  recipe_photo=True)
                if ui.dishes:
                    _btn_done = bool(ui.cook and ui.cook.done)
                    _harness_cycle(
                        "user_done" if _btn_done else "step_change",
                        trigger=("button_start" if not was_cook
                                 else ("button_restart" if was_done
                                       else "button")),
                        dish=dname, step_idx=ui.cook_idx,
                        step_total=ui.cook_total, step_text=ui.cook_step,
                        frame=(getattr(ui, "live_frame", None)
                               or getattr(ui, "frame_path", None)))
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
            elif act == "recipe_repeat":
                ui.repeat_step()
                _append_ui_event(ui_log, "recipe_repeat", idx=ui.cook_idx)
                dname = (str(ui.dishes[ui.dish_idx].get("name", ""))
                         if ui.dishes and isinstance(ui.dishes[ui.dish_idx], dict)
                         else "这道菜")
                _record_audit("cook", "repeat", title=f"重做当前步骤 · {dname}",
                              summary=ui.cook_step,
                              meta={"dish": dname, "idx": ui.cook_idx,
                                    "total": ui.cook_total, "via": "button"},
                              recipe_photo=True)
                ui.render()
            elif act == "recipe_next_dish":
                ui.next_dish()
                if ui.dishes:
                    _speak(f"换到{ui.dishes[ui.dish_idx].get('name', '这道菜')}。")
                dname = (str(ui.dishes[ui.dish_idx].get("name", "")) if ui.dishes else "")
                _append_ui_event(ui_log, "recipe_switch_dish", idx=ui.dish_idx,
                                 dish=dname)
                _record_audit("select", "switch_dish",
                              title=f"换一道 · {dname}" if dname else "换一道",
                              summary=ui.recipe_status,
                              meta={"dish": dname, "idx": ui.dish_idx,
                                    "total": len(ui.dishes)},
                              recipe_photo=True)
                ui.render()
        if ui.omni_state and time.time() >= next_omni_render:
            ui.render()
            if snapshot_path:
                ui.snapshot(snapshot_path)
            next_omni_render = time.time() + 0.2
        if not manual_sleep:
            changed = power_policy.evaluate(time.time(), _power_block_reason())
            if changed == "active":
                reason = "blocked" if power_policy.blocked_reason else "auto"
                _set_power("active", reason)
            elif changed:
                _set_power(changed, "idle")
        if time.time() - _gc_watch["ts"] >= 30.0:
            # 2026-12-24 16min 采样：120s 周期内循环垃圾让 App RSS 从 88MB 涨到
            # 147MB、MemAvailable 最低跌到 37MB；30s 回收 + malloc_trim 把峰值
            # 压到约 100MB，避免低内存把 SSH/8770 一起拖死。
            _gc_watch["ts"] = time.time()
            try:
                gc.collect()
                # glibc 不一定会把 Python 释放的小对象页还给系统；板端 447MB
                # 内存紧，周期 trim 减少 RSS 爬升（macOS 测试环境无此符号，忽略）。
                __import__("ctypes").CDLL("libc.so.6").malloc_trim(0)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.05)
    try:
        if hw_key_obj is not None and hasattr(hw_key_obj, "close"):
            hw_key_obj.close()
    except Exception:  # noqa: BLE001 — 释放硬件键不能影响退出清理
        pass
    _persist_continuity()
    if power_state != "active":
        try:
            _set_power("active", "loop_exit")
        except Exception:
            pass
    if omni_session["id"] is not None and callable(omni_stop_fn):
        try:
            omni_stop_fn()
        except Exception:  # noqa: BLE001
            pass
    ui.voice_out = prev_voice_out
    if voice_out_thread is not None:
        # 用户已退出：清掉尚未开始的 backlog（不继续播报旧提示），再通知工作线程退出；
        # 正在播的一条允许自然收尾（不阻塞退出/资源释放）。
        dropped = 0
        while True:
            try:
                voice_out_q.get_nowait()
                dropped += 1
            except queue.Empty:
                break
            except Exception:  # noqa: BLE001
                break
        voice_out_q.put(None)
        if dropped:
            _append_ui_event(ui_log, "voice_out_dropped", count=dropped)
    if handoff_req["app"]:
        out = dict(last_report or {})
        out["handoff_app"] = handoff_req["app"]
        return out
    return last_report
