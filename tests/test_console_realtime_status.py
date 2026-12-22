#!/usr/bin/env python3
"""管理台：官方 logo/favicon 与实时连接/设备心跳状态回归。"""
from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen import console  # noqa: E402


class _Server:
    def __init__(self, data_dir, *, token="", now_fn=None):
        self.srv = console.make_server("127.0.0.1", 0, data_dir=data_dir,
                                       recipes_path=ROOT / "kitchen" / "recipes.json",
                                       now_fn=now_fn, token=token)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
            return r.status, r.headers, r.read()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_console_logo_is_real_brand_icon_and_realtime_link_markup(tmp_path):
    srv = _Server(tmp_path, now_fn=lambda: 1766380000.0)
    try:
        st, _, body = srv.get("/")
        html = body.decode("utf-8")
        assert st == 200
        # 页头使用官方透明底灶灵图标（base64 内嵌，无外链），不是橙色方块「灶」字占位
        assert '<div class="logo" aria-hidden="true">灶</div>' not in html
        assert 'class="logo"><img id="brandLogo" src="data:image/png;base64,' in html
        # 顶部胶囊为实时连接状态 + 2s 轮询；设备卡由实时心跳数据渲染
        assert "实时在线" in html and "/api/status" in html
        assert "setInterval(refreshStatus, 2000)" in html
        assert "deviceCardHtml" in html and "deviceMetric" in html
        # favicon 也是真实品牌 PNG（不再是 204 空图标）
        st, headers, fav = srv.get("/favicon.ico")
        assert st == 200 and fav[:8] == b"\x89PNG\r\n\x1a\n"
        assert "image/png" in (headers.get("Content-Type") or "")
    finally:
        srv.close()


def test_console_device_status_is_realtime_heartbeat_not_stale_power_label(tmp_path):
    now = 1766380000.0
    srv = _Server(tmp_path, now_fn=lambda: now)
    try:
        # 没有任何上电/心跳事件：等待心跳，而不是误报「待机/未连接」
        st, _, body = srv.get("/api/dashboard")
        assert st == 200
        dev = json.loads(body)["device"]
        assert dev["online"] is None and dev["state"] == "waiting"
        assert "未连接" not in dev["label"] and "待机" not in dev["label"]
        assert dev["realtime"] is True

        # 新鲜 board_state 心跳 + home 模式 → 在线 · 值守中，并给出心跳年龄
        (tmp_path / "board_state.json").write_text(json.dumps({
            "mode": "home", "stove_hot": 0.0, "person_present": True,
            "updated_ts": now - 2.0, "last_risk": "safe",
        }), encoding="utf-8")
        st, _, body = srv.get("/api/status")
        s = json.loads(body)
        assert st == 200 and s["ok"] is True and "now_time" in s
        dev = s["device"]
        assert dev["online"] is True and dev["state"] == "online"
        assert dev["label"] == "在线 · 值守中"
        assert dev["heartbeat_source"] == "board_state"
        assert abs(dev["heartbeat_age_sec"] - 2.0) < 0.2
        st, _, body = srv.get("/api/dashboard")
        assert json.loads(body)["device"]["online"] is True

        # away 模式实时反映离开厨房
        (tmp_path / "board_state.json").write_text(json.dumps({
            "mode": "away", "updated_ts": now - 1.0,
        }), encoding="utf-8")
        st, _, body = srv.get("/api/status")
        assert json.loads(body)["device"]["label"] == "在线 · 离开厨房"

        # 新鲜 power_sleep 事件 → 在线 · 休眠省电中（仍是连接在线）
        (tmp_path / "board_state.json").write_text(json.dumps({
            "mode": "home", "updated_ts": now - 60.0,
        }), encoding="utf-8")
        (tmp_path / "ui_events.jsonl").write_text(json.dumps({
            "ts": now - 3.0, "event": "power_sleep",
        }) + "\n", encoding="utf-8")
        st, _, body = srv.get("/api/status")
        dev = json.loads(body)["device"]
        assert dev["online"] is True and dev["label"] == "在线 · 休眠省电中"

        # 所有心跳都过期 → 离线，并带最后心跳时间（不会显示 待机/未连接）
        (tmp_path / "board_state.json").write_text(json.dumps({
            "mode": "home", "updated_ts": now - 500.0,
        }), encoding="utf-8")
        (tmp_path / "ui_events.jsonl").write_text(json.dumps({
            "ts": now - 500.0, "event": "power_sleep",
        }) + "\n", encoding="utf-8")
        st, _, body = srv.get("/api/status")
        dev = json.loads(body)["device"]
        assert dev["online"] is False and dev["state"] == "offline"
        assert dev["label"] == "离线" and "未连接" not in dev["label"]
        assert dev["heartbeat_time"] != "-" and dev["heartbeat_age_sec"] >= 499
    finally:
        srv.close()