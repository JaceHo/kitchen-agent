#!/usr/bin/env python3
"""CRO v6：手机补拍站大图自动压缩、处理中反馈与拍摄提示。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kitchen.photo_inbox import UPLOAD_PAGE  # noqa: E402


def test_upload_page_v6_compresses_large_photos_and_keeps_contracts():
    page = UPLOAD_PAGE.replace("__TOKEN__", "tok123")
    # 原有上传契约与 v4 CRO 钩子保留
    assert 'type="file"' in page and "capture=" in page
    assert "/upload?name=" in page and "arrayBuffer" in page
    assert "TOKEN=\"tok123\"" in page and "__TOKEN__" not in page
    assert "已传到板子，还差一步" in page and "重选" in page
    # v6：>2.5MB 走 canvas 压到最长边 1600px / JPEG 0.82，压缩结果优先上传
    assert "MAX_EDGE=1600" in page and "COMPRESS_OVER=2500000" in page
    assert "compressImage" in page and "createElement('canvas')" in page
    assert "drawImage" in page and "toBlob" in page and "'image/jpeg',0.82" in page
    assert "var f=chosen||(inp&&inp.files&&inp.files[0])" in page
    assert "pickSeq" in page and "seq!==pickSeq" in page
    assert "已压缩到 " in page and "已优化 " in page
    # v6：上传按钮处理中/重试文案，避免用户以为没点上
    assert "b.textContent='上传中…'" in page
    assert "textContent='重新上传'" in page
    # v6：拍摄指引与 12MB 兜底（压缩失败才拦截）
    assert "怎么拍更准" in page and "冰箱开门拍整层" in page and "橱柜拉开门拍一层" in page
    assert "自动压缩未成功" in page
