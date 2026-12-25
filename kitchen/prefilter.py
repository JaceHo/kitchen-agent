#!/usr/bin/env python3
"""轻量预筛：低变化帧跳过完整 VLM 推理（学 S1 燎原奖韦东东「720→60 次/天」的降本公式）。

实现 = 16x16 灰度帧差（Pillow，Mac dev 与板端预装环境都可用）；预筛只决定
「这一帧要不要进 VLM」，不决定最终风险结论：
- 首帧 / 读帧失败 / 上一判定 unknown → 必分析（fail-open，不拿省调用换漏检）；
- 画面静止 → 复用上一轮判定，状态机仍按真实时间推进（灶热衰减、宽限升级不变）；
- 复用有上限（默认 max_reuse_sec=60s）：即使画面静止，到期也必须重新分析，
  避免慢沸腾/蒸汽/小火焰长期低于 16×16 阈值时复用旧 normal 判定；
- 画面变化（人进出、火点开/关）→ 必须重新分析。

`kitchen/prefilter.py::call_budget` 仍保留原口径，给 EVAL 写可复算降本读数。
"""
from __future__ import annotations

import io
import math
import time
from pathlib import Path


def _load_image(frame):
    """把路径 / bytes / bytearray / PIL Image 归一成 PIL.Image（灰度）。"""
    from PIL import Image

    if isinstance(frame, Image.Image):
        im = frame
    elif isinstance(frame, (bytes, bytearray)):
        im = Image.open(io.BytesIO(bytes(frame)))
    elif isinstance(frame, (str, Path)):
        im = Image.open(frame)
    else:
        raise TypeError(f"unsupported frame type: {type(frame).__name__}")
    return im.convert("L")


def frame_signature(frame, size: int = 16) -> bytes:
    """帧指纹 → size×size 灰度字节向量（0–255）。读帧失败向上抛，由预筛 fail-open。"""
    from PIL import Image

    n = max(4, int(size))
    with _load_image(frame) as im:
        return im.resize((n, n), Image.BILINEAR).tobytes()


def signature_diff(a: bytes | None, b: bytes | None) -> float:
    """两张帧指纹的平均绝对差（0–255 灰度级）；空/长度不一致视为最大差异。"""
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / float(len(a))


# 兼容旧调用：标量指纹 → [0,1]（均值），仅作诊断/占位，不用于真实帧差预筛。
def frame_signature_scalar(frame) -> float:
    from PIL import Image

    with _load_image(frame) as im:
        im = im.resize((32, 32), Image.BILINEAR)
        hist = im.histogram()
    total = sum(hist) or 1
    mean = sum(i * c for i, c in enumerate(hist)) / float(total)
    return max(0.0, min(1.0, mean / 255.0))


def should_analyze(prev_sig: float | None, cur_sig: float,
                   threshold: float = 0.08) -> bool:
    """标量版本：首帧必分析；帧差超过阈值才分析（有动静 = 值得推理）。

    探针 Y3：NaN/Inf 指纹（空帧求均值除零等）或 NaN 阈值让 abs(...) > threshold
    恒为 False → 预筛永久跳过后续帧，省成本变成漏检。未知/非有限一律分析。
    """
    if prev_sig is None:
        return True
    try:
        prev, cur, th = float(prev_sig), float(cur_sig), float(threshold)
    except (TypeError, ValueError, OverflowError):
        return True
    if not (math.isfinite(prev) and math.isfinite(cur)):
        return True
    if not math.isfinite(th) or th < 0:
        return True
    return abs(cur - prev) > th


