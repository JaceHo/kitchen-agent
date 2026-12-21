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
                p = Path(self.model_path)
                if not p.exists():
                    raise FileNotFoundError(f"缺本地模型：{p}")
                if self._maix is not None:
                    nn_mod, image_mod = self._maix
                else:
                    from maix import image as image_mod  # type: ignore
                    from maix import nn as nn_mod  # type: ignore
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


class DevPersonProbe:
    """Mac dev 的本地人形预筛替身（只服务 KITCHEN_ENV=dev）。

    两种模式：
    - `auto`：用 OpenCV HOG 默认行人检测器做真实本地 CV（不是 YOLO，但同角色：
      便宜、本地、只回答“有没有人”，结果不替代云 VLM）；
    - `person` / `empty`：确定性 mimic，方便无摄像头夹具/单测演练预筛分支。

    返回字段与 YoloPersonProbe 完全一致，source 明确标注 `local_cv_mac` 或
    `local_cv_dev_mimic`，方便证据链与日志区分，绝不冒充板端 YOLO。
    """

    def __init__(self, mimic: str = "auto"):
        value = str(mimic or "auto").strip().lower()
        if value not in ("auto", "person", "empty"):
            value = "auto"
        self.mimic = value
        self._cv2: Any = None
        self._hog: Any = None
        self._load_attempted = False
        self._load_error = ""
        self._lock = threading.Lock()

    def _result(self, *, available: bool, present, count: int = 0,
                score: float = 0.0, labels: list[dict] | None = None,
                source: str = "local_cv_mac", model: str = "hog_people",
                error: str = "") -> dict:
        return {
            "available": bool(available),
            "person_present": present,
            "person_count": int(count),
            "max_person_score": round(float(score), 3),
            "labels": labels or [],
            "source": source,
            "model": model,
            "error": str(error)[:200],
        }

    def _unavailable(self, error: str) -> dict:
        return self._result(available=False, present=None, error=error,
                            model=f"hog_people:{self.mimic}")

    def _load(self) -> None:
        with self._lock:
            if self._load_attempted:
                return
            self._load_attempted = True
            try:
                import cv2  # type: ignore
                hog = cv2.HOGDescriptor()
                hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
                self._cv2 = cv2
                self._hog = hog
                self._load_error = ""
            except Exception as e:  # noqa: BLE001 — Mac 缺 cv2 时诚实降级
                self._cv2 = None
                self._hog = None
                self._load_error = f"{type(e).__name__}: {e}"

    def detect(self, frame) -> dict:
        if self.mimic in ("person", "empty"):
            present = self.mimic == "person"
            labels = [{"label": "person", "score": 0.9}] if present else []
            return self._result(
                available=True, present=present, count=1 if present else 0,
                score=0.9 if present else 0.0, labels=labels,
                source="local_cv_dev_mimic", model=f"mimic:{self.mimic}")
        self._load()
        cv2, hog = self._cv2, self._hog
        if cv2 is None or hog is None:
            return self._unavailable(self._load_error or "OpenCV 不可用")
        try:
            if isinstance(frame, (str, os.PathLike)):
                img = cv2.imread(str(frame))
            elif isinstance(frame, (bytes, bytearray, memoryview)):
                import numpy as np  # type: ignore
                arr = np.frombuffer(bytes(frame), dtype=np.uint8)
                img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            else:
                img = frame
            if img is None:
                raise ValueError("图像为空/无法解码")
            # 控制耗时：预筛只需要“有没有人”，不需要全分辨率
            h, w = img.shape[:2]
            if max(h, w) > 320:
                scale = 320.0 / float(max(h, w))
                img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))))
            rects, weights = hog.detectMultiScale(
                img, winStride=(8, 8), padding=(8, 8), scale=1.05)
            rects = list(rects or [])
            count = len(rects)
            score = 0.7
            if count and weights is not None:
                try:
                    import numpy as np  # type: ignore
                    arr = np.asarray(weights, dtype=float).reshape(-1)
                    if arr.size:
                        # HOG SVM 距离归一成 0..1 的展示分（不是概率）
                        score = max(0.5, min(0.99, 0.5 + float(arr.max())))
                except Exception:  # noqa: BLE001
                    score = 0.7
            labels = [{"label": "person", "score": round(score, 3)}
                      for _ in range(min(count, 10))]
            return self._result(available=True, present=bool(count), count=count,
                                score=score if count else 0.0, labels=labels,
                                model="hog_people")
        except Exception as e:  # noqa: BLE001 — 与 Yolo 探针同样失败安全
            return self._unavailable(f"{type(e).__name__}: {e}")


def make_person_probe(*, enabled: bool = True, model_path: str | None = None,
                      profile_name: str | None = None,
                      mimic: str | None = None):
    """生成 probe.detect 调用；关闭时返回 None，调用方直接跳过本地旁证。

    - qa/prod（或显式板端 profile）：板载 maix.nn YOLO11 Pose 探针；
    - dev：Mac 无 maix.nn，改用 DevPersonProbe（OpenCV HOG 或 person/empty mimic）。
    """
    if not enabled:
        return None
    profile = profile_name
    if profile is None:
        try:
            from . import settings
            profile = settings.profile()
        except Exception:  # noqa: BLE001
            profile = "dev"
    if str(profile or "").strip().lower() == "dev":
        if mimic is None:
            mimic = os.environ.get("KITCHEN_LOCAL_CV_MIMIC")
        if not mimic:
            try:
                from . import settings
                mimic = str(settings.get("local_cv.mimic", "auto", profile_name="dev") or "auto")
            except Exception:  # noqa: BLE001
                mimic = "auto"
        return DevPersonProbe(mimic=str(mimic)).detect
    probe = YoloPersonProbe(model_path=model_path)
    return probe.detect