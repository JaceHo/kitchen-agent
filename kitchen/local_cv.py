#!/usr/bin/env python3
"""板端本地 CV 旁证：预装 YOLO11 Pose/Seg（零云调用、延迟加载、失败安全降级）。

定位（对齐官方 PineCAM / OpenBMB 最佳实践）：
- 官方出厂预装 Pose/YOLO 传统视觉模型，用来做便宜的本地实时预筛/旁证；
- 本地模型**不替代**云 VLM 出完整判定：Pose/YOLO 只回答「画面里有没有人」，
  灶台余温/明火/干烧仍由 MAP MiniCPM-V 判定；
- 当前板端（MaixCAM2）实测可见内存有限，且官方 local_vlm/local_chat 要求
  4GB 内存版本并会关闭 AI ISP；因此本仓不并加载 SmolVLM/Qwen 本地大模型，
  只安全使用 3MB 级 YOLO11，加载失败/模型缺失/NPU 占用时一律返回
  available=False 交给上层回落云 VLM，绝不因本地模型故障阻断巡检。
"""
from __future__ import annotations

import math
import os
import threading
from pathlib import Path
from typing import Any

DEFAULT_PERSON_MODELS = (
    "/root/models/yolo11s_pose.mud",
    "/root/models/yolo11n_pose.mud",
    "/root/models/yolo11n_seg.mud",
    "/root/models/yolo11n.mud",
)
PERSON_LABELS = {"person", "人", "人体", "行人"}


def _safe_float(raw, default: float = 0.0) -> float:
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(val):
        return default
    return val


def _default_model_path() -> str:
    env = str(os.environ.get("KITCHEN_YOLO_POSE_MODEL") or "").strip()
    if env:
        return env
    for p in DEFAULT_PERSON_MODELS:
        if Path(p).exists():
            return p
    return DEFAULT_PERSON_MODELS[0]


class YoloPersonProbe:
    """基于 maix.nn.YOLO11 的本地「人在场」探针（线程安全、延迟加载一次）。

    可用注入的 `_maix=(nn_module, image_module)` 在 Mac/单测模拟板端；
    不注入时首次 detect 才 `from maix import nn, image`，避免 import 期崩。
    """

    def __init__(self, model_path: str | None = None, *, _maix=None,
                 conf_th: float = 0.45, iou_th: float = 0.45):
        self.model_path = str(model_path or _default_model_path())
        self.conf_th = _safe_float(conf_th, 0.45)
        self.iou_th = _safe_float(iou_th, 0.45)
        self._maix = _maix
        self._detector: Any = None
        self._image_mod: Any = None
        self._load_attempted = False
        self._load_error = ""
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        """只反映是否已完成成功加载；未尝试加载时为 False（不代表不可用）。"""
        return self._detector is not None

    @property
    def load_error(self) -> str:
        return self._load_error

    def _load(self) -> None:
        with self._lock:
            if self._load_attempted:
                return
            self._load_attempted = True
            try:
                if self._maix is not None:
                    nn_mod, image_mod = self._maix
                else:
                    from maix import image as image_mod  # type: ignore
                    from maix import nn as nn_mod  # type: ignore
                p = Path(self.model_path)
                if not p.exists():
                    raise FileNotFoundError(f"缺本地模型：{p}")
                self._detector = nn_mod.YOLO11(model=str(p))
                self._image_mod = image_mod
                self._load_error = ""
            except Exception as e:  # noqa: BLE001 — 本地模型不可用必须可降级
                self._detector = None
                self._load_error = f"{type(e).__name__}: {e}"

    def _unavailable(self, error: str = "") -> dict:
        return {
            "available": False,
            "person_present": None,
            "person_count": 0,
            "max_person_score": 0.0,
            "labels": [],
            "source": "local_yolo",
            "model": Path(self.model_path).name,
            "error": str(error or self._load_error or "local_cv_unavailable")[:200],
        }

    def detect(self, frame) -> dict:
        """对帧（JPEG/PNG 路径或 maix image）做本地人形检测；永不抛异常。"""
        self._load()
        det = self._detector
        if det is None:
            return self._unavailable()
        try:
            if isinstance(frame, (str, os.PathLike)):
                img = self._image_mod.load(str(frame))
            else:
                img = frame
            if img is None:
                raise ValueError("图像为空")
            objs = det.detect(img, conf_th=self.conf_th, iou_th=self.iou_th)
            objs = list(objs or [])
            labels = list(getattr(det, "labels", []) or [])
            persons: list[float] = []
            seen: list[dict] = []
            for obj in objs:
                cid = getattr(obj, "class_id", None)
                label = ""
                if isinstance(cid, int) and 0 <= cid < len(labels):
                    label = str(labels[cid])
                elif isinstance(cid, str):
                    label = cid
                score = _safe_float(getattr(obj, "score", 0.0), 0.0)
                if label.strip().lower() in PERSON_LABELS:
                    persons.append(score)
                if label:
                    seen.append({"label": label, "score": round(score, 3)})
            return {
                "available": True,
                "person_present": bool(persons),
                "person_count": len(persons),
                "max_person_score": round(max(persons), 3) if persons else 0.0,
                "labels": seen[:10],
                "source": "local_yolo",
                "model": Path(self.model_path).name,
                "error": "",
            }
        except Exception as e:  # noqa: BLE001 — 检测失败按不可用返回，不阻断巡检
            return self._unavailable(f"{type(e).__name__}: {e}")


def make_person_probe(*, enabled: bool = True, model_path: str | None = None):
    """生成 probe.detect 调用；关闭时返回 None，调用方直接跳过本地旁证。"""
    if not enabled:
        return None
    probe = YoloPersonProbe(model_path=model_path)
    return probe.detect