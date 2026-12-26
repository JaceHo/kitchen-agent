#!/usr/bin/env python3
"""MiniCPM-o 实时音视频对话接入（P0 应用交接 + P1 进程内会话）。

对齐预装官方应用 `/maixapp/apps/map_omni_cam2` 的已验证协议与音频管线：
- 协议：`wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-5.5`
  （2026-12-24：`MiniCPM-o-4.5-Realtime` 已从 MAP 下线返回 404 model_not_found，
  在线可用实时模型为 `MiniCPM-o-5.5`）
  （queue → session.init → session.created → input.append 1s PCM+JPEG；
  response.output.delta 返回 text / listen / audio）；
- 音频：板端预装 `device.o5_vendor.audio_io.AudioIO`（subband AEC + mic ducking），
  失败时诚实报错、不假装接通；
- 资源边界：o 会话只接管麦克风/扬声器，**不接管巡检状态机与做菜执行**；
  画面复用我们现有的 `RealtimeCamera` 常驻帧，不二次开相机；
- 反脆弱：进程内会话预检失败或连接前失败 → 可交接到官方 `map_omni_cam2`
  （launcher `app.switch_app`），恢复后仍可回到本地 SenseVoice 链路。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import importlib.util
import json
import math
import os
import queue
import struct
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit, urlunsplit

from . import brand, omni_barge, settings

DEFAULT_MODEL = "MiniCPM-o-5.5"
DEFAULT_REALTIME_URL = "wss://api.modelbest.cn/v1/realtime"
DEFAULT_LOCAL_MODEL = "MiniCPM-o-4.5-GGUF"
DEFAULT_LOCAL_URL = "ws://127.0.0.1:19080/backend"
DEFAULT_APP_DIR = "/maixapp/apps"
DEFAULT_HANDOFF_APP = "map_omni_cam2"

MAX_AUDIO = 16000 * 4          # 1 秒 16k 单声道 float32
MAX_JPEG = 512 * 1024          # 512 KiB（留出 1s 音频与 base64 余量）
MAX_OUTPUT_AUDIO = 24000 * 4 * 5
INITIAL_AUDIO_MAX_SEC = 20.0   # 首问合成音频上限（防异常长文本拖垮会话）
INITIAL_TRAILING_SILENCE_SEC = 1.0  # 首问后补 1s 静音，让双工模型判定用户说完
# MAP 云端与本地同源 llama-omni-server，但会忽略 session.init.config.force_listen_count，
# 默认前 3 个 input 仍强制吞成 listen。首问注入前先送 3 个静音单元消耗这段热身。
MAP_FORCE_LISTEN_WARMUP_UNITS = 3
# 首问音频注入必须按 1s 单元 / 真实时间 1:1 限速：MAP 2026-12-26 对突发 input.append
# 返回 input_rate_exceeded 并断开会话（观感就是只闪文字、没声音、退回主页）。
# 多留 5% 余量，防止网络抖动/时钟误差仍被判超速；可用环境变量覆盖（测试设 0）。
INITIAL_INPUT_PACE_S = 1.05
# 实时流式 input.append 同样受 MAP 1s 单元限速：打断重放（force_listen + 前缀）
# 与麦克风队列恢复若紧挨着发，会被判 input_rate_exceeded 并断开会话。所有实时
# 发送统一按 >=1s 间隔排队；留 2% 余量覆盖回调抖动（测试用 OmniConfig 默认 0 关闭）。
LIVE_INPUT_PACE_S = 1.02


def _env_raw(key: str) -> str | None:
    v = os.environ.get(key)
    return None if v is None or not str(v).strip() else str(v).strip()


def _bool_env(key: str, default: bool) -> bool:
    raw = _env_raw(key)
    if raw is None:
        return bool(default)
    return raw.lower() not in ("0", "off", "false", "no")


def _int_env(key: str, default: int) -> int:
    raw = _env_raw(key)
    if raw is None:
        return int(default)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(default)


def _float_env(key: str, default: float) -> float:
    raw = _env_raw(key)
    if raw is None:
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _initial_input_pace_s() -> float:
    """首问静音/语音单元之间的发送间隔（协议按 1s 单元实时限速）。"""
    try:
        return max(0.0, min(5.0, float(_float_env(
            "KITCHEN_OMNI_INITIAL_PACE_S", INITIAL_INPUT_PACE_S))))
    except Exception:  # noqa: BLE001
        return INITIAL_INPUT_PACE_S


# ---------------------------------------------------------------- 配置 / URL
@dataclass
class OmniConfig:
    enabled: bool = True
    protocol: str = "map"          # map = 官方 MAP realtime；local = dev llama-omni-server /backend
    model: str = DEFAULT_MODEL
    ws_url: str = ""
    api_key: str = ""
    system_prompt: str = ""
    apps_dir: str = DEFAULT_APP_DIR
    handoff_app: str = DEFAULT_HANDOFF_APP
    output_volume: int = 50
    input_volume: int = 100
    mic_duck: float = 0.2
    aec_mode: str = "subband"
    aec_max_delay_ms: float = 650.0   # 声学延迟搜索窗（过宽会错锁 2× 周期峰）
    aec_fixed_delay_ms: float = 160.0  # 低延迟 aplay 实测声学延迟；>0 时固定重钉
    barge_in: bool = True
    barge_threshold: float = 0.12      # 绝对下限（原 0.06 会被 AEC 残余回声 0.065–0.07 误触发）
    barge_max_threshold: float = 0.25
    barge_echo_ratio: float = 1.6
    barge_far_ratio: float = 4.0       # far 参考能量归一化门限（AEC 残余回声经验 2-3×far）
    barge_min_speech_s: float = 0.40   # 300–500ms 持续语音才触发
    barge_gap_s: float = 0.20
    barge_warmup_s: float = 0.35
    barge_cooldown_s: float = 1.2
    barge_listen_wait_s: float = 0.45
    barge_replay_gap_s: float = 0.95
    barge_require_aec: bool = True
    barge_min_aec_suppress_db: float = 3.0  # AEC 锁定后仍需有效抑制，防错锁假打断
    barge_false_timeout_s: float = 1.6     # 1.5–2s 假打断恢复窗（LiveKit false_interruption_timeout）
    barge_resume_false: bool = True        # 超时无用户续说时恢复被停播的剩余回答
    barge_followup_min_speech_s: float = 0.25  # 停播后确认用户真的在说
    ready_timeout_s: float = 60.0
    poll_s: float = 0.2
    input_pace_s: float = 0.0       # 实时 input.append 最小间隔；from_settings 默认 1.02
    audio_settle_s: float = 0.25
    initial_audio: bool = True     # 首问 TTS 合成后作为首轮 audio 注入
    initial_tts_timeout_s: float = 45.0
    initial_output_wait_s: float = 0.0  # 发首问前等首个输出：MAP 不发输入不会输出，默认不空等

    @classmethod
    def from_settings(cls, profile_name: str | None = None) -> "OmniConfig":
        """从 env/<profile>.yaml 的 omni 段 + 环境变量读取；缺省安全默认值。"""
        def _get(key: str, default=None):
            try:
                return settings.get(f"omni.{key}", default, profile_name=profile_name)
            except Exception:  # noqa: BLE001 — 配置加载失败用默认值
                return default

        try:
            enabled = bool(_get("enabled", True))
        except Exception:  # noqa: BLE001
            enabled = True
        env_enabled = os.environ.get("KITCHEN_OMNI")
        if env_enabled is not None and str(env_enabled).strip().lower() in ("0", "off", "false", "no"):
            enabled = False
        model = (os.environ.get("KITCHEN_OMNI_MODEL")
                 or _get("model", "") or DEFAULT_MODEL)
        ws_url = (os.environ.get("KITCHEN_OMNI_URL")
                  or _get("url", "") or "")
        protocol_raw = (os.environ.get("KITCHEN_OMNI_PROTOCOL")
                        or _get("protocol", "") or "").strip().lower()
        protocol = _normalize_protocol(protocol_raw, ws_url)
        try:
            api_key = settings.model_api_key()
        except Exception:  # noqa: BLE001
            api_key = (os.environ.get("MAP_API_KEY")
                       or os.environ.get("MODELBEST_API_KEY") or "").strip()
        try:
            apps_dir = str(_get("apps_dir", DEFAULT_APP_DIR) or DEFAULT_APP_DIR)
        except Exception:  # noqa: BLE001
            apps_dir = DEFAULT_APP_DIR
        # handoff_app 允许显式留空/off 关闭：预装 map_omni_cam2 硬编码的
        # MiniCPM-o-4.5-Realtime 已下线（HTTP 404），失败时不应把前屏切到
        # 另一个应用的开始页；留在灶灵 UI 内提示「实时问答不可用」。
        env_handoff = os.environ.get("KITCHEN_OMNI_HANDOFF")
        if env_handoff is not None and str(env_handoff).strip().lower() in (
                "0", "off", "false", "no", "none", ""):
            handoff_app = ""
        else:
            try:
                raw_handoff = _get("handoff_app", DEFAULT_HANDOFF_APP)
                if raw_handoff is None:
                    handoff_app = DEFAULT_HANDOFF_APP
                else:
                    text_handoff = str(raw_handoff).strip()
                    handoff_app = ("" if text_handoff.lower() in (
                        "", "off", "none", "false", "0") else text_handoff)
            except Exception:  # noqa: BLE001
                handoff_app = DEFAULT_HANDOFF_APP

        def _num(key: str, default, cast):
            try:
                return cast(_get(key, default))
            except Exception:  # noqa: BLE001
                return default

        initial_audio = bool(_get("initial_audio", True))
        env_initial = os.environ.get("KITCHEN_OMNI_INITIAL_AUDIO")
        if env_initial is not None:
            initial_audio = str(env_initial).strip().lower() not in (
                "0", "off", "false", "no")
        initial_tts_timeout_s = max(1.0, _num("initial_tts_timeout_s", 45.0, float))
        env_tts_to = os.environ.get("KITCHEN_OMNI_INITIAL_TTS_TIMEOUT")
        if env_tts_to is not None:
            try:
                initial_tts_timeout_s = max(1.0, float(env_tts_to))
            except (TypeError, ValueError):
                pass
        return cls(
            enabled=enabled,
            protocol=protocol,
            model=str(model).strip(),
            ws_url=str(ws_url).strip(),
            api_key=str(api_key).strip(),
            system_prompt=str(_get("system_prompt", "") or ""),
            apps_dir=apps_dir,
            handoff_app=handoff_app,
            output_volume=max(0, min(100, _int_env("KITCHEN_OMNI_OUTPUT_VOLUME",
                                                    _num("output_volume", 50, int)))),
            input_volume=max(0, min(100, _int_env("KITCHEN_OMNI_INPUT_VOLUME",
                                                    _num("input_volume", 100, int)))),
            mic_duck=max(0.0, min(1.0, _num("mic_duck", 0.2, float))),
            aec_mode=str(_get("aec_mode", "subband") or "subband").strip().lower(),
            aec_max_delay_ms=max(250.0, _float_env(
                "KITCHEN_OMNI_AEC_MAX_DELAY_MS",
                _num("aec_max_delay_ms", 650.0, float))),
            aec_fixed_delay_ms=max(0.0, _float_env(
                "KITCHEN_OMNI_AEC_FIXED_DELAY_MS",
                _num("aec_fixed_delay_ms", 160.0, float))),
            barge_in=_bool_env("KITCHEN_OMNI_BARGE", bool(_get("barge_in", True))),
            barge_threshold=max(0.02, _float_env("KITCHEN_OMNI_BARGE_THRESHOLD",
                                                 _num("barge_threshold", 0.06, float))),
            barge_max_threshold=max(0.02, _float_env("KITCHEN_OMNI_BARGE_MAX",
                                                      _num("barge_max_threshold", 0.25, float))),
            barge_echo_ratio=max(1.0, _float_env("KITCHEN_OMNI_BARGE_RATIO",
                                                 _num("barge_echo_ratio", 1.6, float))),
            barge_far_ratio=max(0.0, _float_env("KITCHEN_OMNI_BARGE_FAR_RATIO",
                                                _num("barge_far_ratio", 4.0, float))),
            barge_min_speech_s=max(0.05, _float_env("KITCHEN_OMNI_BARGE_MIN_SPEECH",
                                                    _num("barge_min_speech_s", 0.40, float))),
            barge_gap_s=max(0.02, _float_env("KITCHEN_OMNI_BARGE_GAP",
                                             _num("barge_gap_s", 0.20, float))),
            barge_warmup_s=max(0.0, _float_env("KITCHEN_OMNI_BARGE_WARMUP",
                                               _num("barge_warmup_s", 0.35, float))),
            barge_cooldown_s=max(0.1, _float_env("KITCHEN_OMNI_BARGE_COOLDOWN",
                                                 _num("barge_cooldown_s", 1.2, float))),
            barge_listen_wait_s=max(0.05, _float_env("KITCHEN_OMNI_BARGE_LISTEN_WAIT",
                                                     _num("barge_listen_wait_s", 0.45, float))),
            barge_replay_gap_s=max(0.0, _float_env("KITCHEN_OMNI_BARGE_REPLAY_GAP",
                                                  _num("barge_replay_gap_s", 0.95, float))),
            barge_require_aec=_bool_env("KITCHEN_OMNI_BARGE_REQUIRE_AEC",
                                        bool(_get("barge_require_aec", True))),
            barge_min_aec_suppress_db=max(0.0, _float_env(
                "KITCHEN_OMNI_BARGE_MIN_AEC_SUPPRESS_DB",
                _num("barge_min_aec_suppress_db", 3.0, float))),
            barge_false_timeout_s=max(0.0, _float_env(
                "KITCHEN_OMNI_BARGE_FALSE_TIMEOUT",
                _num("barge_false_timeout_s", 1.6, float))),
            barge_resume_false=_bool_env(
                "KITCHEN_OMNI_BARGE_RESUME_FALSE",
                bool(_get("barge_resume_false", True))),
            barge_followup_min_speech_s=max(0.05, _float_env(
                "KITCHEN_OMNI_BARGE_FOLLOWUP_MIN_SPEECH",
                _num("barge_followup_min_speech_s", 0.25, float))),
            ready_timeout_s=max(0.05, _num("ready_timeout_s", 60.0, float)),
            poll_s=max(0.01, _num("poll_s", 0.2, float)),
            input_pace_s=max(0.0, min(5.0, _float_env(
                "KITCHEN_OMNI_INPUT_PACE_S", LIVE_INPUT_PACE_S))),
            audio_settle_s=max(0.0, _num("audio_settle_s", 0.25, float)),
            initial_audio=initial_audio,
            initial_tts_timeout_s=initial_tts_timeout_s,
        )


_THINK_TAGS = ("<think>", "</think>")


def _local_display_text(raw: str) -> str:
    """本机 llama-omni-server 会输出裸 <think> 标记；展示前清理（不影响 MAP）。"""
    text = str(raw or "")
    for tag in _THINK_TAGS:
        text = text.replace(tag, "")
    # 流式 delta 可能把标签切成两半：末尾暂时不完整的标签前缀先不展示。
    for tag in _THINK_TAGS:
        for n in range(len(tag) - 1, 0, -1):
            if text.endswith(tag[:n]):
                text = text[:-n]
                break
    return text.strip()


def _normalize_protocol(raw: str, ws_url: str = "") -> str:
    """协议归一：dev 本机 llama-omni-server 的 /backend 用 local，其余保持 map。"""
    text = str(raw or "").strip().lower()
    if text in ("local", "dev", "llama_omni", "llama-omni", "llama.cpp-omni"):
        return "local"
    if text in ("map", "official", "realtime"):
        return "map"
    try:
        parts = urlsplit(str(ws_url or "").strip())
        if (parts.hostname in ("127.0.0.1", "localhost", "::1")
                and parts.path.rstrip("/").endswith("/backend")):
            return "local"
    except Exception:  # noqa: BLE001
        pass
    return "map"


def build_realtime_url(api_base: str | None = None, model: str = DEFAULT_MODEL,
                       override: str = "") -> str:
    """生成 realtime WebSocket URL；override 优先，其次从远程 api_base 推导。"""
    override = str(override or "").strip()
    if override:
        return override
    model = str(model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    base = str(api_base or "").strip()
    scheme, netloc, path = "wss", "api.modelbest.cn", "/v1"
    if base:
        parts = urlsplit(base)
        if parts.netloc:
            scheme = "ws" if parts.scheme in ("http", "ws") else "wss"
            netloc = parts.netloc
            p = parts.path.rstrip("/")
            if p.endswith("/chat/completions"):
                p = p[:-len("/chat/completions")]
            if p.endswith("/v1"):
                path = p
            elif p:
                path = p + "/v1"
            else:
                path = "/v1"
        else:
            # 非法/裸主机：回落官方端点，不拼坏
            scheme, netloc, path = "wss", "api.modelbest.cn", "/v1"
    query = urlencode({"mode": "video", "model": model})
    return urlunsplit((scheme, netloc, path.rstrip("/") + "/realtime", query, ""))


def resolve_ws_url(config: OmniConfig, profile_name: str | None = None) -> str:
    protocol = _normalize_protocol(getattr(config, "protocol", "map"), config.ws_url)
    if config.ws_url:
        # local 的 /backend 由 llama-omni-server 暴露，不是 MAP 的 /v1/realtime
        return build_realtime_url(model=config.model, override=config.ws_url)
    if protocol == "local":
        return DEFAULT_LOCAL_URL
    api_base = ""
    try:
        api_base = str(settings.get("model.api_base", "", profile_name=profile_name) or "")
    except Exception:  # noqa: BLE001
        api_base = ""
    if api_base and not settings.is_local_endpoint(api_base):
        return build_realtime_url(api_base=api_base, model=config.model)
    return build_realtime_url(model=config.model)


# ---------------------------------------------------------------- PCM 转换
def pcm16_to_float16k(pcm: bytes) -> bytes:
    """S16LE 单声道 16k → float32 little-endian（范围 [-1, 1]）。"""
    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise TypeError("PCM must be bytes")
    raw = bytes(pcm)
    if len(raw) % 2:
        raise ValueError("Invalid S16 PCM")
    try:
        import numpy as np
        arr = np.frombuffer(raw, dtype="<i2").astype("<f4") / 32768.0
        return arr.astype("<f4").tobytes()
    except Exception:  # noqa: BLE001 — 板上 numpy 缺失时的纯 Python 兜底
        from array import array
        src = array("h")
        src.frombytes(raw)
        if sys.byteorder != "little":
            src.byteswap()
        out = array("f", (float(v) / 32768.0 for v in src))
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()


def float24_to_cam2(pcm: bytes) -> bytes:
    """float32 little-endian 24k → S16LE 单声道 24k（裁剪到 [-1,1]）。"""
    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise TypeError("PCM must be bytes")
    raw = bytes(pcm)
    if len(raw) % 4:
        raise ValueError("Invalid float32 PCM")
    try:
        import numpy as np
        arr = np.frombuffer(raw, dtype="<f4")
        arr = np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=-1.0)
        arr = np.clip(arr, -1.0, 1.0) * 32767.0
        return arr.astype("<i2").tobytes()
    except Exception:  # noqa: BLE001
        from array import array
        src = array("f")
        src.frombytes(raw)
        if sys.byteorder != "little":
            src.byteswap()
        vals = []
        for v in src:
            if not math.isfinite(v):
                v = 0.0
            v = max(-1.0, min(1.0, float(v)))
            vals.append(int(v * 32767.0))
        out = array("h", vals)
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()


# ---------------------------------------------------------------- 会话协议
def wav_to_float16k(wav_path: str | Path, *,
                    max_seconds: float = INITIAL_AUDIO_MAX_SEC) -> bytes:
    """读取 WAV（PCM8/16/32，任意声道/采样率）→ 16k 单声道 float32 小端字节。"""
    p = Path(wav_path)
    file_bytes = p.read_bytes()
    # 不直接依赖 wave.open：MAP /audio/speech 流式 WAV 的 RIFF/data size 常是
    # 0xFFFFFFFF 占位（板端 Python 3.13 wave 会按 4G 帧读而 MemoryError）。
    # 这里按 RIFF chunk 手动解析，size 非法/越界时用文件实际剩余字节。
    if len(file_bytes) < 12 or file_bytes[:4] != b"RIFF" or file_bytes[8:12] != b"WAVE":
        raise ValueError(f"WAV 内容为空或非法：{p.name}")
    fmt_tag = channels = sr = bits = 0
    data = None
    off = 12
    while off + 8 <= len(file_bytes):
        cid = file_bytes[off:off + 4]
        csize = int.from_bytes(file_bytes[off + 4:off + 8], "little")
        body = off + 8
        if cid == b"fmt " and body + 16 <= len(file_bytes):
            fmt_tag, channels, sr, _brate, _align, bits = struct.unpack_from(
                "<HHIIHH", file_bytes, body)
        elif cid == b"data":
            avail = len(file_bytes) - body
            if csize in (0, 0xFFFFFFFF) or csize > avail:
                csize = avail
            data = file_bytes[body:body + csize]
            break
        off = body + ((csize + 1) // 2) * 2
    if not fmt_tag or channels <= 0 or sr <= 0 or bits <= 0 or not data:
        raise ValueError(f"WAV 内容为空或非法：{p.name}")
    width = (bits + 7) // 8
    raw = data
    try:
        import numpy as np  # 本机/板端音频栈通常已带 numpy
    except Exception:  # noqa: BLE001 — 极小环境纯 Python 兜底
        np = None
    if np is not None:
        if fmt_tag == 3 and width == 4:
            arr = np.frombuffer(raw, dtype="<f4").astype(np.float32)
        elif fmt_tag not in (1, 0xFFFE):
            raise ValueError(f"不支持的 WAV 编码：format={fmt_tag}")
        elif width == 1:
            arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        elif width == 2:
            arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif width == 3:
            usable3 = (len(raw) // 3) * 3
            b = np.frombuffer(raw[:usable3], dtype=np.uint8).reshape(-1, 3).astype(np.int32)
            v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
            v = np.where(v & 0x800000, v - 0x1000000, v)
            arr = v.astype(np.float32) / 8388608.0
        elif width == 4:
            arr = (np.frombuffer(raw, dtype="<i4").astype(np.float64)
                   / 2147483648.0).astype(np.float32)
        else:
            raise ValueError(f"不支持的 WAV 位宽：{bits}bit")
        if channels > 1:
            usable = (len(arr) // channels) * channels
            arr = arr[:usable].reshape(-1, channels).mean(axis=1)
        if sr != 16000 and len(arr):
            n_out = max(1, int(round(len(arr) * 16000.0 / sr)))
            x = np.linspace(0.0, max(0.0, len(arr) - 1.0), num=n_out)
            arr = np.interp(x, np.arange(len(arr), dtype=np.float32), arr)
        arr = np.nan_to_num(np.asarray(arr, dtype=np.float32), nan=0.0,
                            posinf=0.0, neginf=0.0)
        arr = np.clip(arr, -1.0, 1.0)
        cap = max(1, int(16000 * max(0.1, float(max_seconds))))
        arr = arr[:cap]
        return arr.astype("<f4").tobytes()
    # 纯 Python 兜底（仅 16bit PCM；板上几乎不会走到）
    import array as _array
    if width != 2 or fmt_tag != 1:
        raise ValueError(f"缺 numpy 时不支持 {bits}bit/format={fmt_tag} WAV")
    a = _array.array("h")
    a.frombytes(raw[:len(raw) - (len(raw) % (2 * channels))])
    if sys.byteorder != "little":
        a.byteswap()
    mono = []
    for i in range(0, len(a) - channels + 1, channels):
        mono.append(sum(a[i:i + channels]) / (channels * 32768.0))
    if sr != 16000 and mono:
        n_out = max(1, int(round(len(mono) * 16000.0 / sr)))
        ratio = float(sr) / 16000.0
        out = []
        for i in range(n_out):
            pos = i * ratio
            i0 = min(int(pos), len(mono) - 1)
            i1 = min(i0 + 1, len(mono) - 1)
            frac = pos - int(pos)
            out.append(mono[i0] + (mono[i1] - mono[i0]) * frac)
        mono = out
    cap = max(1, int(16000 * max(0.1, float(max_seconds))))
    mono = [max(-1.0, min(1.0, float(v))) for v in mono[:cap]]
    import struct as _struct
    return _struct.pack(f"<{len(mono)}f", *mono) if mono else b""


def initial_audio_units(pcm_f32_16k: bytes, *,
                        trailing_silence_s: float = INITIAL_TRAILING_SILENCE_SEC) -> list[bytes]:
    """把 16k float32 PCM 切成协议要求的 1s 单元，末尾补静音帮助模型判轮次结束。"""
    if not isinstance(pcm_f32_16k, (bytes, bytearray)):
        raise TypeError("首问音频必须是 float32 PCM bytes")
    data = bytes(pcm_f32_16k)
    if not data:
        return []
    if len(data) % 4:
        raise ValueError("首问音频不是完整 float32 PCM")
    units: list[bytes] = []
    for off in range(0, len(data), MAX_AUDIO):
        chunk = data[off:off + MAX_AUDIO]
        if len(chunk) < MAX_AUDIO:
            chunk = chunk + b"\x00" * (MAX_AUDIO - len(chunk))
        units.append(chunk)
    silence_n = max(0, int(math.ceil(float(trailing_silence_s or 0.0))))
    units.extend([b"\x00" * MAX_AUDIO] * silence_n)
    return units


def _profile_name() -> str:
    try:
        return str(settings.profile() or "").strip().lower()
    except Exception:  # noqa: BLE001
        return (os.environ.get("KITCHEN_ENV") or "").strip().lower()


def synthesize_initial_audio(question: str, config: OmniConfig) -> bytes:
    """把首问文本合成 WAV 再转 16k float32 PCM（local 用本机 VoxCPM2，MAP 用平台 VoxCPM2）。"""
    text = str(question or "").strip()
    if not text:
        return b""
    timeout = max(1.0, float(getattr(config, "initial_tts_timeout_s", 45.0) or 45.0))
    protocol = _normalize_protocol(getattr(config, "protocol", "map"),
                                   getattr(config, "ws_url", ""))
    with tempfile.TemporaryDirectory(prefix="zaoling-omni-q-") as td:
        wav = Path(td) / "initial_question.wav"
        if protocol == "local":
            from . import local_voice
            local_voice.synthesize_speech_local(text, wav, timeout=timeout)
        else:
            try:
                from . import board
                board.synthesize_speech(text, wav, timeout=timeout)
            except Exception as e:  # noqa: BLE001
                if _profile_name() != "dev":
                    raise
                # dev 的云 model mimic 未配 MAP TTS 时，用本机 VoxCPM2 兜底
                from . import local_voice
                try:
                    local_voice.synthesize_speech_local(text, wav, timeout=timeout)
                except Exception as e2:  # noqa: BLE001
                    raise RuntimeError(
                        f"MAP 首问 TTS 失败（{type(e).__name__}: {e}），"
                        f"本机回退也失败（{type(e2).__name__}: {e2}）") from e2
        return wav_to_float16k(wav)


def _coerce_initial_pcm(raw: Any) -> bytes:
    """测试/调用方可直接给 f32 PCM bytes，或给 WAV 路径。"""
    if raw is None:
        return b""
    if isinstance(raw, (str, os.PathLike)):
        return wav_to_float16k(raw)
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        if data and len(data) % 4:
            raise ValueError("首问音频不是完整 float32 PCM")
        return data
    raise TypeError(f"不支持的首问音频返回值：{type(raw).__name__}")


class RealtimeSession:
    """MiniCPM-o 4.5 video duplex 协议状态机（无板端依赖，可单测）。"""

    def __init__(self, websocket, system_prompt: str = "你是一个简洁的语音视觉助手。",
                 *, protocol: str = "map", initial_turn: bool = False):
        self.ws = websocket
        self.system_prompt = str(system_prompt or "")
        self.protocol = _normalize_protocol(protocol)
        self.initial_turn = bool(initial_turn)
        self.state = "waiting"
        self.session_id: str | None = None

    @property
    def is_local(self) -> bool:
        return self.protocol == "local"

    async def start(self) -> None:
        """开始会话握手：MAP 等 queued→queue_done 后发 init；local 连上即发 init。"""
        if not self.is_local or self.state != "waiting":
            return
        payload = {
            "system_prompt": self.system_prompt,
            "mode": "full_duplex",
            "use_tts": True,
        }
        if self.initial_turn:
            # llama-omni-server（本机与 MAP 同源）默认 force_listen_count=3：
            # 前 3 个 unit 会被强制吞成 listen；首问音频会被整段吃掉。
            # 首问作为第一个用户 turn 时在 session.init 关掉这段热身吞音。
            payload["config"] = {"force_listen_count": 0}
        await self.ws.send(json.dumps({
            "type": "session.init",
            "payload": payload,
        }, ensure_ascii=False))
        self.state = "initializing"

    async def receive(self) -> dict:
        raw = await self.ws.recv()
        event = json.loads(raw)
        if not isinstance(event, dict):
            raise ValueError("Invalid realtime event")
        kind = event.get("type")
        if kind in ("session.queued", "session.queue_update"):
            if self.state != "waiting":
                return {"type": "ignored"}
            return {"type": "queued", "position": event.get("position")}
        if kind == "session.queue_done":
            if self.state in ("closing", "closed"):
                return {"type": "ignored"}
            if self.state != "waiting":
                raise ValueError("Unexpected queue_done")
            await self.ws.send(json.dumps({
                "type": "session.init",
                "payload": {"system_prompt": self.system_prompt},
            }, ensure_ascii=False))
            self.state = "initializing"
            return {"type": "initializing"}
        if kind == "session.created":
            if self.state in ("closing", "closed"):
                return {"type": "ignored"}
            if self.state != "initializing":
                raise ValueError("Unexpected session.created")
            self.state = "ready"
            self.session_id = event.get("session_id")
            return {"type": "ready", "session_id": self.session_id}
        if kind == "response.output.delta":
            if self.state == "closing":
                return {"type": "ignored"}
            if self.state != "ready":
                raise ValueError("Output before session.ready")
            output_kind = event.get("kind")
            if output_kind == "text":
                return {"type": "text", "text": str(event.get("text", "") or "")}
            if output_kind == "listen":
                return {"type": "listen"}
            if output_kind == "audio":
                encoded = event.get("audio")
                if not isinstance(encoded, str) or len(encoded) > (MAX_OUTPUT_AUDIO * 4 // 3 + 8):
                    raise ValueError("Missing or oversized output audio")
                try:
                    audio = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError("Invalid output audio") from exc
                if not audio or len(audio) % 4 or len(audio) > MAX_OUTPUT_AUDIO:
                    raise ValueError("Invalid float32 output audio length")
                return {"type": "audio", "pcm_f32_24k": audio}
            return {"type": "ignored"}
        if kind == "error":
            self.state = "closed"
            error = event.get("error") or {}
            if not isinstance(error, dict):
                error = {}
            return {
                "type": "error",
                "code": str(error.get("code", "unknown") or "unknown"),
                "message": str(error.get("message", "") or "")[:200],
            }
        if kind == "session.closed":
            self.state = "closed"
            reason = str(event.get("reason", "") or event.get("diagnostic", "") or "")
            return {"type": "closed", "reason": reason}
        return {"type": "ignored"}

    async def send_input(self, pcm_f32_16k: bytes, jpeg: bytes, *,
                         force_listen: bool = False) -> None:
        if self.state != "ready":
            raise RuntimeError("Wait for session.created before sending media")
        if (not isinstance(pcm_f32_16k, (bytes, bytearray))
                or not 0 < len(pcm_f32_16k) <= MAX_AUDIO
                or len(pcm_f32_16k) % 4):
            raise ValueError("Audio must be 16kHz mono float32 PCM (up to one second)")
        if (not isinstance(jpeg, (bytes, bytearray))
                or not 4 <= len(jpeg) <= MAX_JPEG
                or not bytes(jpeg).startswith(b"\xff\xd8")
                or not bytes(jpeg).endswith(b"\xff\xd9")):
            raise ValueError("JPEG frame required (up to 512 KiB)")
        inp = {
            "audio": base64.b64encode(bytes(pcm_f32_16k)).decode("ascii"),
            "video_frames": [base64.b64encode(bytes(jpeg)).decode("ascii")],
            "max_slice_nums": 1,
        }
        if force_listen:
            inp["force_listen"] = True
        await self.ws.send(json.dumps({
            "type": "input.append",
            "input": inp,
        }))

    async def close(self) -> None:
        if self.state in ("closed", "closing"):
            return
        if self.is_local:
            # llama-omni-server 的 /backend 只收 input.append；直接关 WS 即可
            self.state = "closed"
            return
        self.state = "closing"
        await self.ws.send(json.dumps({"type": "session.close", "reason": "user_stop"}))


def websockets_available() -> bool:
    return importlib.util.find_spec("websockets") is not None


@asynccontextmanager
async def default_ws_connect(api_key: str, url: str):
    """默认 WebSocket 连接（websockets 10.x / 15.x 头参数兼容）。

    MAP 云端必须带 Bearer key；dev 本机 llama-omni-server /backend 在回环地址上
    无需鉴权，不能因为 dev 没配 MAP_API_KEY 就把本地链路挡在门外。
    """
    host = ""
    try:
        host = str(urlsplit(str(url)).hostname or "")
    except Exception:  # noqa: BLE001
        host = ""
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if not api_key and not loopback:
        raise ValueError("MAP key is required")
    import websockets  # 延迟导入：dev/单测无依赖也能导入本模块
    major = int(str(websockets.__version__).split(".")[0])
    header_name = "additional_headers" if major >= 14 else "extra_headers"
    options: dict[str, Any] = {
        "max_size": 2 << 20,
        "open_timeout": 12,
    }
    if loopback:
        # 本机 llama-omni-server 推理可能阻塞同一事件循环数十秒；开启默认
        # 20s 保活 ping 会被判 keepalive timeout 断开，只对回环关闭心跳。
        # 云端 MAP 保持默认心跳不变。
        options["ping_interval"] = None
    if api_key and not loopback:
        options[header_name] = {"Authorization": "Bearer " + str(api_key)}
    async with websockets.connect(url, **options) as ws:
        yield ws


# ---------------------------------------------------------------- 提示词
def build_system_prompt(context: dict | None = None, extra: str = "") -> str:
    """构造厨房实时问答 system prompt；o 只做问答，不接管动作执行。"""
    base = (
        # OpenBMB 官方双工说明：system prompt 必须以训练首句开头，再追加中文人设。
        "You are a helpful assistant.\n"
        f"你是{brand.BRAND_NAME}的实时语音伙伴。灶灵有三种并列模式："
        f"巡检模式（{brand.SKILL_SAFETY_NAME}，安全盯防）、"
        f"烹饪模式（{brand.SKILL_COOKING_NAME}，料理教学）、"
        f"{brand.SKILL_VOICE_NAME}（{brand.SKILL_VOICE_DESC}）。"
        "你现在处于语音模式，正在做带上下文的 AI 自由问答："
        "可以回答用户的任何问题（厨房、天气、常识、闲聊、生活等），"
        "并结合当前页面、菜品、步骤、食材、计时、巡检结果、家庭口味、饮食记忆与最近记录等上下文；"
        "回答口语化、简短（1-3 句，最多 100 字）。不确定就直说不知道，不要编造没看到的食材、步骤或记录。"
        "意图区分（重要）：用户问「今天吃什么」「今天吃点啥」「推荐一道菜」等，"
        "是在让你推荐菜，不是问已经吃了什么；必须结合食材池、家庭口味和下方推荐菜给出 1-2 道具体菜名建议，"
        "不要回答营养摄入或今日饮食统计。只有用户明确问「今天吃了什么」「热量多少」「蛋白质多少」时才做饮食汇总。"
        "你不能直接控制灶台、电器、点火或计时器；如果用户提到明火、燃气、烫伤等安全风险，"
        "立即提醒用户关火或远离，并说明屏幕巡检会处理。"
    )
    parts = [base]
    ctx = context if isinstance(context, dict) else {}
    page = str(ctx.get("page", "") or "").strip()
    if page:
        parts.append(f"当前页面：{'烹饪' if page == 'recipe' else '巡检'}。")
    if ctx.get("voice_mode"):
        ret = str(ctx.get("return_page") or page or "patrol")
        ret_lbl = "烹饪模式" if ret == "recipe" else "巡检模式"
        parts.append(
            f"当前处于{brand.SKILL_VOICE_NAME}（{brand.SKILL_VOICE_DESC}），"
            f"结束后自动回到{ret_lbl}。")
    patrol_txt = str(ctx.get("patrol", "") or "").strip()[:240]
    if patrol_txt:
        parts.append(f"巡检情况：{patrol_txt}。")
    recent = ctx.get("recent_records")
    if isinstance(recent, (list, tuple)):
        rows = [str(x).strip()[:100] for x in recent if str(x).strip()][:6]
        if rows:
            parts.append("最近记录（新→旧）：" + "；".join(rows) + "。")
    diet_txt = str(ctx.get("diet", "") or "").strip()[:120]
    if diet_txt:
        parts.append(
            "今日饮食记录（仅当用户明确问吃了什么/热量/营养时使用；"
            f"问今天吃什么/吃点啥时不要朗读这段）：{diet_txt}。")
    recent_chat = ctx.get("recent_chat")
    if isinstance(recent_chat, (list, tuple)):
        rows = [str(x).strip()[:80] for x in recent_chat if str(x).strip()][-6:]
        if rows:
            parts.append("最近语音对话：" + "；".join(rows) + "。")
    dish = str(ctx.get("dish", "") or "").strip()[:80]
    if dish:
        parts.append(f"当前菜：{dish}。")
    step = str(ctx.get("step", "") or "").strip()[:160]
    if step:
        parts.append(f"当前步骤：{step}。")
    raw_mins = ctx.get("mins")
    if raw_mins not in (None, "") and not isinstance(raw_mins, bool):
        try:
            mins_v = float(raw_mins)
            if math.isfinite(mins_v) and mins_v > 0:
                mins_txt = (str(int(mins_v)) if abs(mins_v - round(mins_v)) < 1e-6
                            else f"{mins_v:g}")
                parts.append(f"整道菜约{mins_txt}分钟。")
        except (TypeError, ValueError, OverflowError):
            pass
    raw_steps = ctx.get("steps")
    if isinstance(raw_steps, (list, tuple)):
        cleaned_steps = [str(s or "").strip()[:60] for s in raw_steps[:8]]
        cleaned_steps = [s for s in cleaned_steps if s]
        if cleaned_steps:
            parts.append("菜谱步骤：" + "；".join(
                f"{i + 1}.{s}" for i, s in enumerate(cleaned_steps)) + "。")
    timer_txt = str(ctx.get("timer", "") or "").strip()[:80]
    if timer_txt:
        parts.append(f"计时状态：{timer_txt}。")
    reminder_txt = str(ctx.get("reminder", "") or "").strip()[:80]
    if reminder_txt:
        parts.append(f"独立提醒：{reminder_txt}。")
    ingredients = ctx.get("ingredients") or []
    if isinstance(ingredients, (list, tuple)):
        names = [str(x).strip()[:20] for x in ingredients if str(x).strip()][:12]
        if names:
            parts.append("食材池：" + "、".join(names) + "。")
    dish_suggestions = ctx.get("dish_suggestions") or []
    if isinstance(dish_suggestions, (list, tuple)):
        suggest = [str(x).strip()[:30] for x in dish_suggestions if str(x).strip()][:4]
        if suggest:
            parts.append("按现有食材和口味可推荐的菜：" + "、".join(suggest) + "。")
    step_idx = ctx.get("step_index")
    raw_total = ctx.get("step_total")
    if raw_total is None and isinstance(raw_steps, (list, tuple)):
        raw_total = len(cleaned_steps) if "cleaned_steps" in locals() else len(raw_steps)
    try:
        idx_n = int(step_idx) if step_idx not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        idx_n = None
    try:
        total_n = int(raw_total) if raw_total not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        total_n = None
    if idx_n is not None and idx_n >= 0:
        if total_n and total_n > 0:
            parts.append(f"当前步骤进度：第{min(idx_n + 1, total_n)}步/共{total_n}步。")
        else:
            parts.append(f"当前步骤进度：第{idx_n + 1}步。")
    prefs = ctx.get("preferences")
    if isinstance(prefs, dict):
        tags = [str(x).strip()[:12] for x in (prefs.get("tags") or [])
                if str(x).strip()][:6]
        avoid = [str(x).strip()[:12] for x in (prefs.get("ingredients") or [])
                 if str(x).strip()][:6]
        if tags or avoid:
            bits = []
            if tags:
                bits.append("偏好/" + "、".join(tags))
            if avoid:
                bits.append("避开/" + "、".join(avoid))
            parts.append("家庭口味：" + "；".join(bits) + "。")
    initial_q = str(ctx.get("initial_question", "") or "").strip()[:160]
    trigger = str(ctx.get("trigger", "") or "").strip()
    wake_word = str(ctx.get("wake_word", "") or "").strip()[:12]
    is_wake = trigger in ("wake", "voice_wake") or bool(wake_word)
    if initial_q:
        parts.append(
            f"用户刚通过语音问了：{initial_q}。系统会把这句话作为首轮语音送入，"
            "请结合上述上下文直接回答，不要复述问题，也不要让用户再说一遍。")
    if is_wake:
        ww = wake_word or "小灵"
        if initial_q:
            parts.append(
                f"这次会话由唤醒词「{ww}」直接开启并带上了首问；"
                "请直接结合上下文回答，不要先寒暄或确认（不要先说「我在，你说」），"
                "不要要求用户重复。")
        else:
            parts.append(
                f"用户刚用唤醒词「{ww}」叫醒实时语音伙伴，还没说具体问题；"
                "请先用一句很短的口语回应（如「我在，你说」），然后保持聆听等待用户提问，"
                "不要长篇自我介绍，不要重复唤醒词。")
    extra_text = str(extra or "").strip()
    if extra_text:
        parts.append(extra_text[:400])
    return "".join(parts)


# ---------------------------------------------------------------- 板端依赖装载
def try_load_board_audio_factory(config: OmniConfig | None = None) -> Callable[[], Any] | None:
    """装载预装官方应用的 AudioIO（subband AEC + ducking）；缺失返回 None，不抛错。"""
    cfg = config or OmniConfig()
    # 音频通道固定复用预装官方实时应用（map_omni_cam2）；与 handoff_app 解耦，
    # 关闭应用交接（handoff_app=""）时仍能使用官方 AudioIO/AEC。
    app_dir = Path(os.environ.get("KITCHEN_OMNI_APP_DIR")
                   or (Path(cfg.apps_dir) / DEFAULT_HANDOFF_APP))
    audio_file = app_dir / "device" / "o5_vendor" / "audio_io.py"
    if not audio_file.is_file():
        return None
    try:
        root = str(app_dir)
        if root not in sys.path:
            sys.path.insert(0, root)
        try:  # 官方 subband AEC 锁定取样窗修补（运行时，不改官方文件）
            from . import omni_aec
            fixed_ms = float(getattr(cfg, "aec_fixed_delay_ms", 160.0))
            if os.environ.get("KITCHEN_OMNI_AEC_FIXED_DELAY_MS") is None:
                os.environ["KITCHEN_OMNI_AEC_FIXED_DELAY_MS"] = f"{fixed_ms:g}"
            omni_aec.apply_lock_window_fix(
                app_dir / "device" / "o5_vendor" / "subband_aec.py", app_dir)
            omni_aec.apply_audio_io_low_latency_fix(audio_file, app_dir)
        except Exception:  # noqa: BLE001 — 修补失败安全回退官方实现
            pass
        from device.o5_vendor.audio_io import AudioIO  # type: ignore

        def factory():
            return AudioIO(
                input_volume=cfg.input_volume,
                output_volume=cfg.output_volume,
                aec_mode=cfg.aec_mode,
                mic_duck=cfg.mic_duck,
                aec_max_delay_ms=float(getattr(cfg, "aec_max_delay_ms", 650.0)),
            )
        return factory
    except Exception:  # noqa: BLE001 — 依赖/版本不符时由上层走 P0 交接
        return None


def has_switch_app() -> bool:
    try:
        from maix import app as maix_app  # type: ignore
        return callable(getattr(maix_app, "switch_app", None))
    except Exception:  # noqa: BLE001
        return False


def handoff_target_available(config: OmniConfig) -> bool:
    if not str(getattr(config, "handoff_app", "") or "").strip():
        return False
    if _normalize_protocol(getattr(config, "protocol", "map"), config.ws_url) == "local":
        return False
    app_dir = Path(config.apps_dir) / config.handoff_app
    return (app_dir / "main.py").is_file() and has_switch_app()


HANDOFF_PARAM_PREFIX = "omni_handoff:"
DEFAULT_BRIDGE_APP = "kitchen_agent"


def handoff_start_param(app_id: str) -> str:
    """经 kitchen_agent 入口桥接官方应用时携带的目标 app id（launcher start_param）。"""
    return f"{HANDOFF_PARAM_PREFIX}{app_id}"


def switch_app(app_id: str) -> bool:
    """交接到官方 launcher 应用，并确保官方应用能读到个人 MAP 凭据。

    真板实测：launcher 用独立进程启动下一个 app，不会继承当前进程刚设置的
    `MODELBEST_API_KEY`；直接把 `map_omni_cam2` 交给 launcher，官方应用在未绑定
    设备时只能停在绑定页。因此有个人 key 时，改为切回 `kitchen_agent`
    并带 `start_param="omni_handoff:<官方app>"`：入口在同一进程里注入
    `MODELBEST_API_KEY` 后再 runpy 官方 main.py（官方代码不修改）。旧 SDK 不支持
    start_param 或桥接入口缺失时回退直连官方 app。
    """
    try:
        from maix import app as maix_app  # type: ignore
        fn = getattr(maix_app, "switch_app", None)
        if not callable(fn):
            return False
        target = str(app_id)
        key = ""
        try:
            key = str(settings.model_api_key() or "").strip()
        except Exception:  # noqa: BLE001
            key = ""
        if key:
            bridge = os.environ.get("KITCHEN_HANDOFF_BRIDGE_APP", DEFAULT_BRIDGE_APP).strip()
            apps_dir = Path(os.environ.get("KITCHEN_OMNI_APPS_DIR", DEFAULT_APP_DIR))
            if bridge and bridge != target and (apps_dir / bridge / "main.py").is_file():
                try:
                    res = fn(bridge, start_param=handoff_start_param(target))
                    if res is not False:
                        return True
                except TypeError:
                    pass  # 旧 SDK 无 start_param：回退直连官方
            if not os.environ.get("MODELBEST_API_KEY"):
                os.environ["MODELBEST_API_KEY"] = key
        res = fn(target)
        return res is not False
    except Exception:  # noqa: BLE001
        return False


class PacedSpeaker:
    """按真实时长节流地把 PCM 分片喂给板端 Speaker。

    MAP 一次音频 delta 可能有多片 100ms；原实现同步循环 `speaker.put()` 会让
    aplay 管道瞬间积压 >1s：① 远场参考（AEC far）时间轴领先麦克风，
    subband 延迟锁定读不到参考；② 声学回声延迟被管道缓冲推过 max_delay_ms；
    ③ 打断/停止后旧音频还在设备缓冲里继续放。这里用独立线程按分片时长
    节流（首片立即播出），stop_and_collect() 立即丢弃未播分片并返回它们，
    供假打断恢复时续播。
    """

    def __init__(self, speaker, *, name: str = "kitchen-omni-play"):
        self._speaker = speaker
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._end_time = 0.0
        self._put_lock = threading.Lock()
        self._pending: deque = deque()
        self._pending_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def put(self, pcm: bytes, sample_rate: int = 24000) -> None:
        if self._stop.is_set() or not pcm:
            return
        data = bytes(pcm)
        rate = int(sample_rate)
        now = time.monotonic()
        dur = (len(data) / 2.0) / max(1, rate)
        with self._put_lock:
            self._end_time = max(self._end_time, now) + max(dur, 0.001)
        with self._pending_lock:
            self._pending.append((data, rate))
        self._q.put((data, rate))

    def playing(self) -> bool:
        """是否仍有音频在排队或正在播（给 barge-in 门控用）。"""
        if self._stop.is_set():
            return False
        if not self._q.empty():
            return True
        with self._put_lock:
            return time.monotonic() < self._end_time + 0.12

    def _run(self) -> None:
        next_at = 0.0
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is None or self._stop.is_set():
                break
            pcm, rate = item
            now = time.monotonic()
            if next_at > now and self._stop.wait(next_at - now):
                break
            if self._stop.is_set():
                break
            with self._pending_lock:
                if self._stop.is_set():
                    break
                if self._pending and self._pending[0] == item:
                    self._pending.popleft()
            try:
                self._speaker.put(pcm, rate)
            except Exception:  # noqa: BLE001 — 播放线程异常由引擎收尾处理
                break
            now = time.monotonic()
            dur = (len(pcm) / 2.0) / max(1, rate)
            next_at = max(next_at, now) + max(dur, 0.001)

    def stop_and_collect(self, timeout: float = 1.0) -> list[tuple[bytes, int]]:
        """停止播放并返回尚未喂给设备的剩余分片（用于暂停/恢复）。"""
        self._stop.set()
        with self._put_lock:
            self._end_time = 0.0
        with self._pending_lock:
            remaining = list(self._pending)
            self._pending.clear()
        with suppress(Exception):
            self._q.put_nowait(None)
        self._thread.join(timeout)
        return remaining

    def stop(self, timeout: float = 1.0) -> None:
        self.stop_and_collect(timeout=timeout)


class InterruptiblePlayer:
    """可随时清空队列并重置板端扬声器的播放代理。

    普通 stop 只在会话结束时调用；打断（barge-in）时要保留同一个音频对象
    继续下一轮，所以单独 stop_speaker() 清掉 aplay 设备缓冲，再 start_speaker()
    建一条新的播放通道，并把新的 PacedSpeaker 挂到接收协程继续使用。
    打断时把尚未播出的分片暂存在 _suspended，若 1.5–2s 内确认是假打断
    （用户没有续说），resume_suspended() 从断点续播；用户真说话则丢弃。
    """

    def __init__(self, audio, speaker):
        self._audio = audio
        self._lock = threading.Lock()
        self._speaker = speaker
        self._player = PacedSpeaker(speaker)
        self._suspended: list[tuple[bytes, int]] = []

    def put(self, pcm: bytes, sample_rate: int = 24000) -> None:
        player = self._player
        if player is not None:
            player.put(pcm, sample_rate)

    def playing(self) -> bool:
        player = self._player
        return bool(player is not None and player.playing())

    def _cap_suspended(self, chunks: list[tuple[bytes, int]]) -> list[tuple[bytes, int]]:
        # 最多保留 ~4s，避免极端长回答占内存；保留靠近断点的尾部在前的顺序。
        out: list[tuple[bytes, int]] = []
        total = 0
        limit = 4 * 16000 * 2
        for pcm, rate in reversed(chunks):
            total += len(pcm)
            out.append((pcm, rate))
            if total >= limit:
                break
        out.reverse()
        return out

    def interrupt(self) -> bool:
        """立即停播未播分片并重置播放设备；返回是否成功重建扬声器。"""
        with self._lock:
            old = self._player
            self._player = None
            remaining: list[tuple[bytes, int]] = []
            if old is not None:
                with suppress(Exception):
                    remaining = old.stop_and_collect(timeout=0.8)
            if remaining:
                self._suspended = self._cap_suspended(remaining)
            with suppress(Exception):
                self._audio.stop_speaker()
            new_speaker = None
            try:
                new_speaker = self._audio.start_speaker()
            except Exception:
                new_speaker = None
            if new_speaker is not None:
                self._speaker = new_speaker
                self._player = PacedSpeaker(new_speaker)
                return True
            # 极端情况：重建失败，保持静默而不是把旧队列放出来。
            self._player = None
            return False

    def resume_suspended(self) -> int:
        """假打断恢复：把打断时暂存、尚未播出的分片重新排队播放。"""
        with self._lock:
            chunks = self._suspended
            self._suspended = []
            player = self._player
            if player is None or not chunks:
                return 0
            for pcm, rate in chunks:
                player.put(pcm, rate)
            return len(chunks)

    def discard_suspended(self) -> None:
        with self._lock:
            self._suspended = []

    def has_suspended(self) -> bool:
        with self._lock:
            return bool(self._suspended)


def far_ref_rms(seg) -> float:
    """参考能量 RMS（0..1）：兼容 subband AEC 的归一化 float32 与 PCM16 bytes。"""
    if seg is None:
        return 0.0
    try:
        dtype = str(getattr(seg, "dtype", ""))
        if dtype.startswith("float"):
            import numpy as _np
            x = _np.asarray(seg, dtype=_np.float32)
            if x.size == 0:
                return 0.0
            return float(_np.sqrt(_np.mean(x * x)))
        if not isinstance(seg, (bytes, bytearray)) and len(seg) and isinstance(seg[0], float):
            return math.sqrt(sum(float(v) * float(v) for v in seg) / len(seg))
        raw = bytes(seg) if not hasattr(seg, "astype") else seg.astype("<i2").tobytes()
        return omni_barge.pcm16_rms(raw)
    except Exception:
        return 0.0


def _install_near_probe(audio, on_live) -> bool:
    """把 AudioIO 的实时小块（post-AEC pre-duck）接到 VAD 和前缀缓冲。

    优先用显式 set_on_near（测试/后续接口）；板端官方 AudioIO 优先包
    `_aec.cancel(data)`：它在每个采集块都调用（不只播放 duck 窗口），
    这样停播后的假打断窗口还能继续确认用户是否真的在说话；同时把原始
    near 作为可选 raw 参数传给回调做双讲/参考能量门控。旧版或无 _aec
    的环境退回包 `_duck_scale(data, deep)`，保持兼容。
    """
    setter = getattr(audio, "set_on_near", None)
    if callable(setter):
        try:
            setter(on_live)
            return True
        except Exception:
            pass
    aec = getattr(audio, "_aec", None)
    cancel = getattr(aec, "cancel", None) if aec is not None else None
    if callable(cancel):
        _err_once = [False]
        def _wrapped_cancel(data):
            out = cancel(data)
            try:
                try:
                    on_live(bytes(out), bytes(out), False, bytes(data))
                except TypeError:
                    on_live(bytes(out), bytes(out), False)
            except Exception as e:  # noqa: BLE001
                if not _err_once[0]:
                    _err_once[0] = True
                    import traceback
                    print("[barge] near probe error: " + repr(e),
                          file=sys.stderr, flush=True)
                    traceback.print_exc()
            return out
        try:
            aec.cancel = _wrapped_cancel
            return True
        except Exception:
            pass
    duck = getattr(audio, "_duck_scale", None)
    if not callable(duck):
        return False
    def _wrapped(data, deep=False):
        out = duck(data, deep=deep)
        try:
            on_live(bytes(data), bytes(out), bool(deep))
        except TypeError:
            try:
                on_live(bytes(data), bytes(out), bool(deep), None)
            except Exception:
                pass
        except Exception:
            pass
        return out
    try:
        audio._duck_scale = _wrapped
        return True
    except Exception:
        return False

def pcm16_16k_units(pcm16: bytes) -> list[bytes]:
    """把 16k S16 单声道 PCM 切成 1s float32 单元（末块补零到 1s）。"""
    raw = bytes(pcm16 or b"")
    if len(raw) % 2:
        raw = raw[:-1]
    if not raw:
        return []
    out: list[bytes] = []
    for off in range(0, len(raw), 16000 * 2):
        chunk = raw[off:off + 16000 * 2]
        f32 = pcm16_to_float16k(chunk)
        if len(f32) < MAX_AUDIO:
            f32 = f32 + b"\x00" * (MAX_AUDIO - len(f32))
        out.append(f32)
    return out


# ---------------------------------------------------------------- 用户语音上屏
USER_ASR_SR = 16000
USER_ASR_FRAME_BYTES = int(USER_ASR_SR * 0.1) * 2   # 100ms S16LE
USER_ASR_RMS_THRESHOLD = 550.0
USER_ASR_PREROLL_FRAMES = 2
USER_ASR_MIN_SPEECH_S = 0.45
USER_ASR_MAX_SPEECH_S = 7.0
USER_ASR_TRAILING_SILENCE_S = 0.60


class UserSpeechTap:
    """从 Omni 麦克风 PCM16（16k）单元中切出整句，交给本地 ASR 上屏。

    MAP 协议不返回用户转写，语音模式下常驻 ASR 也已暂停；这里按帧能量做简单
    VAD，只对检测到的整句调用一次 SenseVoice（不做滑窗推理），以较小 CPU 成本
    让右侧「你问」区域实时显示用户刚才说了什么。
    """

    def __init__(self, *, threshold: float = USER_ASR_RMS_THRESHOLD):
        self.threshold = float(threshold)
        self._pre: list[bytes] = []
        self._active: list[bytes] | None = None
        self._voiced = 0
        self._silence = 0
        self._last_voiced = -1

    def reset(self) -> None:
        self._pre = []
        self._active = None
        self._voiced = 0
        self._silence = 0
        self._last_voiced = -1

    def _rms(self, frame: bytes) -> float:
        if len(frame) < 2:
            return 0.0
        n = len(frame) // 2
        vals = struct.unpack(f"<{n}h", frame[: n * 2])
        if not vals:
            return 0.0
        # 取前 1600 点（100ms/2）足够判断能量，偶数帧逐点平方很小
        total = 0.0
        for v in vals:
            total += float(v) * float(v)
        return math.sqrt(total / n)

    def feed(self, unit: bytes, *, can_listen: bool = True) -> list[bytes]:
        """喂入一段 PCM16；返回已结束、可送 ASR 的整句 PCM16 列表。"""
        if not can_listen:
            self.reset()
            return []
        raw = bytes(unit or b"")
        if len(raw) < 2:
            return []
        if len(raw) % 2:
            raw = raw[:-1]
        out: list[bytes] = []
        for off in range(0, len(raw), USER_ASR_FRAME_BYTES):
            frame = raw[off:off + USER_ASR_FRAME_BYTES]
            if not frame:
                continue
            voiced = self._rms(frame) >= self.threshold
            if self._active is None:
                if not voiced:
                    self._pre.append(frame)
                    if len(self._pre) > USER_ASR_PREROLL_FRAMES:
                        self._pre = self._pre[-USER_ASR_PREROLL_FRAMES:]
                    continue
                self._active = list(self._pre) + [frame]
                self._pre = []
                self._voiced = 1
                self._silence = 0
                self._last_voiced = len(self._active) - 1
                continue
            self._active.append(frame)
            if voiced:
                self._voiced += 1
                self._silence = 0
                self._last_voiced = len(self._active) - 1
            else:
                self._silence += 1
            dur = len(self._active) * 0.1
            silent_s = self._silence * 0.1
            if silent_s >= USER_ASR_TRAILING_SILENCE_S or dur >= USER_ASR_MAX_SPEECH_S:
                # 去掉过长尾部静音，只留最后 0.2s 让 ASR 收尾更稳
                end = min(len(self._active), self._last_voiced + 2)
                seg = b"".join(self._active[:end])
                speech_s = self._voiced * 0.1
                self._active = None
                self._voiced = 0
                self._silence = 0
                self._last_voiced = -1
                if speech_s >= USER_ASR_MIN_SPEECH_S and len(seg) >= 3200:
                    out.append(seg)
        return out


# ---------------------------------------------------------------- 流式引擎
class RealtimeEngine:
    """一次 MiniCPM-o 实时会话的异步引擎（可注入 fake ws / fake audio 测试）。"""

    def __init__(self, *, config: OmniConfig, frame_fn: Callable[[], Any] | None,
                 audio_factory: Callable[[], Any] | None,
                 ws_connect: Callable[[str, str], Any] | None = None,
                 prompt: str = "", stop_event: threading.Event | None = None,
                 on_event: Callable[[str, dict], None] | None = None,
                 before_audio: Callable[[], None] | None = None,
                 after_audio: Callable[[], None] | None = None,
                 initial_question: str = "",
                 initial_audio_fn: Callable[[str], Any] | None = None,
                 user_asr_fn: Callable[[bytes], str] | None = None):
        self.config = config
        self.frame_fn = frame_fn
        self.audio_factory = audio_factory
        self._ws_connect = ws_connect or default_ws_connect
        self.prompt = prompt or build_system_prompt()
        self._stop = stop_event or threading.Event()
        self._on_event = on_event
        self._before_audio = before_audio
        self._after_audio = after_audio
        self._url = resolve_ws_url(config)
        self._protocol = _normalize_protocol(getattr(config, "protocol", "map"),
                                             config.ws_url)
        self._backend = "本机 Omni" if self._protocol == "local" else "MAP"
        self._text_buf = ""
        self._speaking = False
        self._last_output_ts = 0.0
        self.initial_question = str(initial_question or "").strip()[:160]
        self._initial_audio_fn = initial_audio_fn
        self._user_asr_fn = user_asr_fn if callable(user_asr_fn) else None
        self._user_tap = UserSpeechTap() if self._user_asr_fn else None
        self._user_asr_busy = False
        self._user_last_text = ""
        self._user_last_text_ts = 0.0
        self._user_ignore_until = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        # barge-in 共享状态（发送锁在 run() 里绑定当前事件循环创建）
        self._send_lock: asyncio.Lock | None = None
        self._last_input_ts = 0.0
        self._drop_until_listen = False
        self._barge_pending = False
        self._barge_task: asyncio.Task | None = None
        self._barge_gen = 0
        self._barge_listen_evt: asyncio.Event | None = None
        self._await_false_check = False
        self._barge_user_spoke = False
        self._last_jpeg: bytes | None = None

    def _emit(self, kind: str, payload: dict | None = None) -> None:
        fn = self._on_event
        if callable(fn):
            try:
                fn(kind, payload if isinstance(payload, dict) else {})
            except Exception:  # noqa: BLE001 — UI 回调异常不能打断会话清理
                pass

    def _feed_user_asr(self, pcm16: bytes, *, can_listen: bool) -> None:
        """切句并后台转写用户语音，供 UI 的「你问」实时上屏（失败静默）。"""
        if self._user_tap is None or not callable(self._user_asr_fn):
            return
        segments = self._user_tap.feed(pcm16, can_listen=can_listen)
        for seg in segments:
            self._transcribe_user_segment(seg)

    def _transcribe_user_segment(self, pcm16: bytes) -> None:
        if self._user_asr_busy or self._stop.is_set():
            return
        fn = self._user_asr_fn
        loop = self._loop
        if not callable(fn):
            return
        self._user_asr_busy = True

        def _work() -> None:
            text = ""
            try:
                text = str(fn(pcm16) or "").strip()
            except Exception:  # noqa: BLE001 — 本地 ASR 失败不影响实时会话
                text = ""

            def _done() -> None:
                self._user_asr_busy = False
                if not text or self._stop.is_set():
                    return
                cleaned = text.strip()
                if len(cleaned) < 2:
                    return
                now = time.time()
                if (cleaned == self._user_last_text
                        and now - self._user_last_text_ts < 3.0):
                    return
                if cleaned in self._text_buf and len(cleaned) >= 4:
                    # 过滤扬声器尾音被本地 ASR 误收成用户问题
                    return
                self._user_last_text = cleaned
                self._user_last_text_ts = now
                self._emit("user_text", {"text": cleaned[:80]})

            if loop is not None:
                try:
                    loop.call_soon_threadsafe(_done)
                    return
                except Exception:  # noqa: BLE001
                    pass
            _done()

        try:
            threading.Thread(target=_work, name="kitchen-omni-user-asr",
                             daemon=True).start()
        except Exception:  # noqa: BLE001
            self._user_asr_busy = False

    def _latest_jpeg(self) -> bytes | None:
        fn = self.frame_fn
        if fn is None:
            return None
        try:
            raw = fn()
        except Exception:  # noqa: BLE001
            return None
        if raw is None:
            return None
        if isinstance(raw, (str, os.PathLike)):
            try:
                raw = Path(raw).read_bytes()
            except OSError:
                return None
        if not isinstance(raw, (bytes, bytearray)):
            return None
        data = bytes(raw)
        if (4 <= len(data) <= MAX_JPEG
                and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
            return data
        return None

    async def _wait_ready(self, session: RealtimeSession) -> None:
        deadline = time.monotonic() + max(0.05, float(self.config.ready_timeout_s))
        poll = max(0.01, float(self.config.poll_s))
        await session.start()
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"等待{self._backend}会话超时")
            try:
                event = await asyncio.wait_for(
                    session.receive(), timeout=min(poll, max(0.01, remaining)))
            except asyncio.TimeoutError:
                continue
            kind = event.get("type")
            if kind == "queued":
                pos = event.get("position")
                text = "模型排队中" if pos is None else f"模型排队中（第 {pos} 位）"
                self._emit("status", {"text": text})
            elif kind == "ready":
                return
            elif kind == "error":
                msg = event.get("message") or ""
                code = event.get("code", "unknown")
                raise RuntimeError(f"{self._backend} 会话错误：{code}{(' ' + msg) if msg else ''}")
            elif kind == "closed":
                reason = str(event.get("reason", "") or "")
                raise RuntimeError(f"{self._backend} 会话已关闭"
                                   + (f"：{reason[:160]}" if reason else ""))

    async def _receive_loop(self, session: RealtimeSession, speaker) -> None:
        poll = max(0.01, float(self.config.poll_s))
        while not self._stop.is_set():
            try:
                event = await asyncio.wait_for(session.receive(), timeout=poll)
            except asyncio.TimeoutError:
                continue
            kind = event.get("type")
            if kind == "text":
                if self._drop_until_listen:
                    continue
                delta = str(event.get("text", "") or "")
                if delta:
                    self._last_output_ts = time.monotonic()
                    self._text_buf = (self._text_buf + delta)[-600:]
                    shown = (_local_display_text(self._text_buf)
                             if session.is_local else self._text_buf)
                    if shown:
                        self._emit("text", {"text": shown})
            elif kind == "listen":
                self._drop_until_listen = False
                self._text_buf = ""
                # 作答刚结束的 0.5s 尾音窗不采本地 ASR，避免把扬声器余音当成用户提问
                self._user_ignore_until = time.monotonic() + 0.5
                if self._speaking:
                    self._speaking = False
                    self._emit("speaking", {"on": False})
                if self._barge_listen_evt is not None:
                    self._barge_listen_evt.set()
                self._emit("listen", {})
            elif kind == "audio":
                if self._drop_until_listen:
                    # 打断后旧回答可能还有几片在途音频，丢弃直到服务端 listen。
                    continue
                if self._await_false_check:
                    # 服务端已经开始回新回答：按真打断处理，丢弃暂停的旧分片。
                    self._barge_user_spoke = True
                    self._await_false_check = False
                    discard = getattr(speaker, "discard_suspended", None)
                    if callable(discard):
                        with suppress(Exception):
                            discard()
                try:
                    pcm = float24_to_cam2(event.get("pcm_f32_24k", b""))
                except Exception:  # noqa: BLE001 — 单块坏音频跳过，不打断会话
                    continue
                if pcm:
                    self._last_output_ts = time.monotonic()
                    if not self._speaking:
                        self._speaking = True
                        self._emit("speaking", {"on": True})
                    try:
                        # 与官方一致按 100ms 分片喂 aplay，stop() 可快速生效
                        for off in range(0, len(pcm), 4800):
                            speaker.put(pcm[off:off + 4800], 24000)
                    except Exception as e:  # noqa: BLE001
                        raise RuntimeError(f"播放失败：{type(e).__name__}: {e}") from e
            elif kind == "error":
                code = event.get("code", "unknown")
                raise RuntimeError(f"{self._backend} 会话错误：{code}")
            elif kind == "closed":
                if not self._stop.is_set():
                    raise RuntimeError(f"{self._backend} 会话已断开")

    def _input_pace_s(self) -> float:
        try:
            return max(0.0, float(getattr(self.config, "input_pace_s", 0.0) or 0.0))
        except (TypeError, ValueError):
            return 0.0

    async def _send_input_locked(self, session: RealtimeSession, pcm: bytes,
                                 jpeg: bytes, *, force_listen: bool = False) -> None:
        """调用方必须持有 _send_lock；所有 MAP input.append 在此按 1s 单元限速。

        打断（force_listen）与前缀重放、重放与恢复麦克风流之间若短于 1s 连发，
        MAP 会回 input_rate_exceeded 并断开会话（前屏只闪文字/直接退回巡检）。
        """
        pace = self._input_pace_s()
        last = float(self._last_input_ts or 0.0)
        if pace > 0 and last > 0:
            wait = last + pace - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        await session.send_input(pcm, jpeg, force_listen=force_listen)
        self._last_input_ts = time.monotonic()

    async def _send_loop(self, session: RealtimeSession, audio, units: asyncio.Queue,
                         recv_task: asyncio.Task) -> None:
        poll = max(0.01, float(self.config.poll_s))
        missing = 0
        while not self._stop.is_set() and not recv_task.done():
            try:
                healthy = audio.mic_healthy()
            except Exception:  # noqa: BLE001 — 无此接口视为健康
                healthy = True
            if not healthy:
                raise RuntimeError("麦克风无数据")
            try:
                unit = await asyncio.wait_for(units.get(), timeout=poll)
            except asyncio.TimeoutError:
                continue
            if self._stop.is_set():
                break
            if self._user_tap is not None:
                self._feed_user_asr(
                    unit,
                    can_listen=(not self._speaking and not self._drop_until_listen
                                and not self._barge_pending
                                and time.monotonic() >= self._user_ignore_until))
            jpeg = self._latest_jpeg()
            if jpeg is None:
                missing += 1
                if missing in (1, 3, 10):
                    self._emit("status", {"text": "等待摄像头画面…"})
                continue
            missing = 0
            self._last_jpeg = jpeg
            pcm = pcm16_to_float16k(unit)
            gen = self._barge_gen
            lock = self._send_lock
            if lock is None:
                await session.send_input(pcm, jpeg)
                self._last_input_ts = time.monotonic()
            else:
                async with lock:
                    if gen != self._barge_gen:
                        # 等待发送锁期间发生了打断：这条旧单元已由前缀重放覆盖。
                        continue
                    await self._send_input_locked(session, pcm, jpeg)
        if not self._stop.is_set() and recv_task.done():
            await recv_task  # 传播接收线程的异常（网络断开/服务端 error）

    def _start_initial_audio(self) -> asyncio.Future | None:
        """会话建连同时后台合成首问，隐藏 TTS/排队延迟。

        使用守护线程 + Future（不用默认线程池）：TTS 超时/结束会话时不必等
        卡住的 TTS 线程，`asyncio.run` 收尾也不会被默认 executor shutdown 拖住。
        """
        if not self.initial_question or not bool(getattr(self.config, "initial_audio", True)):
            return None
        fn = self._initial_audio_fn
        if fn is None:
            fn = lambda q: synthesize_initial_audio(q, self.config)  # noqa: E731
        try:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future = loop.create_future()
            q = self.initial_question

            def _work() -> None:
                try:
                    value = fn(q)
                except BaseException as e:  # noqa: BLE001 — 回传给事件循环
                    def _fail(err=e):
                        if not fut.done():
                            fut.set_exception(err)
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(_fail)
                else:
                    def _ok(val=value):
                        if not fut.done():
                            fut.set_result(val)
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(_ok)

            threading.Thread(target=_work, name="kitchen-omni-first-tts",
                             daemon=True).start()
            return fut
        except Exception as e:  # noqa: BLE001 — 合成准备失败不阻断普通会话
            self._emit("initial_question", {
                "ok": False, "reason": f"tts_start:{type(e).__name__}: {e}"[:160]})
            return None

    def _emit_initial_fail(self, reason: str) -> None:
        self._emit("initial_question", {
            "ok": False, "reason": str(reason or "failed")[:160]})

    async def _far_clock_sync(self, audio) -> None:
        """把 AEC 的 far 时钟追平 near（每 ~40ms 补推零静音）。

        2026-12-26 真板实测：官方 Speaker 的 keepalive 在播放结束后要等
        aplay 排水余量且把基准重置到当下，每说一句 far 就落后 near
        0.2–0.35s；固定 160ms 延迟下 `_far_read(near_n-delay)` 越界返回
        None，AEC 整段直通、far 门控恒为 0、TTS 回声反复误打断。
        这里直接按两端的样本计数补零，让 far_n 持续贴合 near_n。
        """
        rate = 16000
        margin = int(rate * 0.04)
        while not self._stop.is_set():
            await asyncio.sleep(0.04)
            aec = getattr(audio, "_aec", None)
            if aec is None:
                continue
            try:
                near_n = int(getattr(aec, "_near_n", 0))
                far_n = int(getattr(aec, "_far_n", 0))
                gap = near_n - far_n
                if gap > margin:
                    aec.push_far(b"\x00\x00" * min(gap, rate * 2))
            except Exception:
                pass

    async def _wait_initial_output_settle(self, player) -> None:
        """等会话刚建立时的欢迎语/首答输出结束，再注入首问音频。

        2026-12-26 真板实测：MAP 在 session.created 后立即输出一小段欢迎/回应，
        此时直接发首问会被服务端当成“回答中的普通 input”吞掉（无任何回答）。
        先等首个输出出现（最多 8s）并静默 0.7s（且扬声器已排空），再注入首问。
        """
        try:
            first_wait = float(getattr(
                self.config, "initial_output_wait_s", 0.0) or 0.0)
        except Exception:
            first_wait = 0.0
        if first_wait <= 0.0:
            return
        start = time.monotonic()
        seen = False
        while not self._stop.is_set():
            now = time.monotonic()
            if self._last_output_ts > 0:
                seen = True
            if seen:
                quiet = now - self._last_output_ts
                try:
                    playing = bool(player.playing())
                except Exception:
                    playing = False
                if quiet >= 0.7 and not playing:
                    return
                if now - start > 12.0:
                    return
            elif now - start > first_wait:
                return
            await asyncio.sleep(0.05)

    async def _deliver_initial_audio(self, prep_task: asyncio.Future,
                                     session: RealtimeSession,
                                     recv_task: asyncio.Task,
                                     player=None) -> None:
        """等 TTS 完成并把首问 PCM 送入实时会话；失败退回普通监听，不让用户卡死。"""
        timeout = max(1.0, float(getattr(self.config, "initial_tts_timeout_s", 45.0) or 45.0)) + 2.0
        deadline = time.monotonic() + timeout
        self._emit("status", {"text": "正在把刚才的问题交给 AI…"})
        while True:
            if self._stop.is_set():
                return
            if recv_task.done():
                await recv_task
                return
            if prep_task.done():
                try:
                    raw = prep_task.result()
                except asyncio.CancelledError:
                    self._emit_initial_fail("tts_cancelled")
                    return
                except Exception as e:  # noqa: BLE001
                    self._emit_initial_fail(f"tts:{type(e).__name__}: {e}")
                    return
                break
            if time.monotonic() >= deadline:
                prep_task.cancel()
                self._emit_initial_fail("tts_timeout")
                return
            await asyncio.sleep(0.02)
        try:
            pcm = _coerce_initial_pcm(raw)
        except Exception as e:  # noqa: BLE001
            self._emit_initial_fail(f"audio:{type(e).__name__}: {e}")
            return
        if not pcm:
            self._emit_initial_fail("empty_audio")
            return
        await self._send_initial_pcm(session, pcm, recv_task, player=player)

    async def _send_initial_pcm(self, session: RealtimeSession, pcm: bytes,
                                recv_task: asyncio.Task, player=None) -> None:
        try:
            units = initial_audio_units(pcm)
        except Exception as e:  # noqa: BLE001
            self._emit_initial_fail(f"audio:{type(e).__name__}: {e}")
            return
        if not units:
            self._emit_initial_fail("empty_audio")
            return
        jpeg = None
        deadline = time.monotonic() + 1.0
        while (jpeg is None and not self._stop.is_set()
               and not recv_task.done() and time.monotonic() < deadline):
            jpeg = self._latest_jpeg()
            if jpeg is None:
                await asyncio.sleep(0.03)
        if jpeg is None:
            if recv_task.done():
                await recv_task
                return
            self._emit_initial_fail("no_frame")
            return
        sent = 0
        warmup = 0 if session.is_local else MAP_FORCE_LISTEN_WARMUP_UNITS
        silence = b"\x00" * MAX_AUDIO
        pace = _initial_input_pace_s()
        try:
            if not session.is_local:
                # 2026-12-26 真板实测：MAP session.created 后 1.5–8.4s 会自发一段
                # 欢迎语；期间注入的首问会被当成“回答中 input”整段吞掉。先发
                # force_listen 静音帧中断欢迎语并等服务端回到 listen，再走热身+首问。
                self._drop_until_listen = True
                if player is not None:
                    try:
                        player.interrupt()
                    except Exception:
                        pass
                evt = self._barge_listen_evt
                if evt is not None:
                    evt.clear()
                jpeg = self._latest_jpeg() or jpeg
                async with self._send_lock:
                    await self._send_input_locked(session, silence, jpeg, force_listen=True)
                if evt is not None:
                    wait_s = max(0.05, float(getattr(self.config, "barge_listen_wait_s", 0.45)))
                    try:
                        await asyncio.wait_for(evt.wait(), timeout=wait_s)
                    except asyncio.TimeoutError:
                        pass
                self._drop_until_listen = False
                if pace > 0:
                    await asyncio.sleep(pace)
            if warmup:
                # MAP 忽略 force_listen_count：先喂 3 个静音单元让服务端消耗完
                # 强制 listen 热身，再送首问（否则首问 2-3 单元会被整段吞掉）。
                # 每个 1s 单元之间按真实时间限速，不能 0.12s 连发（会触发
                # input_rate_exceeded 断线）。
                for idx in range(warmup):
                    if self._stop.is_set():
                        return
                    if recv_task.done():
                        await recv_task
                        return
                    jpeg = self._latest_jpeg() or jpeg
                    async with self._send_lock:
                        await self._send_input_locked(session, silence, jpeg)
                    if pace > 0 and idx < warmup - 1:
                        await asyncio.sleep(pace)
                if pace > 0:
                    await asyncio.sleep(pace)  # 最后一个热身静音到首问音频之间
            for idx, unit in enumerate(units):
                if self._stop.is_set():
                    return
                if recv_task.done():
                    await recv_task
                    return
                jpeg = self._latest_jpeg() or jpeg
                async with self._send_lock:
                    await self._send_input_locked(session, unit, jpeg)
                sent += 1
                if pace > 0 and idx < len(units) - 1:
                    await asyncio.sleep(pace)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._emit_initial_fail(f"send:{type(e).__name__}: {e}")
            return
        self._emit("initial_question", {
            "ok": sent == len(units), "source": "tts",
            "chars": len(self.initial_question), "units": sent,
            "warmup_units": warmup,
            "seconds": round(len(pcm) / (4.0 * 16000.0), 2),
        })

    def _start_barge(self, onset, session, player, audio, units, ring, recv_task,
                     vad=None) -> None:
        if self._barge_pending or self._stop.is_set() or recv_task.done():
            return
        self._barge_pending = True
        self._barge_task = asyncio.create_task(
            self._handle_barge(onset, session, player, audio, units, ring, vad=vad))

    async def _handle_barge(self, onset, session, player, audio, units, ring,
                            vad=None) -> None:
        """近端 VAD 触发：本地立即停播清队列 → 发 force_listen → 等 listen → 实时节奏重放用户话头。

        MAP 的输入是流式的：force_listen 之后若把重放音频瞬间灌完，服务端会把它们
        当成打断之前的旧帧丢掉/合并（真板 12-23 实测只续答旧问题）。协议探针
        （map_fl_interrupt_probe）的通过姿态是 FL 静音帧 → 约 0.35s/listen → 每秒
        1 个 1s 音频单元；这里沿用同一节奏并等待服务端 listen 事件。
        """
        try:
            self._drop_until_listen = True
            self._text_buf = ""
            self._barge_user_spoke = False
            self._await_false_check = False
            if vad is not None:
                vad.reset_followup()
            payload = {"reason": "voice"}
            payload.update(getattr(self, "_barge_debug", {}) or {})
            self._emit("interrupted", payload)
            # 立刻停播并重建一个新的扬声器通道（旧队列/设备缓冲一并丢掉）；
            # 未播出的分片暂存在 player._suspended 供假打断恢复。
            await asyncio.to_thread(player.interrupt)
            # 停播后开始确认用户是否真的继续说（fake interruption 检测窗）。
            if vad is not None:
                vad.reset_followup()
                self._await_false_check = True
            jpeg = self._latest_jpeg() or self._last_jpeg
            if jpeg is None:
                await asyncio.sleep(0.15)
                jpeg = self._latest_jpeg() or self._last_jpeg
            if jpeg is not None:
                lock = self._send_lock
                if lock is None:
                    await self._send_barge_frames(session, units, ring, onset, jpeg)
                else:
                    async with lock:
                        await self._send_barge_frames(session, units, ring, onset, jpeg)
            self._emit("status", {"text": "已打断，正在听你说…"})
            # 服务端若迟迟不发 listen，2.5s 后自动恢复接收，避免永久丢弃新回答。
            gen = self._barge_gen
            async def _release_later():
                await asyncio.sleep(2.5)
                if gen == self._barge_gen:
                    self._drop_until_listen = False
            asyncio.create_task(_release_later())
            # 假打断恢复：1.5–2s 内用户没有继续说话（本地 post-AEC VAD 未确认，
            # 服务端也没回新回答），就把暂存的剩余 TTS 从断点续播，避免咳嗽/
            # 短噪声/回声把长回答直接掐断。
            timeout = float(getattr(self.config, "barge_false_timeout_s", 1.6) or 0.0)
            if (bool(getattr(self.config, "barge_resume_false", True))
                    and timeout > 0 and vad is not None):
                deadline = time.monotonic() + timeout
                while (not self._stop.is_set()
                       and gen == self._barge_gen
                       and not self._barge_user_spoke
                       and time.monotonic() < deadline):
                    await asyncio.sleep(0.05)
                if gen == self._barge_gen:
                    self._await_false_check = False
                    if self._barge_user_spoke:
                        player.discard_suspended()
                        self._emit("barge_confirmed", {"source": "followup"})
                    else:
                        self._drop_until_listen = False
                        resumed = player.resume_suspended()
                        self._emit("resumed", {
                            "chunks": resumed, "reason": "false_interruption"})
                        if resumed:
                            self._speaking = True
                            self._emit("speaking", {"on": True})
                            self._emit("status", {"text": "继续刚才的回答…"})
                        else:
                            self._emit("status", {"text": "请继续说吧…"})
                else:
                    self._await_false_check = False
                    player.discard_suspended()
            else:
                self._await_false_check = False
                player.discard_suspended()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._drop_until_listen = False
            self._emit("error", {"error": f"barge:{type(e).__name__}: {e}"})
        finally:
            self._barge_pending = False

    async def _send_barge_frames(self, session, units, ring, onset, jpeg: bytes) -> None:
        self._barge_gen += 1
        while True:
            try:
                units.get_nowait()
            except asyncio.QueueEmpty:
                break
        evt = self._barge_listen_evt
        if evt is not None:
            evt.clear()
        # 独立的静音 FL 控制帧：不能把用户话头只放在这一帧里（服务端会跳过解码）。
        await self._send_input_locked(session, b"\x00" * MAX_AUDIO, jpeg,
                                      force_listen=True)
        # 等 MAP 真正回到 listen（或短超时，兼容部分不立即回 listen 的实现）。
        if evt is not None and not evt.is_set():
            wait_s = max(0.05, float(getattr(self.config, "barge_listen_wait_s", 0.45)))
            try:
                await asyncio.wait_for(evt.wait(), timeout=wait_s)
            except asyncio.TimeoutError:
                pass
        pause_s = 0.35
        # 打断确认后再取完整话头：onset 只覆盖 0.4s 持续语音的中间点，
        # FL/listen 等待期间用户还在说；等一小段把尾音收进快照再重放，
        # 否则重放只有半句，服务端听不出新问题（真板 12-26 实测）。
        if pause_s > 0:
            await asyncio.sleep(pause_s)
        snapshot = (ring.snapshot(onset, time.monotonic(), pre_roll_s=0.5)
                    if ring is not None else b"")
        replay_units = pcm16_16k_units(snapshot)
        gap = max(0.0, float(getattr(self.config, "barge_replay_gap_s", 0.95)))
        for i, unit in enumerate(replay_units):
            if self._stop.is_set():
                return
            jpeg = self._latest_jpeg() or jpeg
            await self._send_input_locked(session, unit, jpeg)
            if i + 1 < len(replay_units) and gap > 0:
                # 实时流式节奏：1s 单元按 ~1s 间隔送，太快会被服务端当旧帧合并/丢弃。
                await asyncio.sleep(gap)

    async def run(self) -> None:
        audio = None
        speaker = None
        player: PacedSpeaker | None = None
        session: RealtimeSession | None = None
        recv_task: asyncio.Task | None = None
        sync_task: asyncio.Task | None = None
        prep_task: asyncio.Future | None = None
        paused = False
        try:
            prep_task = self._start_initial_audio()
            # 进入实时问答即暂停本地常驻语音监听（含排队/建连阶段），
            # 避免本地口令在 o 会话还没 ready 时改页面/触发步骤执行。
            if callable(self._before_audio):
                try:
                    self._before_audio()
                except Exception:  # noqa: BLE001
                    pass
                paused = True
            if self._protocol == "local":
                if (os.environ.get("KITCHEN_ENV") or "dev").strip().lower() in ("", "dev"):
                    try:
                        from . import local_omni
                        await asyncio.to_thread(local_omni.ensure_service)
                    except Exception as e:  # noqa: BLE001 — 起服务失败由建连报错兜底
                        print(f"[kitchen] 本机 Omni 服务启动异常：{type(e).__name__}: {e}",
                              file=__import__("sys").stderr)
                        self._emit("status", {"text": "本机实时问答启动稍慢，正在重试…"})
                self._emit("status", {"text": "连接本机 Omni…"})
            else:
                self._emit("status", {"text": "连接 MAP…"})
            async with self._ws_connect(self.config.api_key, self._url) as ws:
                has_initial = bool(
                    self.initial_question
                    and bool(getattr(self.config, "initial_audio", True)))
                session = RealtimeSession(ws, self.prompt, protocol=self._protocol,
                                          initial_turn=has_initial)
                await self._wait_ready(session)
                if self._stop.is_set():
                    return
                if self.config.audio_settle_s > 0:
                    await asyncio.sleep(self.config.audio_settle_s)
                if self.audio_factory is None:
                    raise RuntimeError("本机音频通道不可用" if self._protocol == "local"
                                       else "板端音频通道不可用")
                audio = self.audio_factory()
                speaker = audio.start_speaker()
                self._send_lock = asyncio.Lock()
                self._barge_listen_evt = asyncio.Event()
                self._barge_gen = 0
                self._drop_until_listen = False
                self._barge_pending = False
                self._await_false_check = False
                self._barge_user_spoke = False
                player = InterruptiblePlayer(audio, speaker)
                loop = asyncio.get_running_loop()
                self._loop = loop
                units: asyncio.Queue = asyncio.Queue(maxsize=8)

                def _put(unit: bytes) -> None:
                    if self._stop.is_set():
                        return
                    try:
                        units.put_nowait(unit)
                    except asyncio.QueueFull:
                        try:
                            units.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                        with suppress(Exception):
                            units.put_nowait(unit)

                def _on_unit(unit, _t=None):
                    if not isinstance(unit, (bytes, bytearray)) or not unit:
                        return
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(_put, bytes(unit))

                audio.set_on_unit(_on_unit)
                # 近端 VAD + 前缀缓冲：只在模型播放期间检测，触发后走
                # _handle_barge（stop/清队列 → force_listen → 重放用户话头）。
                vad = None
                ring = None
                if bool(getattr(self.config, "barge_in", True)):
                    vad = omni_barge.BargeVad(
                        threshold=float(getattr(self.config, "barge_threshold", 0.06)),
                        max_threshold=float(getattr(self.config, "barge_max_threshold", 0.25)),
                        echo_ratio=float(getattr(self.config, "barge_echo_ratio", 1.6)),
                        far_ratio=float(getattr(self.config, "barge_far_ratio", 4.0)),
                        min_speech_s=float(getattr(self.config, "barge_min_speech_s", 0.40)),
                        gap_s=float(getattr(self.config, "barge_gap_s", 0.20)),
                        warmup_s=float(getattr(self.config, "barge_warmup_s", 0.35)),
                        cooldown_s=float(getattr(self.config, "barge_cooldown_s", 1.2)),
                        followup_min_speech_s=float(getattr(
                            self.config, "barge_followup_min_speech_s", 0.25)),
                    )
                    ring = omni_barge.BargeAudioBuffer()

                    _aec_obj = getattr(audio, "_aec", None)
                    _aec_cache = [0.0, True, {}]

                    def _aec_ready(now):
                        if _aec_obj is None or not bool(getattr(
                                self.config, "barge_require_aec", True)):
                            return True
                        if now - _aec_cache[0] < 0.15:
                            return _aec_cache[1]
                        _aec_cache[0] = now
                        try:
                            st = _aec_obj.stats()
                            _aec_cache[2] = st
                            min_sup = float(getattr(
                                self.config, "barge_min_aec_suppress_db", 3.0))
                            sup = float(st.get("suppress_db", 999.0))
                            _aec_cache[1] = (bool(st.get("locked"))
                                             and bool(st.get("adapted"))
                                             and sup >= min_sup)
                        except Exception:
                            _aec_cache[1] = False
                        return _aec_cache[1]

                    def _far_rms_for(nbytes, _aec=_aec_obj):
                        # 读 AEC 实际对齐到当前近端时间轴的 far 参考 RMS；
                        # 在 _aec.cancel 内部 _near_n 已递增，故回退一个块长。
                        if _aec is None or not nbytes:
                            return 0.0
                        try:
                            n = max(1, int(nbytes) // 2)
                            near_n = int(getattr(_aec, "_near_n", 0))
                            far_n = int(getattr(_aec, "_far_n", 0))
                            delay = int(getattr(_aec, "_delay", 0))
                            start = min(near_n - n - delay, far_n - n)
                            seg = _aec._far_read(max(0, start), n)
                            return far_ref_rms(seg)
                        except Exception:
                            return 0.0

                    def _on_live(pre, post, deep=False, raw=None, _vad=vad, _ring=ring,
                                 _player=player, _units=units):
                        now = time.monotonic()
                        # 重放用 post-AEC/pre-duck：post 在播放期被 duck 到 0.2，
                        # 重放给 MAP 会小 14dB，ASR 容易听错/听不到。
                        _ring.append(now, pre)
                        _speaking = _player.playing()
                        playing = _speaking
                        _aec_ok = _aec_ready(now)
                        if playing and not _aec_ok:
                            # AEC 未锁定/未收敛时板端回声就是原始满幅麦克风信号，
                            # 纯能量 VAD 会把 TTS 回声当真打断；先只缓冲不触发。
                            playing = False
                        far_rms = _far_rms_for(len(pre))
                        if not playing and self._await_false_check:
                            if _vad.feed_followup(pre, now, far_rms=far_rms,
                                                  deep=bool(deep)):
                                self._barge_user_spoke = True
                                self._await_false_check = False
                                with suppress(Exception):
                                    _player.discard_suspended()
                                with suppress(RuntimeError):
                                    loop.call_soon_threadsafe(
                                        lambda: self._emit(
                                            "barge_confirmed", {"source": "followup"}))
                        try:
                            _rms_now = omni_barge.pcm16_rms(pre)
                            _raw_now = omni_barge.pcm16_rms(raw) if raw else 0.0
                            _base_now = float(_vad._baseline(now))
                            _thr_now = float(_vad._threshold(
                                _base_now, far_rms, bool(deep)))
                        except Exception:
                            _rms_now = _raw_now = _base_now = _thr_now = 0.0
                        onset = _vad.feed(pre, now, playing=playing,
                                          deep=bool(deep), far_rms=far_rms)
                        try:
                            _st = _aec_obj.stats() if _aec_obj is not None else {}
                            self._barge_debug = {
                                "rms": round(_rms_now, 4),
                                "raw": round(_raw_now, 4),
                                "far": round(float(far_rms), 4),
                                "base": round(_base_now, 4),
                                "thr": round(_thr_now, 4),
                                "probe": "aec" if raw is not None else "duck",
                                "aec_delay": _st.get("delay_ms"),
                                "far_s": round(float(_st.get("far_s", 0.0)), 1),
                                "near_s": round(float(_st.get("near_s", 0.0)), 1),
                                "locked": _st.get("locked"),
                                "adapted": _st.get("adapted"),
                                "sup": round(float(_st.get("suppress_db", 0.0)), 1),
                                "deep": bool(deep),
                            }
                            _pr = self.__dict__.setdefault("_barge_probe", {
                                "t": 0.0, "n": 0, "max_rms": 0.0, "max_raw": 0.0,
                                "max_far": 0.0, "max_thr": 0.0, "above": 0,
                            })
                            _pr["n"] += 1
                            _pr["max_rms"] = max(_pr["max_rms"], _rms_now)
                            _pr["max_raw"] = max(_pr["max_raw"], _raw_now)
                            _pr["max_far"] = max(_pr["max_far"], float(far_rms))
                            _pr["max_thr"] = max(_pr["max_thr"], _thr_now)
                            if _rms_now >= _thr_now:
                                _pr["above"] += 1
                            if now - _pr["t"] >= 0.28:
                                _pr["t"] = now
                                _st2 = _aec_cache[2] or {}
                                self._emit("barge_probe", {
                                    "rms": round(_pr["max_rms"], 3),
                                    "raw": round(_pr["max_raw"], 3),
                                    "far": round(_pr["max_far"], 3),
                                    "thr": round(_pr["max_thr"], 3),
                                    "above": _pr["above"], "n": _pr["n"],
                                    "play": bool(playing),
                                    "speak": bool(_speaking),
                                    "ready": bool(_aec_ok),
                                    "locked": _st2.get("locked"),
                                    "adapted": _st2.get("adapted"),
                                    "sup": round(float(_st2.get("suppress_db", 0.0)), 1),
                                    "far_s": round(float(_st2.get("far_s", 0.0)), 1),
                                    "near_s": round(float(_st2.get("near_s", 0.0)), 1),
                                    "probe": "aec" if raw is not None else "duck",
                                })
                                _pr.update({"n": 0, "max_rms": 0.0,
                                            "max_raw": 0.0, "max_far": 0.0,
                                            "max_thr": 0.0, "above": 0})
                        except Exception:
                            pass
                        if onset is not None and not self._barge_pending:
                            with suppress(RuntimeError):
                                loop.call_soon_threadsafe(
                                    lambda o=onset: self._start_barge(
                                        o, session, _player, audio, _units, _ring,
                                        recv_task, vad=_vad))
                    _install_near_probe(audio, _on_live)
                # 先启动接收协程，再立刻开本机麦克风（首答播放期间就能被插话打断，
                # AEC 也能在欢迎语/首答期间完成 far 自适应），最后再注入首问音频。
                recv_task = asyncio.create_task(self._receive_loop(session, player))
                self._emit("ready", {"mode": "inline"})
                audio.start_mic()
                sync_task = asyncio.create_task(self._far_clock_sync(audio))
                if prep_task is not None:
                    await self._deliver_initial_audio(prep_task, session, recv_task,
                                                      player=player)
                    # 初始化期间麦克风已经开着，队列里的旧音频不能当新 turn 发出去。
                    while True:
                        try:
                            units.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                await self._send_loop(session, audio, units, recv_task)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 失败结构化上报，UI 转人工/交接
            if not self._stop.is_set():
                self._emit("error", {"error": f"{type(e).__name__}: {e}"})
        finally:
            if sync_task is not None:
                sync_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await sync_task
            if self._barge_task is not None:
                if not self._barge_task.done():
                    self._barge_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self._barge_task
            if prep_task is not None:
                if not prep_task.done():
                    prep_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await prep_task
            if recv_task is not None:
                if not recv_task.done():
                    recv_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await recv_task
            if session is not None:
                with suppress(Exception):
                    await session.close()
            if player is not None:
                with suppress(Exception):
                    player.stop()
            if audio is not None:
                with suppress(Exception):
                    audio.stop_mic()
                with suppress(Exception):
                    audio.stop_speaker()
            if paused and callable(self._after_audio):
                with suppress(Exception):
                    self._after_audio()
            self._emit("stopped", {})


# ---------------------------------------------------------------- 会话管理
class OmniMode:
    """线程化实时会话管理：预检 → 进程内会话；不可用/连接前失败 → P0 交接到官方应用。"""

    def __init__(self, config: OmniConfig, *, frame_fn: Callable[[], Any] | None = None,
                 audio_factory: Callable[[], Any] | None = None,
                 ws_connect: Callable[[str, str], Any] | None = None,
                 before_audio: Callable[[], None] | None = None,
                 after_audio: Callable[[], None] | None = None,
                 handoff_available: bool | None = None,
                 switch_fn: Callable[[str], bool] | None = None,
                 initial_audio_fn: Callable[[str], Any] | None = None):
        self.config = config
        self.initial_audio_fn = initial_audio_fn
        self.frame_fn = frame_fn
        self.audio_factory = audio_factory
        self.ws_connect = ws_connect
        self.before_audio = before_audio
        self.after_audio = after_audio
        self._handoff_override = handoff_available
        self._switch_fn = switch_fn or switch_app
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._session_seq = 0
        self._active_id: int | None = None
        self._active_ready = False

    def inline_unavailable_reason(self) -> str:
        if not self.config.enabled:
            return "实时问答已关闭"
        is_local = _normalize_protocol(getattr(self.config, "protocol", "map"),
                                       self.config.ws_url) == "local"
        if not is_local and not self.config.api_key:
            return "未配置 MAP_API_KEY"
        if self.frame_fn is None:
            return "实时画面未开启"
        if self.audio_factory is None:
            return "本机音频通道不可用" if is_local else "板端音频通道不可用"
        if self.ws_connect is None and not websockets_available():
            return "缺 websockets 依赖"
        return ""

    def handoff_available(self) -> bool:
        if not self.config.enabled:
            return False
        if _normalize_protocol(getattr(self.config, "protocol", "map"),
                               self.config.ws_url) == "local":
            return False
        if self._handoff_override is not None:
            return bool(self._handoff_override)
        return handoff_target_available(self.config)

    def available(self) -> bool:
        if not self.config.enabled:
            return False
        return not self.inline_unavailable_reason() or self.handoff_available()

    def start(self, context: dict | None = None) -> dict:
        with self._lock:
            if not self.config.enabled:
                return {"ok": False, "error": "实时问答已关闭"}
            if self._thread is not None and self._thread.is_alive():
                return {"ok": True, "mode": "inline",
                        "session_id": self._active_id, "already": True}
            reason = self.inline_unavailable_reason()
            if reason:
                if self.handoff_available():
                    return {"ok": False, "handoff": self.config.handoff_app,
                            "reason": reason}
                return {"ok": False, "error": reason}
            self._session_seq += 1
            sid = self._session_seq
            stop = threading.Event()
            self._stop_event = stop
            self._active_id = sid
            self._active_ready = False
            ctx = context if isinstance(context, dict) else {}
            events_cb = ctx.get("on_event") if callable(ctx.get("on_event")) else None
            prompt = build_system_prompt(ctx, self.config.system_prompt)

            def emit(kind: str, payload: dict | None = None) -> None:
                data = dict(payload or {})
                with self._lock:
                    is_active = self._active_id == sid
                    ready_now = (kind == "ready")
                    if ready_now and is_active:
                        self._active_ready = True
                    ready_flag = self._active_ready
                if not is_active:
                    return
                if (kind == "error" and not ready_flag and not stop.is_set()
                        and self.handoff_available()):
                    data.setdefault("handoff", self.config.handoff_app)
                if callable(events_cb):
                    try:
                        events_cb(sid, kind, data)
                    except Exception:  # noqa: BLE001
                        pass

            initial_question = str(ctx.get("initial_question") or "").strip()[:160]
            engine = RealtimeEngine(
                config=self.config, frame_fn=self.frame_fn,
                audio_factory=self.audio_factory, ws_connect=self.ws_connect,
                prompt=prompt, stop_event=stop, on_event=emit,
                before_audio=self.before_audio, after_audio=self.after_audio,
                initial_question=initial_question,
                initial_audio_fn=self.initial_audio_fn,
                user_asr_fn=ctx.get("user_asr_fn"),
            )

            def _worker() -> None:
                try:
                    asyncio.run(engine.run())
                except Exception as e:  # noqa: BLE001
                    if not stop.is_set():
                        emit("error", {"error": f"{type(e).__name__}: {e}"})
                finally:
                    with self._lock:
                        if self._active_id == sid:
                            self._thread = None
                            self._stop_event = None
                            self._active_id = None
                            self._active_ready = False

            t = threading.Thread(target=_worker, name=f"kitchen-omni-{sid}", daemon=True)
            self._thread = t
            t.start()
            return {"ok": True, "mode": "inline", "session_id": sid}

    def stop(self, timeout: float = 4.0) -> None:
        with self._lock:
            stop = self._stop_event
            t = self._thread
        if stop is not None:
            stop.set()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(max(0.0, float(timeout)))
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None
                self._stop_event = None
                self._active_id = None
                self._active_ready = False

    def switch_to_handoff(self, app_id: str | None = None) -> bool:
        return bool(self._switch_fn(str(app_id or self.config.handoff_app)))