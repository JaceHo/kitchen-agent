#!/usr/bin/env python3
"""CRO v4 回归：边端设备 UI（640×480）+ 手机补拍上传站。

覆盖本轮审计发现的真实转化/可用性缺口：
1. 食材池 >8 样时旧 UI 只显示「还有 N 样未显示」且文字被 chips 压住，无法查看/处理；
   v4 改为 44×44 翻页键，两页都能看全、点掉后留在原位可恢复；
2. 做菜页计时只在语音里说「到点我叫你」，屏上不可见；v4 右侧显示倒计时/到点；
3. 巡检异常时主 CTA 仍是「立即巡检」且「我在这里」确认后红色告警条不消失；
   v4 异常时提升「我在这里」为主 CTA，确认后清横幅并恢复巡检主 CTA；
4. 记录页摘要单行截断；v4 两行显示；
5. 手机补拍页从「裸文件框+工程计数」改为三步任务、拍照入口、预览、上传后下一步、
   友好状态与可回溯历史（保留原有上传端点、口令与测试钩子）。
"""
from __future__ import annotations

import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys
sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import board_ui  # noqa: E402
from kitchen.photo_inbox import UPLOAD_PAGE  # noqa: E402
from kitchen.state import KitchenState  # noqa: E402
from tests.test_board_ui import _make_ui  # noqa: E402


def _press(rect):
    x, y, w, h = rect
    cx, cy = x + w // 2, y + h // 2
    return [(cx, cy, True), (cx, cy, False)]


def _loop(ui, tmp_path, *, need_exit=None, on_state=None, analyze_fn=None):
    board_ui.run_ui_loop(
        ui, lambda t: str(tmp_path / "missing.jpg"),
        analyze_fn or (lambda p: {"normal": True}),
        targets=[{"id": "stove", "label": "灶台"}],
        log_path=str(tmp_path / "events.jsonl"),
        state=KitchenState(mode="home"), mode="home", interval=999, rounds=0,
        sinks={"log_only": lambda m: None},
        need_exit=need_exit, on_state=on_state,
    )


def test_pool_paging_reaches_all_items_and_keeps_toggle_in_place(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "recipe"
    # IngredientPool 会过滤未知食材，这里用真实白名单食材并额外塞入池内键验证分页
    ui.pool.add(["西红柿", "鸡蛋", "豆腐", "青菜", "小葱", "土豆", "青椒", "洋葱"], "camera")
    ui.pool._order.extend(["胡萝卜", "蒜"])  # 模拟相机识别到 10 样（仅测试分页 UI）
    ui.pool._sources.setdefault("胡萝卜", {"camera"})
    ui.pool._sources.setdefault("蒜", {"camera"})
    ui.ingredients = ui.pool.active_names()
    ui.pool_confirm = True
    ui.render()

    assert ui.pool_page_count() == 2
    assert ui.pool_page == 0
    assert len(ui.pool_chip_rects()) == 8
    assert "胡萝卜" not in ui.pool_chip_rects()
    nav = ui.pool_nav_rects()
    assert set(nav) == {"pool_prev", "pool_next"}
    assert all(w >= 44 and h >= 44 for _, _, w, h in nav.values())
    assert all(x >= 396 for x, _, _, _ in nav.values())
    texts = [t[2] for t in ui._disp.last.texts]
    assert "1/2 页 · 点选去掉" in texts
    assert not any("还有 2 样未显示" in t for t in texts), "旧重叠提示必须移除"

    # 点「下页」翻到第 2 页，拿到第 9/10 样；再点「上页」回到第 1 页
    ui._touch.events = _press(nav["pool_next"])
    _loop(ui, tmp_path, need_exit=lambda: ui.pool_page == 1 and not ui._touch.events)
    assert ui.pool_page == 1
    chips2 = ui.pool_chip_rects()
    assert set(chips2) == {"胡萝卜", "蒜"}
    assert all(w >= 44 and h >= 44 for _, _, w, h in chips2.values())

    # 第 2 页点掉「蒜」：原位显示可恢复，不因重排跳走；再点恢复
    gi = ui.pool_chip_rects()["蒜"]
    assert ui.hit((gi[0] + 4, gi[1] + 4)) == "pool_chip:蒜"
    ui._touch.events = _press(gi)
    _loop(ui, tmp_path, need_exit=lambda: not ui._touch.events
          and ui.pool.is_excluded("蒜"))
    assert ui.pool.is_excluded("蒜")
    assert "蒜" in ui.pool_chip_rects(), "去掉的食材留在当前页原位，不跳页"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("已去掉·点恢复" in t for t in texts)

    # 点「上页」回到第 1 页
    nav2 = ui.pool_nav_rects()
    ui._touch.events = _press(nav2["pool_prev"])
    _loop(ui, tmp_path, need_exit=lambda: ui.pool_page == 0 and not ui._touch.events)
    assert ui.pool_page == 0 and len(ui.pool_chip_rects()) == 8

    ev = (tmp_path / "ui_events.jsonl").read_text(encoding="utf-8")
    assert '"pool_page"' in ev


def test_cook_page_shows_timer_countdown_and_fired_state(tmp_path):
    ui, _ = _make_ui(tmp_path)
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"j")
    dish = {
        "name": "炖萝卜汤", "mins": 12, "needs": ["萝卜"], "missing": [],
        "steps": ["加水下锅", "小火慢炖"], "timers": [{"at": 1, "sec": 300}],
    }
    ui.page = "recipe"
    ui.set_recipe(["萝卜"], [dish], frame=str(frame))
    ui.set_live_frame(str(frame), now=time.time())
    ui.cook_next()
    assert ui.cook is not None and ui.cook.idx == 1
    tv = ui.cook.timer_view()
    assert tv and tv["state"] == "running" and 290 <= tv["remaining"] <= 300

    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    timer_txt = [t for t in texts if re.match(r"^计时 \d+:\d\d$", t)]
    assert timer_txt, texts
    m, s = map(int, timer_txt[0].split()[1].split(":"))
    assert 4 <= m <= 5 and 0 <= s < 60

    # 无实时画面时（整宽大字卡）仍显示计时，不退回只在语音里报
    ui.live_frame = None
    ui.live_error = ""
    ui.render()
    texts_no_live = [t[2] for t in ui._disp.last.texts]
    assert any(re.match(r"^计时 \d+:\d\d$", t) for t in texts_no_live)

    # 到点后显示「计时到点」，不重复触发/不崩
    ui.live_frame = str(frame)
    ui.cook._t0 -= 400.0
    fired = ui.cook.tick()
    assert fired and fired[0]["at"] == 1
    assert ui.cook.timer_view()["state"] == "fired"
    ui.render()
    assert "计时到点" in [t[2] for t in ui._disp.last.texts]
    assert ui.cook.tick() == []


