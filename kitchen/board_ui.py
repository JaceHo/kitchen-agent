#!/usr/bin/env python3
"""KitchenAgent 松果CAM 触屏 UI（640×480 横屏，2.4" 屏）。

两个页面：
- 巡检页（默认）：风险卡 + 实拍预览 + 最新判定 + 立即巡检/切到离家/我在这里；
- 菜谱页（顶部「菜谱」按钮进入）：今晚吃什么 · 灶台私厨 —— 拍一下盘点台面食材
  （MiniCPM-V → ingredients）→ 本地 158 道菜谱检索 top 菜 → 分步教学
  （CookSession.start/next）；按钮：拍一下盘点 / 开始·下一步 / 换一道。
所有绘制用离屏 canvas（image.Image）后 `disp.show(canvas)`；`_maix` 可注入 fake。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from . import board
from .cooking import CookSession
from .patrol import KITCHEN_TARGETS, patrol
from .state import KitchenState, acknowledge

# 配色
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
    """设备触屏界面（巡检页 + 菜谱页）。"""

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
        # 巡检页状态
        self.page = "patrol"            # patrol | recipe
        self.mode = "home"
        self.risk = "unknown"
        self.summary = "等待第一次巡检…"
        self.detail: list[dict] = []
        self.status = "待机"
        self.alert: str | None = None
        self.frame_path: str | None = None
        self.last_ts = 0.0
        # 菜谱页状态
        self.recipe_frame: str | None = None
        self.ingredients: list[str] = []
        self.dishes: list[dict] = []
        self.dish_idx = 0
        self.recipe_message = ""
        self.recipe_status = "点「拍一下盘点」识别台面食材"
        self.cook: CookSession | None = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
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

    # ------------------------------------------------------------ 菜谱页动作
    def set_recipe(self, ingredients: list, dishes: list, message: str = "",
                   frame: str | None = None) -> None:
        self.ingredients = [str(x) for x in (ingredients or [])]
        self.dishes = list(dishes or [])
        self.dish_idx = 0
        self.cook = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
        self.recipe_message = str(message or "")
        if frame:
            self.recipe_frame = frame
        if self.dishes:
            self.recipe_status = f"识别到 {len(self.ingredients)} 样食材，推荐 {len(self.dishes)} 道菜"
        elif self.ingredients:
            self.recipe_status = "没找到能做的菜"
        else:
            self.recipe_status = "没识别到食材，换个角度再拍"

    def next_dish(self) -> None:
        if not self.dishes:
            self.recipe_status = "还没有推荐——先「拍一下盘点」"
            return
        self.dish_idx = (self.dish_idx + 1) % len(self.dishes)
        self.cook = None
        self.cook_step = ""
        self.cook_idx = 0
        self.cook_total = 0
        self.recipe_status = (f"换到：{self.dishes[self.dish_idx].get('name', '')}"
                              f"（{self.dish_idx + 1}/{len(self.dishes)}）")

    def cook_next(self) -> None:
        if not self.dishes:
            self.recipe_status = "还没有推荐——先「拍一下盘点」"
            return
        dish = self.dishes[self.dish_idx]
        if self.cook is None:
            self.cook = CookSession(dish, {})
            self.cook.start()
        res = self.cook.next()
        if res.get("done"):
            self.cook_step = f"{dish.get('name', '')} 做好了，趁热吃。"
            self.cook_idx = self.cook_total = len(self.cook.steps)
            self.recipe_status = "完成"
        else:
            self.cook_total = len(self.cook.steps)
            self.cook_idx = self.cook.idx
            self.cook_step = self.cook.steps[self.cook.idx - 1] if self.cook.idx >= 1 else ""
            self.recipe_status = f"{dish.get('name', '')} · 第{self.cook_idx}/{self.cook_total}步"

    # ------------------------------------------------------------ 布局与点击
    def button_rects(self) -> dict[str, tuple[int, int, int, int]]:
        """按钮热区（640×480 横屏实测；按当前页面给不同底部按钮）。"""
        w, h = (self.w or 640), (self.h or 480)
        bw = (w - 32 - 24) // 3
        y = h - 98
        rects = {
            "exit": (w - 86, 8, 72, 36),
            "page": (w - 176, 8, 86, 36),       # 巡检 <-> 菜谱
        }
        if self.page == "recipe":
            rects.update({
                "recipe_scan": (16, y, bw, 74),
                "recipe_step": (16 + bw + 12, y, bw, 74),
                "recipe_next_dish": (16 + 2 * (bw + 12), y, bw, 74),
            })
        else:
            rects.update({
                "patrol": (16, y, bw, 74),
                "toggle_mode": (16 + bw + 12, y, bw, 74),
                "ack": (16 + 2 * (bw + 12), y, bw, 74),
            })
        return rects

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

    def _draw_button(self, c, image, rect, label, bg_rgb, fg_rgb):
        bx, by, bw, bh = rect
        c.draw_rect(bx, by, bw, bh, self._color(image, bg_rgb), thickness=-1)
        c.draw_string(bx + 22, by + 22, label, self._color(image, fg_rgb), scale=0.85)

    def _draw_preview(self, c, image, x, y, w, h, frame: str | None, placeholder: str):
        c.draw_rect(x, y, w, h, self._color(image, CARD), thickness=-1)
        if frame and Path(frame).exists() and hasattr(image, "load"):
            try:
                img = image.load(str(frame))
                if img is not None:
                    c.draw_image(x, y, img.resize(w, h))
                    return
            except Exception:  # noqa: BLE001
                pass
        c.draw_string(x + 30, y + h // 2 - 10, placeholder,
                      self._color(image, MUTED), scale=0.62)

    def _draw_topbar(self, c, image, title: str):
        w = self.w
        c.draw_string(16, 10, title, self._color(image, FG), scale=0.86)
        px, py, pw, ph = self.button_rects()["page"]
        label = "菜谱" if self.page == "patrol" else "巡检"
        c.draw_rect(px, py, pw, ph, self._color(image, BLUE), thickness=-1)
        c.draw_string(px + 20, py + 6, label, self._color(image, BG), scale=0.65)
        ex, ey, ew, eh = self.button_rects()["exit"]
        c.draw_rect(ex, ey, ew, eh, self._color(image, DANGER), thickness=-1)
        c.draw_string(ex + 14, ey + 6, "退出", self._color(image, FG), scale=0.65)

    # ------------------------------------------------------------ 渲染
    def render(self):
        if self._disp is None:
            self._ensure()
        image = self._modules()[1]
        c = self._canvas
        w, h = self.w, self.h
        c.draw_rect(0, 0, w, h, self._color(image, BG), thickness=-1)
        if self.page == "recipe":
            self._render_recipe(c, image, w, h)
        else:
            self._render_patrol(c, image, w, h)
        self._disp.show(c)

    def _render_patrol(self, c, image, w, h):
        self._draw_topbar(c, image, "KitchenAgent")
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

        risk_h = 112
        c.draw_rect(right_x, top, right_w, risk_h, self._color(image, CARD), thickness=-1)
        risk_label, risk_rgb = RISK_TEXT.get(self.risk, RISK_TEXT["unknown"])
        c.draw_string(right_x + 14, top + 10, risk_label, self._color(image, risk_rgb), scale=1.2)
        mode_txt = f"模式：{MODE_TEXT.get(self.mode, self.mode)}"
        c.draw_string(right_x + right_w - 102, top + 14, mode_txt, self._color(image, BLUE), scale=0.6)
        chars = max(12, int(right_w / 14))
        self._draw_text(c, image, right_x + 14, top + 58, self.summary, FG,
                        scale=0.64, max_chars=chars, max_lines=2, line_h=25)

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

        self._draw_preview(c, image, left_x, top, left_w, left_h, self.frame_path,
                           "等待第一张实拍画面…")

        if self.alert:
            c.draw_rect(16, band_y, w - 32, 40, self._color(image, DANGER), thickness=-1)
            c.draw_string(24, band_y + 6, str(self.alert)[:38], self._color(image, FG), scale=0.66)
        else:
            ts = time.strftime("%H:%M:%S", time.localtime(self.last_ts)) if self.last_ts else "--:--:--"
            c.draw_string(16, band_y + 8, f"{self.status} · 上次巡检 {ts}",
                          self._color(image, MUTED), scale=0.64)

        rects = self.button_rects()
        toggle_txt = "切到离家" if self.mode != "away" else "切到在家"
        self._draw_button(c, image, rects["patrol"], "立即巡检", ACCENT, BG)
        self._draw_button(c, image, rects["toggle_mode"], toggle_txt, BLUE, BG)
        self._draw_button(c, image, rects["ack"], "我在这里", (55, 66, 78), FG)

    def _render_recipe(self, c, image, w, h):
        self._draw_topbar(c, image, "今晚吃什么 · 灶台私厨")
        top = 52
        btn_y = h - 98
        band_y = btn_y - 44
        content_bottom = band_y - 8
        left_x = 16
        left_w = int((w - 48) * 0.52)
        left_h = int(left_w * 3 / 4)
        max_h = max(100, content_bottom - top - 56)
        if left_h > max_h:
            left_h = max_h
            left_w = int(left_h * 4 / 3)
        right_x = left_x + left_w + 16
        right_w = w - 16 - right_x

        # 左：菜谱帧 + 识别到的食材
        self._draw_preview(c, image, left_x, top, left_w, left_h,
                           self.recipe_frame or self.frame_path,
                           "点「拍一下盘点」拍台面")
        ing_txt = "食材：" + ("、".join(self.ingredients) if self.ingredients else "（未识别）")
        self._draw_text(c, image, left_x, top + left_h + 8, ing_txt, FG,
                        scale=0.64, max_chars=max(12, int(left_w / 15)), max_lines=2, line_h=24)

        # 右上：推荐菜（top4，显示前 2 + 当前选中）
        rec_h = 128
        c.draw_rect(right_x, top, right_w, rec_h, self._color(image, CARD), thickness=-1)
        if self.dishes:
            cur = self.dishes[self.dish_idx]
            name = str(cur.get("name", ""))
            mins = cur.get("mins", "")
            missing = cur.get("missing") or []
            c.draw_string(right_x + 12, top + 8,
                          f"推荐 {self.dish_idx + 1}/{len(self.dishes)}：{name}",
                          self._color(image, ACCENT), scale=0.82)
            meta = f"约{mins}分钟" + (f" · 缺：{'、'.join(map(str, missing))}" if missing else " · 食材齐")
            self._draw_text(c, image, right_x + 12, top + 42, meta, MUTED,
                            scale=0.6, max_chars=max(12, int(right_w / 13)), max_lines=1)
            others = [d.get("name", "") for i, d in enumerate(self.dishes[:3])
                      if i != self.dish_idx]
            if others:
                self._draw_text(c, image, right_x + 12, top + 74,
                                "备选：" + " / ".join(map(str, others)), MUTED,
                                scale=0.58, max_chars=max(12, int(right_w / 12)), max_lines=2,
                                line_h=22)
            needs = cur.get("needs") or cur.get("needs_raw") or []
            if needs:
                c.draw_string(right_x + 12, top + 104,
                              "需要：" + "、".join(map(str, needs))[:24],
                              self._color(image, MUTED), scale=0.55)
        else:
            c.draw_string(right_x + 12, top + 10, "今晚吃什么？", self._color(image, ACCENT), scale=0.85)
            self._draw_text(c, image, right_x + 12, top + 46,
                            self.recipe_message or "点左下「拍一下盘点」，看台面现有食材能做什么。",
                            MUTED, scale=0.6, max_chars=max(12, int(right_w / 13)), max_lines=3,
                            line_h=24)

        # 右下：分步教学卡
        st_y = top + rec_h + 8
        st_h = max(70, content_bottom - st_y)
        c.draw_rect(right_x, st_y, right_w, st_h, self._color(image, CARD), thickness=-1)
        if self.cook is not None and self.cook_step:
            c.draw_string(right_x + 12, st_y + 8,
                          f"第 {self.cook_idx}/{self.cook_total} 步",
                          self._color(image, WARN), scale=0.66)
            self._draw_text(c, image, right_x + 12, st_y + 36, self.cook_step, FG,
                            scale=0.62, max_chars=max(12, int(right_w / 13)), max_lines=3,
                            line_h=24)
        else:
            self._draw_text(c, image, right_x + 12, st_y + 12,
                            "选好菜后点「开始教学」，再点「下一步」逐步跟做。",
                            MUTED, scale=0.58, max_chars=max(12, int(right_w / 13)),
                            max_lines=3, line_h=23)

        # 状态条
        c.draw_string(16, band_y + 8, self.recipe_status[:40],
                      self._color(image, MUTED), scale=0.64)

        rects = self.button_rects()
        step_label = "开始教学" if self.cook is None else ("再来一次" if self.cook.done else "下一步")
        self._draw_button(c, image, rects["recipe_scan"], "拍一下盘点", ACCENT, BG)
        self._draw_button(c, image, rects["recipe_step"], step_label, BLUE, BG)
        self._draw_button(c, image, rects["recipe_next_dish"], "换一道", (55, 66, 78), FG)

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
                snapshot_path: str | None = None,
                recognize_fn: Callable[[str], dict] | None = None,
                recommend_fn: Callable[[list], dict] | None = None) -> dict:
    """前台交互主循环（巡检页 + 菜谱页）。"""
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

    def _recognize(frame: str) -> dict:
        if recognize_fn is not None:
            return recognize_fn(frame)
        from kitchen import cooking
        return cooking.recognize_ingredients(frame)

    def _recommend(ing: list) -> dict:
        if recommend_fn is not None:
            return recommend_fn(ing)
        from kitchen import cooking
        return cooking.recommend_or_tell(ing, top_k=4)

    ui.set_status("待机")
    ui.render()
    if snapshot_path:
        ui.snapshot(snapshot_path)

    while not need_exit() and (rounds == 0 or done < rounds):
        if time.time() >= next_due and ui.page == "patrol":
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
            if act == "page":
                ui.page = "recipe" if ui.page == "patrol" else "patrol"
                ui.render()
            elif act == "patrol":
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
            elif act == "recipe_scan":
                ui.recipe_status = "正在拍台面 + 识别食材…"
                ui.render()
                try:
                    cap.next_round()
                    frame = cap(targets[0] if targets else {"id": "counter"})
                    res = _recognize(frame)
                    ing = res.get("ingredients", []) if isinstance(res, dict) else []
                    rec = _recommend(ing)
                    dishes = rec.get("dishes", []) if isinstance(rec, dict) else []
                    msg = rec.get("message", "") if isinstance(rec, dict) else ""
                    ui.set_recipe(ing, dishes, msg, frame=frame)
                except Exception as e:  # noqa: BLE001 — 识别失败如实显示，不崩 UI
                    ui.recipe_status = f"盘点失败：{type(e).__name__}"
                ui.render()
                if snapshot_path:
                    ui.snapshot(snapshot_path)
            elif act == "recipe_step":
                ui.cook_next()
                ui.render()
            elif act == "recipe_next_dish":
                ui.next_dish()
                ui.render()
        time.sleep(0.05)
    return last_report