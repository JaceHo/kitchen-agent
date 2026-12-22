#!/usr/bin/env python3
"""CRO v7：手机状态卡区分「待收」与「已并入」，并显示待收缩略图。

旧行为：status.pending 是收件箱文件数（含已消费留档），手机端拿它判断，
板子 collect 后仍永远显示「已收到 N 张，等板子收图」。v7 新增 waiting /
waiting_rows 给手机端，同时保留 pending 的既有文件计数契约。
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen.photo_inbox import PhotoInbox, UPLOAD_PAGE  # noqa: E402


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (80, 140, 90)).save(buf, format="PNG")
    return buf.getvalue()


def test_status_waiting_clears_after_collect_and_keeps_pending_contract(tmp_path):
    box = PhotoInbox(tmp_path / "inbox")
    res = box.receive(_png(), "fridge.png")
    assert res["ok"] and not res["duplicate"]

    before = box.status()
    assert before["pending"] == 1  # 旧契约：收件箱文件数
    assert before["waiting"] == 1  # 真实待板子收图数
    assert len(before["waiting_rows"]) == 1
    row = before["waiting_rows"][0]
    assert row["photo"] and row["name"] == row["photo"] and row["ts"] > 0

    paths = box.collect()
    assert len(paths) == 1
    after = box.status()
    assert after["pending"] == 1      # 文件留档仍在（不破坏 stats/selftest）
    assert after["waiting"] == 0      # 但手机端不再误报「等板子收图」
    assert after["waiting_rows"] == []
    assert after["merged"] == 1 and after["consumed"] == 1


def test_upload_page_v7_uses_waiting_and_renders_pending_thumbnails():
    page = UPLOAD_PAGE.replace("__TOKEN__", "tok123")
    assert "waiting_rows" in page and "j.waiting!==undefined" in page
    assert "id=\"waitWrap\"" in page and "id=\"waitRows\"" in page
    assert "等板子点「收补图」就记进食材本（点图看大图）" in page
    assert "function renderPending(rows)" in page
    assert "renderPending(j.waiting_rows||[])" in page
    assert "renderPending([])" in page
    # 仍走 /photo/ 并带 token；安全用 DOM API
    assert "'/photo/'+encodeURIComponent(x.photo)+pq" in page
    assert "img.alt='等板子收下的照片'" in page
    assert "TOKEN=\"tok123\"" in page
