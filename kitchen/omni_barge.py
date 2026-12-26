"""板端实时会话的近端语音打断检测（barge-in）辅助。

只做三件事：把麦克风实时小块的 pre-duck 电平做成近端语音活动积累、
保留最近一段 post-duck 音频用于打断后的前缀重放，并过滤短促噪声/假打断。
协议层的 force_listen 帧由 RealtimeEngine 发送。
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Deque

try:  # numpy 在板端/测试环境都有；缺失时退回纯 Python RMS
    import numpy as _np
except Exception:  # pragma: no cover - 仅极简环境
    _np = None


def pcm16_rms(pcm16: bytes) -> float:
    """归一化到 0..1 的 PCM16 RMS。"""
    n = len(pcm16) // 2
    if n <= 0:
        return 0.0
    if _np is not None:
        x = _np.frombuffer(pcm16[: n * 2], dtype="<i2").astype("float32") / 32768.0
        return float(_np.sqrt(_np.mean(x * x)))
    vals = []
    for i in range(0, n * 2, 2):
        v = int.from_bytes(pcm16[i:i + 2], "little", signed=True) / 32768.0
        vals.append(v * v)
    return math.sqrt(sum(vals) / n)


class BargeVad:
    """在模型播放期间检测持续近端人声（参考能量归一化 + AEC 残余回声门控）。

    输入 pre_pcm 是 AudioIO 在 AEC 之后、duck 之前的实时小块（约 20-60ms）；
    far_rms 是同一时刻 AEC 实际对齐到近端时间轴的 far 参考 RMS（没有时传 0）。
    触发条件：
      - 播放已 warmup_s 之后；
      - 当前块 RMS 同时高于绝对下限 threshold、自适应基线 ratio、
        以及 far 参考归一化门限 far_rms * far_ratio（残余回声/双讲门控；
        播放回声越大，要求越高的近端残余能量，避免把 AEC 残余回声当真）；
      - 连续（允许 gap_s 内的短暂停顿）累计有效语音 >= min_speech_s，
        过滤咳嗽、短噪声、“嗯/好”等短促 backchannel 和回声毛刺；
      - deep=True（采集欠载紧急深压）时门限再上浮 25%；
      - 触发后 cooldown_s 内不重复触发。
    """

    def __init__(self, *, threshold: float = 0.06, max_threshold: float = 0.25,
                 echo_ratio: float = 1.6, far_ratio: float = 1.45,
                 min_speech_s: float = 0.40, gap_s: float = 0.20,
                 warmup_s: float = 0.35, cooldown_s: float = 1.2,
                 window_s: float = 2.5, followup_min_speech_s: float = 0.25):
        self.threshold = max(0.02, float(threshold))
        self.max_threshold = max(self.threshold, float(max_threshold))
        self.echo_ratio = max(1.0, float(echo_ratio))
        self.far_ratio = max(0.0, float(far_ratio))
        self.min_speech_s = max(0.05, float(min_speech_s))
        self.gap_s = max(0.02, float(gap_s))
        self.warmup_s = max(0.0, float(warmup_s))
        self.cooldown_s = max(0.1, float(cooldown_s))
        self.window_s = max(0.4, float(window_s))
        self.followup_min_speech_s = max(0.05, float(followup_min_speech_s))
        self._lock = threading.Lock()
        self._play_started_at: float | None = None
        self._rms_hist: Deque[tuple[float, float]] = deque()
        self._active: Deque[tuple[float, float]] = deque()
        self._follow_active: Deque[tuple[float, float]] = deque()
        self._cooldown_until = 0.0
        self._last_t = 0.0

    def _reset_play(self) -> None:
        self._play_started_at = None
        self._rms_hist.clear()
        self._active.clear()

    def note_cooldown(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            self._cooldown_until = max(self._cooldown_until, now + self.cooldown_s)
            self._active.clear()

    def _baseline(self, now: float) -> float:
        cutoff = now - self.window_s
        while self._rms_hist and self._rms_hist[0][0] < cutoff:
            self._rms_hist.popleft()
        vals = sorted(v for _, v in self._rms_hist)
        if not vals:
            return 0.0
        # 用低分位（25%）+ 2.5s 滑窗估计回声基线：既能跟上 TTS 响度变化，
        # 又不会被用户说话/咳嗽（哪怕持续近 1s）把基线抬到把人声自己堵死。
        idx = min(len(vals) - 1, int(0.25 * (len(vals) - 1)))
        return vals[idx]

    def _threshold(self, base: float, far_rms: float, deep: bool) -> float:
        thr = min(self.max_threshold,
                  max(self.threshold, base * self.echo_ratio))
        # 参考能量归一化：残余回声随 far 参考增大，近端触发门限也必须同步抬高
        if far_rms > 0.0 and self.far_ratio > 0.0:
            thr = max(thr, far_rms * self.far_ratio)
        if deep:
            thr *= 1.25
        return thr

    def feed(self, pre_pcm: bytes, now: float | None = None, *,
             playing: bool, deep: bool = False,
             far_rms: float = 0.0) -> float | None:
        """喂入一块 post-AEC/pre-duck PCM；返回触发的语音起点时间戳或 None。"""
        now = time.monotonic() if now is None else float(now)
        # 用小块自身的音频时长累计有效语音，而不是到达间隔：板端播放时采集会
        # 丢 300-700ms 的块（录音欠载），按墙钟/到达间隔会把块间大 gap 当静音
        # 或把 20ms 语音块算成 0.5s；按 PCM 长度才反映真正收到的语音量。
        dur = max(0.005, min(0.25, len(pre_pcm) / (2.0 * 16000.0)))
        self._last_t = now
        rms = pcm16_rms(pre_pcm)
        far_rms = max(0.0, float(far_rms or 0.0))
        with self._lock:
            if not playing:
                self._reset_play()
                return None
            if self._play_started_at is None:
                self._play_started_at = now
                self._rms_hist.clear()
                self._active.clear()
            self._rms_hist.append((now, rms))
            if now - self._play_started_at < self.warmup_s:
                return None
            if now < self._cooldown_until:
                self._active.clear()
                return None
            base = self._baseline(now)
            thr = self._threshold(base, far_rms, deep)
            if rms >= thr:
                if self._active and now - self._active[-1][0] > self.gap_s:
                    self._active.clear()
                self._active.append((now, dur))
                while self._active and now - self._active[0][0] > self.window_s:
                    self._active.popleft()
                total = sum(d for _, d in self._active)
                if total >= self.min_speech_s:
                    # 连续段最早一块就是 onset（过滤掉中间噪声后的起点）。
                    onset = self._active[0][0]
                    self._cooldown_until = now + self.cooldown_s
                    self._active.clear()
                    self._rms_hist.clear()
                    return onset
            else:
                if self._active and now - self._active[-1][0] > self.gap_s:
                    self._active.clear()
            return None

    def feed_followup(self, pre_pcm: bytes, now: float | None = None, *,
                      far_rms: float = 0.0, deep: bool = False) -> bool:
        """打断/停播后确认用户是否真的继续说（假打断恢复用）。

        不依赖播放状态；连续有效语音 >= followup_min_speech_s 返回 True。
        """
        now = time.monotonic() if now is None else float(now)
        dur = max(0.005, min(0.25, len(pre_pcm) / (2.0 * 16000.0)))
        rms = pcm16_rms(pre_pcm)
        far_rms = max(0.0, float(far_rms or 0.0))
        with self._lock:
            thr = self._threshold(0.0, far_rms, deep)
            if rms >= thr:
                if self._follow_active and now - self._follow_active[-1][0] > self.gap_s:
                    self._follow_active.clear()
                self._follow_active.append((now, dur))
                while self._follow_active and now - self._follow_active[0][0] > self.window_s:
                    self._follow_active.popleft()
                total = sum(d for _, d in self._follow_active)
                if total >= self.followup_min_speech_s:
                    self._follow_active.clear()
                    return True
            else:
                if self._follow_active and now - self._follow_active[-1][0] > self.gap_s:
                    self._follow_active.clear()
            return False

    def reset_followup(self) -> None:
        with self._lock:
            self._follow_active.clear()


class BargeAudioBuffer:
    """保留最近 N 秒 post-duck 麦克风小块，打断后用于从语音起点重放。"""

    def __init__(self, max_age_s: float = 2.2):
        self.max_age_s = max(0.5, float(max_age_s))
        self._lock = threading.Lock()
        self._chunks: Deque[tuple[float, bytes]] = deque()
        self._bytes = 0
        self._max_bytes = int(self.max_age_s * 16000 * 2)

    def append(self, now: float, pcm16: bytes) -> None:
        if not pcm16:
            return
        b = bytes(pcm16)
        with self._lock:
            self._chunks.append((float(now), b))
            self._bytes += len(b)
            while self._chunks and (self._bytes > self._max_bytes
                                    or now - self._chunks[0][0] > self.max_age_s):
                _, old = self._chunks.popleft()
                self._bytes -= len(old)

    def snapshot(self, onset_ts: float | None, now: float,
                 pre_roll_s: float = 0.12) -> bytes:
        """取 onset 前 pre_roll 秒到现在的音频（最多 2s），保持块序。"""
        start = (onset_ts - pre_roll_s) if onset_ts is not None else (
            now - 0.8)
        with self._lock:
            parts = [b for t, b in self._chunks if t >= start]
        if not parts:
            return b""
        raw = b"".join(parts)
        max_bytes = int(2.0 * 16000 * 2)
        if len(raw) > max_bytes:
            raw = raw[-max_bytes:]
        # 对齐偶数字节（PCM16）
        if len(raw) % 2:
            raw = raw[:-1]
        return raw