class PrefilterState:
    """跨轮次帧差预筛状态（由 board_run / board_ui 持有；线程内串行使用）。

    lookup()：返回可复用旧判定 dict 则跳过本轮 VLM；返回 None 表示必须分析。
    不修改传入的 cached verdict；调用方拿到的是浅拷贝。
    """

    def __init__(self, threshold: float = 6.0, enabled: bool = True, size: int = 16,
                 max_reuse_sec: float = 60.0, clock=None,
                 unknown_retry_sec: float = 0.0):
        try:
            th = float(threshold)
        except (TypeError, ValueError, OverflowError):
            th = 6.0
        self.threshold = th if math.isfinite(th) and th >= 0 else 6.0
        self.enabled = bool(enabled)
        self.size = max(4, int(size))
        try:
            mr = float(max_reuse_sec)
        except (TypeError, ValueError, OverflowError):
            mr = 60.0
        self.max_reuse_sec = mr if math.isfinite(mr) and mr >= 0 else 60.0
        try:
            ur = float(unknown_retry_sec)
        except (TypeError, ValueError, OverflowError):
            ur = 0.0
        self.unknown_retry_sec = ur if math.isfinite(ur) and ur >= 0 else 0.0
        self.enabled = bool(enabled)
        self._clock = clock or time.monotonic
        self._sigs: dict[str, bytes] = {}
        self._verdicts: dict[str, dict] = {}
        self._saved_at: dict[str, float] = {}
        self._total = 0
        self._analyzed = 0
        self._skipped = 0
        self._forced_max_age = 0
        self._unknown_reused = 0
        self.last_forced: dict | None = None
        # 最近一次 lookup 的帧差探针（即使判定 unknown 也提供同帧证据，供静默去重）。
        self.last_probe: dict | None = None

    def _is_unknown(self, v: dict) -> bool:
        if v.get("_error"):
            return True
        if v.get("confidence") == "未知":
            return True
        return str(v.get("summary", "") or "").startswith(
            ("判定失败", "解析失败", "JSON 损坏", "采集/判定失败"))

    def lookup(self, key: str, frame) -> dict | None:
        """决定本轮是否复用；复用返回带 _prefilter 标注的旧判定副本。

        last_probe 记录本轮与上一帧的差异（diff/same_frame/had_prev），即使
        上一判定 unknown 未复用也会填写，让巡检层区分「同画面重复失败」与
        「画面真的变了」。unknown_retry_sec>0 时，同画面上的 unknown 判定在
        冷却窗内复用（避免每轮重复烧 VLM/刷同一错误），到期再探测一次；
        默认 0 保持旧契约：unknown/error 永不缓存。
        """
        self.last_forced = None
        self.last_probe = None
        if not self.enabled:
            return None
        self._total += 1
        try:
            cur = frame_signature(frame, size=self.size)
        except Exception:                 # noqa: BLE001 — 帧读不到一律分析（fail-open）
            self.last_probe = {
                "key": key, "frame_ok": False, "had_prev": False,
                "same_frame": None, "diff": None, "threshold": self.threshold,
            }
            self._analyzed += 1
            return None
        prev = self._sigs.get(key)
        prev_v = self._verdicts.get(key)
        had_prev = prev is not None and isinstance(prev_v, dict)
        diff = signature_diff(prev, cur) if had_prev else None
        same_frame = bool(
            had_prev and diff is not None and math.isfinite(diff)
            and diff < self.threshold)
        self._sigs[key] = cur
        self.last_probe = {
            "key": key, "frame_ok": True, "had_prev": bool(had_prev),
            "same_frame": same_frame if had_prev else None,
            "diff": (round(float(diff), 3)
                     if diff is not None and math.isfinite(diff) else None),
            "threshold": self.threshold,
            "prev_unknown": bool(had_prev and self._is_unknown(prev_v)),
        }
        if same_frame:
            now = float(self._clock())
            saved = float(self._saved_at.get(key, now))
            age = max(0.0, now - saved)
            if self._is_unknown(prev_v):
                if self.unknown_retry_sec > 0 and age < self.unknown_retry_sec:
                    self._unknown_reused += 1
                    self._skipped += 1
                    v = dict(prev_v)
                    v["_prefilter"] = {
                        "reused": True,
                        "reused_unknown": True,
                        "diff": round(float(diff), 3),
                        "threshold": self.threshold,
                        "age_s": round(age, 3),
                        "unknown_retry_sec": self.unknown_retry_sec,
                    }
                    return v
            elif age >= self.max_reuse_sec:
                # 静止画面也不能无限复用旧判定：到期强制重新看一次。
                self._forced_max_age += 1
                self.last_forced = {
                    "forced_reason": "max_age",
                    "age_s": round(age, 3),
                    "max_reuse_sec": self.max_reuse_sec,
                }
                self._analyzed += 1
                return None
            else:
                self._skipped += 1
                v = dict(prev_v)
                v["_prefilter"] = {
                    "reused": True,
                    "diff": round(float(diff), 3),
                    "threshold": self.threshold,
                    "age_s": round(age, 3),
                    "max_reuse_sec": self.max_reuse_sec,
                }
                return v
        self._analyzed += 1
        return None

    def save(self, key: str, verdict) -> None:
        if not self.enabled or not isinstance(verdict, dict):
            return
        self._verdicts[key] = dict(verdict)
        self._saved_at[key] = float(self._clock())

    def summary(self) -> dict:
        return {
            "enabled": self.enabled,
            "threshold": self.threshold,
            "max_reuse_sec": self.max_reuse_sec,
            "unknown_retry_sec": self.unknown_retry_sec,
            "unknown_reused": self._unknown_reused,
            **call_budget(self._total, self._analyzed),
            "skipped_dynamic": self._skipped,
            "forced_max_age": self._forced_max_age,
        }


def _safe_count(raw) -> int | None:
    """计数归一：bool/NaN/Inf/负数/不可解析 -> None（坏计数不算数）。"""
    if isinstance(raw, bool):
        return None
    try:
        f = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0:
        return None
    return int(f)


def call_budget(total_frames: int, analyzed: int) -> dict:
    """降本读数：被跳过的比例（写进 EVAL.md 的同款指标）。

    口径（本轮）：没有合法计数就不吹省——total 无效返回全 0；analyzed 无效或
    超过 total 时按「全部分析了」记（skipped=0, save_pct=0），保证
    0 ≤ save_pct ≤ 100 且 analyzed + skipped == total，绝不出现旧实现里
    analyzed=-5 → 150% 省调用 的假账。
    """
    total = _safe_count(total_frames)
    if total is None or total <= 0:
        return {"total": 0, "analyzed": 0, "skipped": 0, "save_pct": 0.0}
    analyzed = _safe_count(analyzed)
    if analyzed is None or analyzed > total:
        analyzed = total
    skipped = total - analyzed
    return {
        "total": total,
        "analyzed": analyzed,
        "skipped": skipped,
        "save_pct": round(100 * skipped / total, 1),
    }