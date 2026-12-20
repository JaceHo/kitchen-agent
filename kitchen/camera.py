#!/usr/bin/env python3
"""采集抽象层：任意来源的帧 → 符合红线的一帧。

来源三态同构（mimic 的关键一环）：dev 夹具图 / 板上 CPM Harness / 手机补拍。
红线（config.example 与 DEPLOY.md 同口径）：**送模型前压到 max_side ≤800**
（>2000px 本地推理实测 >120s）。压缩结果按内容哈希缓存，幂等可复跑。
"""
from __future__ import annotations

import base64
import hashlib
import os
import tempfile
import threading
from pathlib import Path

from PIL import Image, ImageOps

from . import settings

_MIME_BY_FORMAT = {
    "JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp",
    "GIF": "image/gif", "BMP": "image/bmp", "TIFF": "image/tiff",
}


def prepare_frame(src: str | Path, max_side: int | None = None,
                  cache_dir: str | Path | None = None) -> str:
    """返回可直接送模型的本地路径；超限等比压缩（LANCZOS），不改动原文件。

    EXIF 方向（探针 O3）：手机竖拍补拍图常是横向像素 + Orientation=6/8。
    先按 EXIF 旋正再判长边/压缩，且归一化输出不带旧方向标签——否则模型
    看到的是横躺的一桌菜。
    """
    p = Path(src)
    raw_side = max_side or settings.get("model.max_image_side", 800) or 800
    # 探针 Y5：配置误填 "0"/负数/字符串时旧实现要么 1×1 像素毁帧、要么 int()
    # 崩溃；非法值回落安全默认 800（送模型红线），不能静默送出废帧。
    try:
        side = int(raw_side)
    except (TypeError, ValueError, OverflowError):
        side = 800
    if side <= 0:
        side = 800
    with Image.open(p) as im0:
        try:
            orient = im0.getexif().get(274, 1)
        except Exception:
            orient = 1
        im = ImageOps.exif_transpose(im0) if orient not in (None, 1) else im0
        w, h = im.size
        if max(w, h) <= side and orient in (None, 1):
            return str(p)
        if max(w, h) > side:
            scale = side / max(w, h)
            im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                           Image.LANCZOS)
        im = im.convert("RGB")
    cache = Path(cache_dir) if cache_dir else Path(
        tempfile.gettempdir()) / "kitchen-agent-frames"
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    out = cache / f"{p.stem}_{key}_{side}.jpg"
    # 探针 H3：缓存文件存在 != 可用——上次进程写一半崩溃留下的 0 字节/坏图
    # 若只判 exists 会永久毒化（模型永远收坏帧）。校验可解码，并写临时文件
    # 后 os.replace 原子落位，避免并发读者撞上半写。
    if not _cache_frame_ok(out):
        tmp = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            im.save(tmp, format="JPEG", quality=88)   # 不带 EXIF：像素已旋正
            os.replace(tmp, out)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return str(out)


def _cache_frame_ok(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        with Image.open(path) as im:
            im.load()
        return True
    except Exception:
        return False


def frame_max_side(src: str | Path) -> int:
    with Image.open(src) as im:
        return max(im.size)


def image_mime(path: str | Path) -> str:
    """按真实文件格式给 data URI 的 MIME（小 PNG 不再被谎标成 image/jpeg）。"""
    try:
        with Image.open(path) as im:
            fmt = (im.format or "").upper()
        return _MIME_BY_FORMAT.get(fmt, "image/jpeg")
    except Exception:
        return "image/jpeg"


def image_data_url(path: str | Path, max_side: int | None = None,
                   cache_dir: str | Path | None = None) -> str:
    """统一图像入模口径：先压红线（≤800），再按真实格式拼 data URI。"""
    out = prepare_frame(path, max_side=max_side, cache_dir=cache_dir)
    b64 = base64.b64encode(Path(out).read_bytes()).decode()
    return f"data:{image_mime(out)};base64,{b64}"


def frame_signature(src: str | Path, size: int = 16) -> bytes:
    """取帧视觉签名（16×16 灰度）：用于实时台面判断「画面有没有变」。

    换角度/换食材会改变签名；同一静止画面不重复送 VLM，省调用也避免每轮刷屏。
    读图失败向上抛，由调用方决定是否降级（不阻断识别）。
    """
    n = max(4, int(size))
    with Image.open(src) as im:
        sig = im.convert("L").resize((n, n), Image.BILINEAR).tobytes()
    return sig


def signature_diff(a: bytes, b: bytes) -> float:
    """两张签名的平均绝对差（0–255）；长度不一致视为最大差异。"""
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / float(len(a))