def test_patrol_danger_promotes_ack_and_clears_alert_after_confirm(tmp_path):
    ui, _ = _make_ui(tmp_path)
    ui.page = "patrol"
    ui.set_report({
        "ts": time.time(), "risk": "danger", "summary": "灶台明火离人，请立即查看",
        "detail": [{"target_label": "灶台", "normal": False, "summary": "检测到明火且无人"}],
    })
    ui.alert_sink("灶台明火离人，请立即查看")
    ui.render()
    c = ui._disp.last
    rects = ui.button_rects()

    def bg_of(key):
        rect = rects[key]
        for x, y, w, h, color in c.rects:
            if (x, y, w, h) == rect:
                return color
        return None

    # 异常态：主 CTA 是「我在这里」（绿色实心），「立即巡检」退为深底次按钮
    assert bg_of("ack") == board_ui.ACCENT
    assert bg_of("patrol") == board_ui.CARD_LIGHT

    # 点「我在这里」：红色告警条清除、状态栏显示已确认、主 CTA 回到立即巡检
    # 让自动巡检晚一点返回，确保断言发生在下一轮 report 覆盖状态之前。
    def slow_analyze(path):
        time.sleep(0.4)
        return {"normal": True}
    ui._touch.events = _press(rects["ack"])
    acked = {"v": False}
    _loop(ui, tmp_path, analyze_fn=slow_analyze,
          on_state=lambda s: acked.update(v=s.acked_until > 0),
          need_exit=lambda: acked["v"] and not ui._touch.events)
    assert ui.alert is None
    assert ui.acknowledged is True
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    assert any("已确认" in t for t in texts)
    c2 = ui._disp.last
    rects2 = ui.button_rects()

    def bg_of2(key):
        rect = rects2[key]
        for x, y, w, h, color in c2.rects:
            if (x, y, w, h) == rect:
                return color
        return None

    assert bg_of2("patrol") == board_ui.ACCENT
    assert bg_of2("ack") == board_ui.GREY

    # 新巡检结果到来后 acknowledged 复位，异常时再次提升确认键
    ui.set_report({"ts": time.time(), "risk": "warn", "summary": "灶台温度偏高",
                   "detail": []})
    assert ui.acknowledged is False
    ui.render()
    assert any(color == board_ui.ACCENT
               for x, y, w, h, color in ui._disp.last.rects
               if (x, y, w, h) == ui.button_rects()["ack"])


def test_audit_selected_summary_wraps_two_lines_without_truncation(tmp_path):
    ui, _ = _make_ui(tmp_path)
    log = audit_mod.AuditLog(tmp_path / "audit.jsonl")
    summary = "灶台明火离人，请立即查看；同时检测到锅具干烧，建议先关火再确认现场"
    log.record("patrol", "round", title="巡检 · 危险", summary=summary, photo=None,
               meta={"risk": "danger"})
    ui.set_audit_store(log.path)
    ui.page = "audit"
    ui.render()
    texts = [t[2] for t in ui._disp.last.texts]
    joined = "".join(texts)
    assert "巡检 · 危险" in joined
    assert "建议先关火再确认现场" in joined, f"长摘要不应被单行截断：{texts}"


def test_upload_page_cro_flow_hooks_and_legacy_contracts():
    page = UPLOAD_PAGE.replace("__TOKEN__", "tok123")
    # 原有自动化契约/上传协议不能丢
    assert 'type="file"' in page and "capture=" in page
    assert "/upload?name=" in page and "arrayBuffer" in page
    assert "TOKEN=\"tok123\"" in page and "__TOKEN__" not in page
    assert "上传照片" in page and "上传成功" in page
    assert "冰箱或橱柜" in page and "<h1>补拍上传</h1>" in page
    # CRO v4：三步任务、拍照入口、预览、成功下一步、友好状态、可回溯历史
    assert "拍照 / 选图" in page and "回板子点收补图" in page
    assert "拍冰箱 / 橱柜" in page and 'for="f"' in page
    assert "prevWrap" in page and "URL.createObjectURL" in page
    assert "已选好照片" in page and "重选" in page
    assert "已传到板子，还差一步" in page and "再拍一张" in page
    assert "板子收图状态" in page and "技术计数（排障用）" in page
    assert "已并入盘点的照片" in page and "已并入" in page
    assert "状态暂时读不到（不影响上传）" in page
    assert "AbortController" in page and "resetShot" in page
    # 历史列表不再把后端口令/哈希文件名直接拼进 innerHTML
    assert "textContent=nm" in page.replace(" ", "")
    assert "replace(/^[0-9a-f]{16}_/i,'')" in page
    assert "closeView()" in page and "viewerImg" in page
