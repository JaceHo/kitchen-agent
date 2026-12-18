#!/usr/bin/env python3
"""采集抽象层：任意来源的帧 → 符合红线的一帧。

来源三态同构（mimic 的关键一环）：dev 夹具图 / 板上 CPM Harness / 手机补拍。
红线（config.example 与 DEPLOY.md 同口径）：**送模型前压到 max_side ≤800**
（>2000px 本地推理实测 >120s）。压缩结果按内容哈希缓存，幂等可复跑。
"""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path

from PIL import Image

from . import settings


def prepare_frame(src: str | Path, max_side: int | None = None,
                  cache_dir: str | Path | None = None) -> str:
    """返回可直接送模型的本地路径；超限等比压缩（LANCZOS），不改动原文件。"""
    p = Path(src)
    side = int(max_side or settings.get("model.max_image_side", 800) or 800)
    with Image.open(p) as im0:
        w, h = im0.size
        if max(w, h) <= side:
            return str(p)
        im = im0.convert("RGB")
    scale = side / max(w, h)
    im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                   Image.LANCZOS)
    cache = Path(cache_dir) if cache_dir else Path(
        tempfile.gettempdir()) / "kitchen-agent-frames"
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    out = cache / f"{p.stem}_{key}_{side}.jpg"
    if not out.exists():
        im.save(out, quality=88)
    return str(out)


def frame_max_side(src: str | Path) -> int:
    with Image.open(src) as im:
        return max(im.size)
