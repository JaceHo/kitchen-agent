#!/usr/bin/env python3
"""KitchenAgent 松果CAM 触屏 UI（480×640，2.4" 屏）。

为什么需要：launcher 打开的 App 不能只吐 console——要有可读状态卡、实拍画面、
最新判定与**触摸按钮**（立即巡检 / 切换在家-离家 / 我在这里 / 退出）。
所有绘制都用离屏 canvas（image.Image）渲染后 `disp.show(canvas)`，与官方
MiniCPM-V 应用同一套 maix API；`_maix` 可注入 fake 以便 dev 单测。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from . import board
from .patrol import KITCHEN_TARGETS, patrol
from .state import KitchenState, acknowledge

# 配色（与 DP.DEPLOY 里说明的深色卡片一致）
BG = (13, 18, 29)
CARD = (24, 32, 46)
FG = (244, 249, 255)
MUTED = (136, 150, 168)
ACCENT = (41, 174, 152)
BLUE = (110, 180, 255)
WARN = (255, 190, 60)
DANGER = (235, 84, 92)

RISK_TEXT = {
    "safe": ("安全", ACCENT),
    "warn": ("警告", WARN),
    "danger": ("危险", DANGER),
    "unknown": ("待判定", MUTED),
}
MODE_TEXT = {"home": "在家", "away": "离家"}


class KitchenUI:
    """设备触屏界面（状态卡 + 实拍预览 + 触摸按钮）。"""

    def __init__(self, _maix=None, font: str = board.BOARD_FONT, *,
                 app_need_exit: Callable[[], bool] | None = None):
        self._maix = _maix
        self.font = font
        self._need_exit = app_need_exit
        self._disp = None
        self._touch = None
        self._canvas = None
        self.w = 0
        self.h = 0
        self.mode = "home"
        self.risk = "unknown"
        self.summary = "等待第一次巡检…"
        self.detail: list[dict] = []
        self.status = "待机"
        self.alert: str | None = None
        self.frame_path: str | None = None
        self.last_ts = 0.0
        self.was_pressed = False
        self._fonts_ready = False
        self._colors: dict[tuple[int, int, int], object] = {}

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

    def _color(self, image, rgb):
        if self._maix is not None and not hasattr(image, "Color"):
            return rgb
        c = self._colors.get(rgb)
        if c is None:
            c = image.Color.from_rgb(*rgb)
            self._colors[rgb] = c
        return c

    # ------------------------------------------------------------ 数据更新
    def set_report(self, report: dict, *, frame: str | None = None,
                   state: KitchenState | None = None) -> None:
        self.risk = str(report.get("risk", "unknown") or "unknown")
        if self.risk not in RISK_TEXT:
            self.risk = "unknown"
        self.summary = str(report.get("summary", "") or "")
        self.detail = list(report.get("detail") or [])
        self.last_ts = float(report.get("ts") or time.time())
        if frame:
            self.frame_path = frame
        if state is not None:
            self.mode = state.mode

    def set_status(self, text: str) -> None:
        self.status = str(text or "")

    def alert_sink(self, msg: str) -> bool:
        self.alert = str(msg)
        self.render()
        return True

    # ------------------------------------------------------------ 布局与点击
    def button_rects(self) -> dict[str, tuple[int, int, int, int]]:
        """按钮热区（640×480 横屏实测；按屏幕宽动态算）。"""
        w, h = (self.w or 640), (self.h or 480)
        bw = (w - 32 - 24) // 3
        y = h - 98
        return {
            "exit": (w - 86, 8, 72, 36),
            "patrol": (16, y, bw, 74),
            "toggle_mode": (16 + bw + 12, y, bw, 74),
            "ack": (16 + 2 * (bw + 12), y, bw, 74),
        }

    def hit(self, point: tuple[int, int]) -> str | None:
        x, y = point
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

    # ------------------------------------------------------------ 渲染
    def _draw_text(self, c, image, x, y, text, rgb, *, scale=0.75,
                   max_chars=22, max_lines=3, line_h=None):
        color = self._color(image, rgb)
        lines = board._wrap_text(str(text or ""), max(4, int(max_chars)))[:max_lines]
        lh = line_h or int(28 * max(0.6, scale) + 2)
        for line in lines:
            c.draw_string(x, y, line, color, scale=scale)
            y += lh
        return y

    def render(self):
        if self._disp is None:
            self._ensure()
        image = self._modules()[1]
        c = self._canvas
        w, h = self.w, self.h
        c.draw_rect(0, 0, w, h, self._color(image, BG), thickness=-1)

        # 顶栏：标题 + 退出
        c.draw_string(16, 10, "KitchenAgent", self._color(image, FG), scale=0.9)
        ex, ey, ew, eh = self.button_rects()["exit"]
        c.draw_rect(ex, ey, ew, eh, self._color(image, DANGER), thickness=-1)
        c.draw_string(ex + 14, ey + 6, "退出", self._color(image, FG), scale=0.65)

        # 布局：左实拍预览 + 右状态/详情，底部告警条与 3 个触摸按钮（640×480 横屏）
        top = 52
        btn_y = h - 98
        band_y = btn_y - 44
        content_bottom = band_y - 8
        left_x = 16
        left_w = int((w - 48) * 0.52)
        left_h = int(left_w * 3 / 4)
        max_h = max(120, content_bottom - top)
        if left_h > max_h:
            left_h = max_h
            left_w = int(left_h * 4 / 3)
        right_x = left_x + left_w + 16
        right_w = w - 16 - right_x

        # 右：状态卡（风险 + 模式 + 摘要）
        risk_h = 112
        c.draw_rect(right_x, top, right_w, risk_h, self._color(image, CARD), thickness=-1)
        risk_label, risk_rgb = RISK_TEXT.get(self.risk, RISK_TEXT["unknown"])
        c.draw_string(right_x + 14, top + 10, risk_label, self._color(image, risk_rgb), scale=1.2)
        mode_txt = f"模式：{MODE_TEXT.get(self.mode, self.mode)}"
        c.draw_string(right_x + right_w - 102, top + 14, mode_txt, self._color(image, BLUE), scale=0.6)
        chars = max(12, int(right_w / 14))
        self._draw_text(c, image, right_x + 14, top + 58, self.summary, FG,
                        scale=0.64, max_chars=chars, max_lines=2, line_h=25)

        # 右：最新判定卡
        det_y = top + risk_h + 8
        det_h = max(70, content_bottom - det_y)
        c.draw_rect(right_x, det_y, right_w, det_h, self._color(image, CARD), thickness=-1)
        lines = []
        for d in self.detail[:3]:
            label = d.get("target_label") or d.get("target_id") or "目标"
            s = str(d.get("summary") or d.get("scene") or "")
            flag = "OK" if d.get("normal") else "!"
            lines.append(f"[{flag}] {label}：{s}")
        if not lines:
            lines = ["尚无判定结果"]
        y = det_y + 10
        for line in lines[:3]:
            self._draw_text(c, image, right_x + 12, y, line, MUTED, scale=0.58,
                            max_chars=max(12, int(right_w / 13)), max_lines=1)
            y += 30

        # 左下：实拍预览（4:3）
        c.draw_rect(left_x, top, left_w, left_h, self._color(image, CARD), thickness=-1)
        shown = False
        if self.frame_path and Path(self.frame_path).exists() and hasattr(image, "load"):
            try:
                img = image.load(str(self.frame_path))
                if img is not None:
                    c.draw_image(left_x, top, img.resize(left_w, left_h))
                    shown = True
            except Exception:  # noqa: BLE001 — 预览失败不拦巡检
                shown = False
        if not shown:
            c.draw_string(left_x + 42, top + left_h // 2 - 10,
                          "等待第一张实拍画面…", self._color(image, MUTED), scale=0.66)

        # 告警条 / 状态行
        if self.alert:
            c.draw_rect(16, band_y, w - 32, 40, self._color(image, DANGER), thickness=-1)
            c.draw_string(24, band_y + 6, str(self.alert)[:38], self._color(image, FG), scale=0.66)
        else:
            ts = time.strftime("%H:%M:%S", time.localtime(self.last_ts)) if self.last_ts else "--:--:--"
            c.draw_string(16, band_y + 8, f"{self.status} · 上次巡检 {ts}",
                          self._color(image, MUTED), scale=0.64)

        # 底部 3 个触摸按钮
        rects = self.button_rects()
        bx, by, bw, bh = rects["patrol"]
        c.draw_rect(bx, by, bw, bh, self._color(image, ACCENT), thickness=-1)
        c.draw_string(bx + 22, by + 22, "立即巡检", self._color(image, BG), scale=0.85)
        bx, by, bw, bh = rects["toggle_mode"]
        c.draw_rect(bx, by, bw, bh, self._color(image, BLUE), thickness=-1)
        toggle_txt = "切到离家" if self.mode != "away" else "切到在家"
        c.draw_string(bx + 22, by + 22, toggle_txt, self._color(image, BG), scale=0.85)
        bx, by, bw, bh = rects["ack"]
        c.draw_rect(bx, by, bw, bh, self._color(image, (55, 66, 78)), thickness=-1)
        c.draw_string(bx + 22, by + 22, "我在这里", self._color(image, FG), scale=0.85)

        self._disp.show(c)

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


def build_sinks(ui: KitchenUI, *, push: bool = True, voice: bool = True,
                log_fn: Callable[[str], None] = print):
    voc = board.VoiceSink() if voice else None
    sinks: dict[str, Callable[[str], object]] = {
        "screen_alert": ui.alert_sink,
        "manual_confirm": ui.alert_sink,
        "log_only": lambda msg: log_fn(f"<log_only> {msg}"),
        "voice_callout": (lambda msg: (log_fn(f"<voice_callout> {msg}"), bool(voc(msg)))[1])
        if voc is not None else (lambda msg: (log_fn(f"<voice_callout> {msg}"), True)[1]),
    }
    if push:
        sinks["push"] = board.make_push_sink()
    return sinks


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
                snapshot_path: str | None = None) -> dict:
    """前台交互主循环。

    rounds=0 表示常驻；每轮巡检前先把状态卡画成「巡检中…」，巡检完成后立即重绘；
    轮询触摸：立即巡检 / 切到在家-离家 / 我在这里（ack 开确认窗）/ 退出。
    """
    targets = list(targets or KITCHEN_TARGETS)
    state = state or KitchenState(mode=mode)
    state.mode = mode
    ui.mode = mode
    sinks = sinks if sinks is not None else build_sinks(ui)
    cap = _RoundCapture(capture_fn)
    need_exit = need_exit or (lambda: False)
    last_report: dict = {}
    done = 0
    next_due = 0.0
    ui.set_status("待机")
    ui.render()
    if snapshot_path:
        ui.snapshot(snapshot_path)

    while not need_exit() and (rounds == 0 or done < rounds):
        if True:
            if time.time() >= next_due:
                ui.set_status("巡检中…")
                ui.render()
                cap.next_round()
                report = patrol(cap, analyze_fn, sinks, log_path=log_path,
                                targets=targets, state=state, mode=mode)
                nxt = report.pop("next_state", None)
                if nxt is not None:
                    state = nxt
                    if on_state is not None:
                        on_state(state)
                last_report = report
                ui.set_report(report, frame=cap.frame, state=state)
                ui.set_status("待机")
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
                done += 1
                next_due = time.time() + max(0.0, interval)
        pt = ui.consume_touch()
        if pt:
            act = ui.hit(pt)
            if act == "exit":
                break
            if act == "patrol":
                next_due = 0.0
            elif act == "toggle_mode":
                mode = "away" if mode == "home" else "home"
                state.mode = mode
                ui.mode = mode
                ui.set_status(f"已切到{MODE_TEXT[mode]}")
                ui.render()
            elif act == "ack":
                state = acknowledge(state, time.time())
                if on_state is not None:
                    on_state(state)
                ui.set_status("已确认：我在这里（90s 内降级）")
                ui.render()
        time.sleep(0.05)
    return last_report