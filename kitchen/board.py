#!/usr/bin/env python3
"""松果CAM 板端适配层（qa profile）：相机、屏幕、语音、推送。

实测口径（2026-12-20，M5stack 松果CAM / MaixCAM2，Ubuntu 22.04 aarch64）：
- 相机：maix.camera.Camera(640,480,FMT_RGB888)；**刚开相机前几帧严重过曝**
  （灰度均值 234，约 2s 后才回落到 130 左右）→ capture 先预热 warmup_frames 帧；
  RealtimeCamera 常驻读帧只需 0.5s 过曝窗即可发布首帧（见 RealtimeCamera 注释）。
  JPEG 必须在 `close()` 之后才交给模型（AX_POOL 约束，见 env/qa.yaml）。
- 语音：MAP `/v1/audio/speech`（VoxCPM2）返回 SSE `speech.audio.delta`，
  base64 音频拼成 WAV；播放必须指定 ALSA 设备 `plughw:0,1`（`aplay` 默认设备
  在板上会报 audio open error）。
- 屏幕：maix.display.Display() + image.Image.draw_string，字体用板载
  SourceHanSansCN-Regular.otf（同官方 MiniCPM-V 应用）。
- 独占：全程写 `/maixapp/modelbest/run/busy`（进程号），退出仅删自己的。
"""
from __future__ import annotations

import array
import base64
import hashlib
import inspect
import json
import math

try:  # Python 3.12/3.13 板上可用；C 实现比纯 Python 循环快两个数量级
    import audioop as _audioop
    _audioop.rms(b"\x00\x00", 2)
except Exception:  # pragma: no cover - 无 audioop 时回落纯 Python 实现
    _audioop = None
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from . import brand, settings
from .user_text import friendly_patrol_alert, friendly_spoken_text

DEFAULT_BUSY_LOCK = "/maixapp/modelbest/run/busy"
BOARD_FONT = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
DEFAULT_WAKE_WORDS = ("我出门了", "我回来了", "我在这里")


# ---------------------------------------------------------------- busy 独占锁
@contextmanager
def busy_lock(path: str | Path | None = DEFAULT_BUSY_LOCK):
    """占用期间写进程号；退出时仅当文件仍属于本进程才删除。

    板端路径不可写/不存在时退化为 no-op（dev/测试宿主不因此崩），但会打 stderr。
    """
    p = Path(path) if path else None
    held = False
    if p is not None:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(os.getpid()), encoding="utf-8")
            held = True
        except OSError as e:
            print(f"[kitchen] busy 锁写入失败：{type(e).__name__}: {e}", file=sys.stderr)
    try:
        yield
    finally:
        if held:
            try:
                if p.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    p.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------- 相机采集
class BoardCamera:
    """松果CAM 取帧：预热防过曝 → 抓一帧 JPEG → 立刻 close()。"""

    def __init__(self, width: int = 640, height: int = 480,
                 jpeg_quality: int = 80, warmup_frames: int = 5,
                 warmup_interval: float = 0.35, _maix=None):
        self.width = width
        self.height = height
        self.jpeg_quality = jpeg_quality
        self.warmup_frames = max(0, int(warmup_frames))
        self.warmup_interval = float(warmup_interval)
        self._maix = _maix

    def _modules(self):
        if self._maix is not None:
            return self._maix
        from maix import camera, image  # 延迟导入：dev 宿主无 maix 包
        return camera, image

    def capture(self, out_path: str | Path) -> str:
        camera, image = self._modules()
        cam = camera.Camera(self.width, self.height, image.Format.FMT_RGB888)
        try:
            for _ in range(self.warmup_frames):
                if self.warmup_interval:
                    time.sleep(self.warmup_interval)
                cam.read(True)
            img = cam.read(True)
            jpg = img.to_jpeg(self.jpeg_quality)
            data = bytes(jpg.to_bytes()) if hasattr(jpg, "to_bytes") else bytes(jpg)
        finally:
            cam.close()
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p)


def make_capture_fn(out_dir: str | Path,
                    camera: BoardCamera | None = None) -> Callable[[dict], str]:
    """生成 patrol(capture_fn=...) 用的取帧函数：每目标一张带时间戳的 JPEG。"""
    cam = camera or BoardCamera()
    out = Path(out_dir)

    def capture(target) -> str:
        tid = (target or {}).get("id", "frame") if isinstance(target, dict) else "frame"
        tid = "".join(c if c.isalnum() or c in "_-" else "_" for c in str(tid)) or "frame"
        name = f"{tid}_{time.strftime('%Y%m%d-%H%M%S')}_{time.time_ns() % 1_000_000:06d}.jpg"
        return cam.capture(out / name)

    return capture


# ---------------------------------------------------------------- 屏幕
_NO_LINE_START = set("，。、；：！？）】》」』…—·,.!?;:)]}%‰℃”’")
_NO_LINE_END = set("（【《「『([{“‘")


def _wrap_text(text: str, width: int) -> list[str]:
    """按显示宽度折行（CJK 字符按 1 计），遵守中文避头尾禁则：
    - 行首不出现 ，。、；：！？）】》」』 等标点/闭括号；
    - 行尾不出现 （【《「『 等开括号；
    - 尽量不拆开连续的英文/数字串（如 300g）。
    宁可一行少 1~2 个字，也不让标点孤零零掉到下一行（2.4" 屏上很刺眼）。"""
    width = max(4, int(width))
    lines: list[str] = []
    for raw in str(text or "").splitlines() or [""]:
        while len(raw) > width:
            cut = width
            guard = 0
            while cut > 1 and guard < width:
                guard += 1
                nxt = raw[cut] if cut < len(raw) else ""
                prev = raw[cut - 1]
                if nxt in _NO_LINE_START or prev in _NO_LINE_END:
                    cut -= 1
                    continue
                # 不把 ascii 字母数字串拆两半（单位/克数/时间）
                if (nxt.isascii() and nxt.isalnum()
                        and prev.isascii() and prev.isalnum()):
                    cut -= 1
                    continue
                break
            if cut <= 1:
                cut = width
            lines.append(raw[:cut])
            raw = raw[cut:]
        lines.append(raw)
    return lines


class BoardScreen:
    """2.4" 触摸屏告警卡（离线可用；maix 不可用时退化为 console）。"""

    def __init__(self, font: str = BOARD_FONT, _maix=None, _fallback: bool = True):
        self.font = font
        self._maix = _maix
        self._fallback = _fallback
        self._disp = None
        self._canvas = None
        self._w = 0
        self._h = 0

    def _modules(self):
        if self._maix is not None:
            return self._maix
        from maix import display, image
        return display, image

    def _init(self):
        if self._disp is not None:
            return
        display, image = self._modules()
        try:
            if self.font and Path(self.font).exists() and hasattr(image, "load_font"):
                image.load_font("zh", self.font, size=22)
                image.set_default_font("zh")
        except Exception as e:  # noqa: BLE001 — 字体加载失败仍可画英文
            print(f"[kitchen] 字体加载失败：{type(e).__name__}: {e}", file=sys.stderr)
        self._disp = display.Display()
        self._w = int(self._disp.width())
        self._h = int(self._disp.height())
        self._canvas = image.Image(self._w, self._h, bg=image.Color.from_rgb(13, 18, 29))

    def show(self, text: str) -> bool:
        text = friendly_patrol_alert(text)
        try:
            self._init()
            _, image = self._modules()
            c = self._canvas
            c.draw_rect(0, 0, self._w, self._h, image.Color.from_rgb(13, 18, 29), thickness=-1)
            c.draw_string(16, 12, brand.BRAND_TITLE, image.Color.from_rgb(244, 249, 255),
                          scale=0.8)
            lines = _wrap_text(text, max(8, (self._w - 32) // 22))
            y = 68
            for line in lines[:8]:
                c.draw_string(16, y, line, image.Color.from_rgb(255, 196, 102), scale=0.78)
                y += 34
            self._disp.show(c)
            return True
        except Exception as e:  # noqa: BLE001
            # 屏被 launcher 占用时 VO init failed（launcher 运行中从 SSH 跑会这样）：
            # 不能算已执行——返回 False，让 actions 不把它记进 actions。
            print(f"[kitchen] 屏幕显示失败：{type(e).__name__}: {e}", file=sys.stderr)
            if self._fallback:
                print(f"<screen_alert> {text}", file=sys.stderr)
            return False


# ---------------------------------------------------------------- 语音
def _parse_sse_audio(raw: bytes) -> bytes:
    """解析 MAP /v1/audio/speech 的 SSE：拼接 speech.audio.delta 的 base64 音频。"""
    chunks: list[bytes] = []
    for line in raw.decode("utf-8", "ignore").splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except json.JSONDecodeError:
            continue
        audio = ev.get("audio") if isinstance(ev, dict) else None
        if isinstance(audio, str) and audio:
            try:
                chunks.append(base64.b64decode(audio))
            except Exception:  # noqa: BLE001 — 坏块跳过，其他块仍可用
                continue
    return b"".join(chunks)


_REF_AUDIO_CACHE: dict[tuple[str, int, int], str] = {}
_REF_AUDIO_LOCK = threading.Lock()


def reference_audio_data_uri(path: str | Path | None) -> str | None:
    """把参考音频文件编码成 MAP `ref_audio` 可用的 data URI（进程内按 mtime/size 缓存）。

    VoxCPM2 官方用法指南明确：Voice Design 每次生成都会重新采样音色，只有参考音频
    （reference_wav_path / `ref_audio`）能稳定说话人音色。文件缺失时返回 None 并打印
    警告，调用方退回纯文本前缀（不阻断播报）。
    """
    raw = str(path or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    try:
        st = p.stat()
    except OSError as e:
        print(f"[kitchen] 音色参考音频不可读，退回文本音色描述：{p} ({e})",
              file=sys.stderr)
        return None
    if not p.is_file() or st.st_size <= 0:
        return None
    key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
    with _REF_AUDIO_LOCK:
        cached = _REF_AUDIO_CACHE.get(key)
    if cached is not None:
        return cached
    mime = "audio/mpeg" if p.suffix.lower() == ".mp3" else "audio/wav"
    uri = f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"
    with _REF_AUDIO_LOCK:
        # 只缓存最近用到的少量参考音频，避免长期驻留大量 base64
        if len(_REF_AUDIO_CACHE) > 8:
            _REF_AUDIO_CACHE.clear()
        _REF_AUDIO_CACHE[key] = uri
    return uri


def _reference_audio_signature(path: str | Path | None) -> str:
    raw = str(path or "").strip()
    if not raw:
        return "-"
    p = Path(raw).expanduser()
    try:
        st = p.stat()
        return f"{p.resolve()}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return f"{p}:missing"


def _callable_accepts_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def synthesize_speech(text: str, out_wav: str | Path, *, opener=None,
                      api_base: str | None = None, api_key: str | None = None,
                      model: str | None = None, timeout: float = 30,
                      reference_audio: str | Path | None = None) -> str:
    """MAP VoxCPM2 合成语音写入 out_wav；返回 WAV 路径。失败抛异常。

    reference_audio 非空时附带 MAP `ref_audio` data URI，锁定说话人音色（官方
    VoxCPM2 可控克隆接口；括号前缀只作为风格控制）。
    """
    base = (api_base or os.environ.get("MAP_API_BASE") or "").strip().rstrip("/")
    key = (api_key or settings.model_api_key() or "").strip()
    mdl = model or os.environ.get("VOXCPM_MODEL") or "VoxCPM2"
    if not base or not key or not str(text or "").strip():
        raise RuntimeError("TTS 配置不全（MAP_API_BASE / MAP_API_KEY / text）")
    payload: dict[str, object] = {"model": mdl, "input": str(text),
                                  "response_format": "wav"}
    ref_uri = reference_audio_data_uri(reference_audio)
    if ref_uri:
        payload["ref_audio"] = ref_uri
    req = urllib.request.Request(
        base + "/audio/speech",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"},
    )
    op = opener or urllib.request.urlopen
    effective_timeout = max(1.0, float(timeout or 30))
    deadline = time.monotonic() + effective_timeout
    with op(req, timeout=effective_timeout) as resp:
        reader = getattr(resp, "read", None)
        raw = b""
        if callable(reader):
            try:
                nparams = len(inspect.signature(reader).parameters)
            except (TypeError, ValueError):
                nparams = 0
            if nparams >= 1:
                # 分块读并检查总时限：socket timeout 只管单次 recv，服务端慢速滴流
                # 时 resp.read() 可能远超 timeout，把语音线程和常驻监听一起卡死。
                parts: list[bytes] = []
                while True:
                    if time.monotonic() > deadline:
                        raise TimeoutError("TTS 读取超时")
                    chunk = reader(65536)
                    if not chunk:
                        break
                    parts.append(chunk)
                raw = b"".join(parts)
            else:
                raw = reader()
    wav = _parse_sse_audio(raw)
    if len(wav) < 44:
        raise RuntimeError("TTS 未返回有效音频")
    p = Path(out_wav)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(wav)
    return str(p)


# aplay 是独占设备：提示音线程与 TTS 线程同时播放会报 Device or resource busy。
# 所有板端 WAV 播放统一串行（提示音 ~0.1s，TTS 等待很短，不会互相打断）。
_PLAY_WAV_LOCK = threading.Lock()


def play_wav(path: str | Path, *, device: str | None = None,
             timeout: float = 30) -> bool:
    """用 aplay 播 WAV；显式指定 `plughw:0,1`（板载默认设备会 open error）。"""
    dev = device or os.environ.get("KITCHEN_AUDIO_DEV") or "plughw:0,1"
    try:
        with _PLAY_WAV_LOCK:
            proc = subprocess.run(["aplay", "-q", "-D", dev, str(path)],
                                  timeout=timeout, capture_output=True)
        if proc.returncode != 0:
            print(f"[kitchen] aplay 失败 rc={proc.returncode}："
                  f"{proc.stderr.decode('utf-8', 'ignore')[:160]}", file=sys.stderr)
        return proc.returncode == 0
    except Exception as e:  # noqa: BLE001
        print(f"[kitchen] 播放失败：{type(e).__name__}: {e}", file=sys.stderr)
        return False


def _is_wav_file(path: str | Path) -> bool:
    """最小 WAV 校验：RIFF/WAVE 头 + 长度 >44；坏缓存不能拿去 aplay。"""
    try:
        p = Path(path)
        if p.stat().st_size <= 44:
            return False
        with p.open("rb") as f:
            head = f.read(12)
        return len(head) == 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    except OSError:
        return False


def write_beep_wav(path: str | Path, *, sample_rate: int = 16000) -> str:
    """生成不依赖网络的短提示音（两短音 880/1040Hz，约 0.3s）；用于 TTS 降级。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for freq, dur in ((880.0, 0.12), (0.0, 0.06), (1040.0, 0.12)):
        n = max(1, int(sample_rate * dur))
        for i in range(n):
            val = int(0.26 * 32767 * math.sin(2 * math.pi * freq * i / sample_rate)) if freq else 0
            frames += struct.pack("<h", val)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(bytes(frames))
    return str(p)


class VoiceSink:
    """voice_callout sink：VoxCPM2 合成 → aplay 播放；失败返回 False（动作不记已执行）。

    反脆弱（对齐官方最佳实践「告警不能赌网络」）：
    - cache_dir 可选：按「文本+模型」哈希持久化 WAV，命中直接播，免重复 MAP 合成；
      临时文件 + os.replace 原子落盘，坏 WAV 自动丢弃重试，容量有界（max_cache_files）；
    - fallback_beep：合成/缓存失败时生成并播放本地短提示音（仍失败才返回 False），
      断网也能让现场听到「有事发生」；默认关闭以保持旧调用/测试契约。
    """

    def __init__(self, *, synth=synthesize_speech, player=play_wav,
                 tmp_dir: str | None = None, cache_dir: str | None = None,
                 fallback_beep: bool = False, max_cache_files: int = 64,
                 beep_writer=write_beep_wav):
        self._synth = synth
        self._synth_accepts_ref = _callable_accepts_kwarg(synth, "reference_audio")
        self._synth_accepts_timeout = _callable_accepts_kwarg(synth, "timeout")
        try:
            synth_timeout = float(os.environ.get("KITCHEN_TTS_SYNTH_TIMEOUT", "12") or 12)
        except (TypeError, ValueError):
            synth_timeout = 12.0
        self._synth_timeout = max(3.0, min(30.0, synth_timeout))
        self._player = player
        self._player_accepts_timeout = _callable_accepts_kwarg(player, "timeout")
        self._tmp_dir = tmp_dir
        self.cache_dir = str(cache_dir) if cache_dir else None
        self.fallback_beep = bool(fallback_beep)
        try:
            self.max_cache_files = max(1, int(max_cache_files))
        except (TypeError, ValueError):
            self.max_cache_files = 64
        self._beep_writer = beep_writer
        self._seq = 0
        self._lock = threading.Lock()

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _cache_path(self, msg: str, profile=None) -> Path | None:
        if not self.cache_dir:
            return None
        model = str(os.environ.get("VOXCPM_MODEL")
                    or os.environ.get("KITCHEN_TTS_MODEL")
                    or settings.get("voice.model", "") or "voxcpm2").strip()
        if profile is not None:
            # 音色属于缓存身份（v4 起纳入参考音频签名 + ref/design 合成方式）：
            # 同一文本巡检男声/烹饪女声不能互相复用，换参考音频/指令或修复克隆
            # 合成方式后旧缓存（可能漂成极低沉/气声男声）也必须失效。
            ref_sig = _reference_audio_signature(
                getattr(profile, "reference_audio", ""))
            synth_kind = "ref" if ref_sig != "-" else "design"
            material = (f"v4\0{model}\0{profile.id}\0{synth_kind}\0"
                        f"{profile.instruction}\0{ref_sig}\0{str(msg)}")
        else:
            material = f"v1\0{model}\0{str(msg)}"
        key = hashlib.sha256(material.encode("utf-8", "ignore")).hexdigest()[:32]
        return Path(self.cache_dir) / f"tts_{key}.wav"

    def _prune_cache(self) -> None:
        d = Path(self.cache_dir) if self.cache_dir else None
        if d is None:
            return
        try:
            files = sorted(d.glob("tts_*.wav"), key=lambda p: p.stat().st_mtime)
            for p in files[:-self.max_cache_files]:
                try:
                    p.unlink()
                except OSError:
                    pass
        except Exception:  # noqa: BLE001 — 清理失败不影响本次播报
            pass

    def _safe_play(self, path: str | Path) -> bool:
        try:
            if self._player_accepts_timeout:
                return bool(self._player(
                    str(path), timeout=self._wav_play_timeout(path)))
            return bool(self._player(str(path)))
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 播放异常：{type(e).__name__}: {e}", file=sys.stderr)
            return False

    @staticmethod
    def _wav_play_timeout(path: str | Path, *, default: float = 30.0) -> float:
        """按音频真实时长给 aplay 一个有界超时，避免音频设备异常卡住几十秒。"""
        try:
            with wave.open(str(path), "rb") as w:
                rate = max(1, int(w.getframerate()))
                duration = float(w.getnframes()) / float(rate)
            return max(6.0, min(26.0, duration + 4.0))
        except Exception:  # noqa: BLE001 — 读不了头就退回默认超时
            return float(default)

    def _play_beep(self, seq: int) -> bool:
        d = Path(self._tmp_dir) if self._tmp_dir else Path(tempfile.gettempdir())
        out = d / f"kitchen_beep_{os.getpid()}_{seq}.wav"
        try:
            d.mkdir(parents=True, exist_ok=True)
            self._beep_writer(out)
            ok = self._safe_play(out)
            if ok:
                print("[kitchen] TTS 降级：已播放本地提示音", file=sys.stderr)
            return ok
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 本地提示音失败：{type(e).__name__}: {e}", file=sys.stderr)
            return False
        finally:
            try:
                out.unlink()
            except OSError:
                pass

    def _store_cache(self, src: Path, dst: Path, seq: int) -> None:
        """原子写入缓存：同目录临时文件写完再 os.replace，读者永远看不到半截 WAV。"""
        if src.resolve() == dst.resolve():
            return
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{seq}.tmp")
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        finally:
            try:
                if src.exists() and src != dst:
                    src.unlink()
            except OSError:
                pass
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def __call__(self, msg: str, *, mode: str | None = None) -> bool:
        """播报一条文本。

        mode 省略时保持旧行为（原样合成，兼容既有调用/测试）；传入 patrol/recipe
        时按 voice_profiles 加上 VoxCPM2 音色设计前缀，并按音色隔离缓存。
        """
        profile = None
        synth_text = str(msg)
        ref_audio = ""
        if mode is not None:
            from . import voice_profiles
            profile = voice_profiles.voice_profile(mode)
            ref_audio = str(getattr(profile, "reference_audio", "") or "").strip()
            if ref_audio and self._synth_accepts_ref:
                # 真机实测（2026-12-26）：MAP VoxCPM2 同时带 `ref_audio` 和括号
                # Voice Design 风格前缀时，会输出无浊音的气声/耳语（pyin voiced=0，
                # ZCR≈1–2kHz），听起来像怪异男声；只送参考音频 + 纯文本时稳定为
                # 参考音色（F0≈111Hz，voiced 正常）。克隆模式只用参考音频定音色。
                synth_text = str(msg)
            else:
                synth_text = voice_profiles.apply_voice_instruction(msg, profile.mode)
        seq = self._next_seq()
        cache_path: Path | None = None
        raw_cache = self._cache_path(msg, profile=profile)
        if raw_cache is not None:
            try:
                raw_cache.parent.mkdir(parents=True, exist_ok=True)
                cache_path = raw_cache
            except OSError as e:
                print(f"[kitchen] TTS 缓存目录不可用，改直连合成：{type(e).__name__}: {e}",
                      file=sys.stderr)
        if cache_path is not None and cache_path.exists():
            if _is_wav_file(cache_path):
                return self._safe_play(cache_path)
            try:
                cache_path.unlink()             # 坏缓存丢弃，重新合成
            except OSError:
                pass
        d = cache_path.parent if cache_path is not None else (
            Path(self._tmp_dir) if self._tmp_dir else Path(tempfile.gettempdir()))
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        out = d / f"kitchen_tts_{os.getpid()}_{seq}.wav"
        src: Path = out
        try:
            synth_kw: dict[str, object] = {}
            if ref_audio and self._synth_accepts_ref:
                synth_kw["reference_audio"] = ref_audio
            if self._synth_accepts_timeout:
                synth_kw["timeout"] = self._synth_timeout
            wav = self._synth(synth_text, out, **synth_kw)
            if wav:
                src = Path(wav)
        except Exception as e:  # noqa: BLE001 — 语音失败不能中断处置链
            print(f"[kitchen] TTS 失败：{type(e).__name__}: {e}", file=sys.stderr)
            for p in {out, src}:
                try:
                    p.unlink()
                except OSError:
                    pass
            return self._play_beep(seq) if self.fallback_beep else False
        if cache_path is not None:
            try:
                if not _is_wav_file(src):
                    raise ValueError("TTS 返回的不是有效 WAV")
                self._store_cache(src, cache_path, seq)
                self._prune_cache()
            except Exception as e:  # noqa: BLE001
                print(f"[kitchen] TTS 缓存落盘失败：{type(e).__name__}: {e}",
                      file=sys.stderr)
                for p in {out, src}:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                return self._play_beep(seq) if self.fallback_beep else False
            return self._safe_play(cache_path)
        try:
            return self._safe_play(src)
        finally:
            for p in {out, src}:
                try:
                    p.unlink()
                except OSError:
                    pass


def _tts_cache_dir() -> str | None:
    """TTS 缓存目录：显式 env/配置优先；qa/prod 默认持久缓存；关闭写 0/off。"""
    raw = os.environ.get("KITCHEN_TTS_CACHE")
    if raw is None:
        raw = settings.get("sinks.tts_cache_dir", None)
    if raw is None:
        if settings.profile() in ("qa", "prod"):
            return str(Path.home() / ".cache" / "zaoling" / "tts")
        return None
    val = str(raw).strip()
    if val.lower() in ("", "0", "off", "none", "false"):
        return None
    return str(Path(val).expanduser())


def _tts_fallback_beep() -> bool:
    raw = os.environ.get("KITCHEN_TTS_FALLBACK_BEEP")
    if raw is not None:
        return str(raw).strip().lower() not in ("0", "off", "false", "no", "")
    cfg = settings.get("sinks.tts_fallback_beep", None)
    if cfg is not None:
        return bool(cfg)
    return settings.profile() in ("qa", "prod")


def make_voice_sink(*, tmp_dir: str | None = None, cache_dir: str | None = None,
                    fallback_beep: bool | None = None):
    """按环境选择 TTS sink：dev 本地 VoxCPM2；qa/prod 保持 MAP VoxCPM2。"""
    if settings.profile() == "dev":
        backend = str(os.environ.get("KITCHEN_VOICE_TTS")
                      or settings.get("voice.tts", "") or "").strip().lower()
        if backend in ("local", "local_voxcpm2", "voxcpm2"):
            from . import local_voice
            return local_voice.make_local_voice_sink(tmp_dir=tmp_dir)
    try:
        max_files = int(os.environ.get("KITCHEN_TTS_CACHE_MAX_FILES", "64") or 64)
    except (TypeError, ValueError):
        max_files = 64
    return VoiceSink(
        tmp_dir=tmp_dir,
        cache_dir=cache_dir if cache_dir is not None else _tts_cache_dir(),
        fallback_beep=(_tts_fallback_beep() if fallback_beep is None else bool(fallback_beep)),
        max_cache_files=max_files,
    )


# ---------------------------------------------------------------- 推送 / sinks
def make_push_sink(kind: str = "generic"):
    """多通道推送 sink（默认飞书机器人）；当前通道凭据缺失返回 False（不伪装成已执行）。

    kind: "patrol" → 标题「灶灵 · 巡检告警」；"cook" → 标题「灶灵 · 做菜提醒」；
    其它（补图请求等）→ 标题「灶灵」。正文始终先过用户态脱敏。
    """
    from . import notifier

    titles = {
        "patrol": f"{brand.BRAND_NAME} · 巡检告警",
        "cook": f"{brand.BRAND_NAME} · 做菜提醒",
    }
    title = titles.get(str(kind or "").strip().lower(), brand.BRAND_NAME)

    def _ready_or_log() -> bool:
        if not notifier.channel_ready():
            ch = notifier.normalize_channel() or "未设置"
            print(f"[kitchen] 推送未配置（通道 {ch} 凭据缺失），跳过", file=sys.stderr)
            return False
        return True

    def push(msg: str) -> bool:
        if not _ready_or_log():
            return False
        safe_msg = friendly_patrol_alert(msg)
        try:
            # 修掉旧调用把正文当 channel 位置参数传的缺陷；标题/正文与 notifier.push_sink 对齐。
            return bool(notifier.send_wechat(title=title, content=safe_msg))
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 推送失败：{type(e).__name__}: {e}", file=sys.stderr)
            return False

    def send_with_image(msg: str, image_path: str | None = None) -> bool:
        """飞书图文推送：有可用图片时发富文本（文字+压缩小图），否则退回纯文本。"""
        if not _ready_or_log():
            return False
        safe_msg = friendly_patrol_alert(msg)
        try:
            if image_path:
                return bool(notifier.send_wechat_with_image(
                    title=title, content=safe_msg, image_path=image_path))
            return bool(notifier.send_wechat(title=title, content=safe_msg))
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 图文推送失败：{type(e).__name__}: {e}", file=sys.stderr)
            return False

    push.send_with_image = send_with_image  # type: ignore[attr-defined]
    return push


def make_sinks(*, screen: BoardScreen | None = None,
               voice: VoiceSink | None = None,
               push: bool = True) -> dict[str, Callable[[str], object]]:
    """返回 actions.run 需要的 sink 表（缺硬件时保留 console 语义）。"""
    scr = screen if screen is not None else BoardScreen()
    voc = voice if voice is not None else make_voice_sink()

    def screen_sink(msg: str) -> bool:
        safe_msg = friendly_patrol_alert(msg)
        print(f"<screen_alert> {safe_msg}")
        return scr.show(safe_msg)

    def voice_sink(msg: str) -> bool:
        safe_msg = friendly_spoken_text(msg)
        print(f"<voice_callout> {safe_msg}")
        if isinstance(voc, VoiceSink):
            # 巡检/告警永远使用沉稳男声（与当前 UI 页面无关）
            return bool(voc(safe_msg, mode="patrol"))
        return bool(voc(safe_msg))

    def manual_sink(msg: str) -> bool:
        safe_msg = friendly_patrol_alert(msg)
        print(f"<manual_confirm> {safe_msg}")
        return scr.show(f"请确认：{safe_msg}")

    def log_sink(msg: str) -> None:
        print(f"<log_only> {msg}")

    sinks: dict[str, Callable[[str], object]] = {
        "screen_alert": screen_sink,
        "voice_callout": voice_sink,
        "manual_confirm": manual_sink,
        "log_only": log_sink,
    }
    if push:
        sinks["push"] = make_push_sink()
    return sinks


def warm_wake_check() -> None:
    """占位：语音唤醒走 MiniCPM-o 全双工（预装 map_omni_cam2），本层不重复实现。"""
    return None



def pcm_is_speech_like(pcm: bytes, *, noise_floor: float = 60.0,
                       frame_ms: int = 20) -> tuple[bool, float, float, int]:
    """低成本能量/调制门控，供常驻监听在静音/稳态噪声时跳过 ASR。

    返回 (has_speech, peak_rms, median_rms, active_ms)。用 16bit 单声道
    16k PCM 的 20ms 帧 RMS 判断：优先用标准库 audioop 的 C 实现（板端 3.5s
    窗口约 1ms），缺少时回落纯 Python 抽样实现（约 0.13s）；而一次
    SenseVoice refer 约 1.2s。
    说话有能量起伏：要求「峰值相对中位数/噪声底明显抬起」且持续 >=100ms；
    恒定风扇/空调噪声、数字静音和短促咔哒声不会触发 ASR。
    """
    n_bytes = (len(pcm) // 2) * 2
    if n_bytes < 640:
        return False, 0.0, 0.0, 0
    try:
        floor0 = max(0.0, float(noise_floor))
    except (TypeError, ValueError):
        floor0 = 60.0
    frame_samples = max(80, int(16000 * max(10, int(frame_ms)) / 1000))
    levels: list[float] = []
    frame_bytes = frame_samples * 2
    if _audioop is not None:
        # 2026-12-24 板端热点：原逐采样 Python 循环在 3.5s 窗口上约 0.13s/
        # 1.75s 周期（≈7% CPU），且常驻监听每轮都跑。audioop.rms 是 C 实现，
        # 全窗口 175 帧约 1ms，门控阈值语义不变（帧 RMS）。
        try:
            rms = _audioop.rms
            for off in range(0, n_bytes - frame_bytes + 1, frame_bytes):
                levels.append(float(rms(pcm[off:off + frame_bytes], 2)))
        except Exception:  # pragma: no cover - 坏数据时回落纯 Python
            levels = []
    if not levels:
        samples = array.array("h")
        samples.frombytes(pcm[:n_bytes])
        if sys.byteorder != "little":
            samples.byteswap()
        stride = 4
        total = len(samples)
        for start in range(0, total - frame_samples + 1, frame_samples):
            end = start + frame_samples
            sq = 0.0
            cnt = 0
            for i in range(start, end, stride):
                v = samples[i]
                sq += float(v) * float(v)
                cnt += 1
            levels.append(math.sqrt(sq / cnt) if cnt else 0.0)
    if not levels:
        return False, 0.0, 0.0, 0
    peak = max(levels)
    ordered = sorted(levels)
    median = ordered[len(ordered) // 2]
    # 2026-12-24 真机采样：100ms/180 门仍让「I.」「The.」等单字噪声进入 ASR
    # （16 分钟 13 次误识别，SenseVoice 周期尖峰 15–20%）。提高持续时间到 180ms
    # 与对比度，同时保持正常说话音量可过（≈0.5s 连续能量抬起）。
    active_thr = max(200.0, floor0 * 1.8)
    active_frames = sum(1 for r in levels if r >= active_thr)
    active_ms = active_frames * frame_ms
    contrast_thr = max(240.0, floor0 * 2.4, median * 2.0)
    has_speech = bool(peak >= contrast_thr and active_ms >= 180.0)
    return has_speech, float(peak), float(median), int(active_ms)

# ---------------------------------------------------------------- 随口说（板载 ASR）
_WATCH_FAST_HINTS = (
    "小灵", "巡检", "烹饪", "模式", "今天吃什么", "下一步", "停止", "取消",
    "开始", "计时", "叫我", "好了", "完成", "继续", "暂停", "重来", "查",
    "多久", "怎么", "为什么", "能不能", "是不是", "什么",
)


def watch_backoff_step(step: float, text: str, streak: int = 0) -> float:
    """常驻监听下一轮间隔：可执行口令/唤醒词保持快节奏，闲聊/空识别退避。

    2026-12-24 实机：厨房旁边电视/闲聊连续被 SenseVoice 转写时，每 1.75s 一次
    ASR 让 App 常驻线程 + SenseVoice 服务合计约 28% CPU。非口令识别按长度退避，
    连续闲聊（streak）进一步加大间隔（上限 3.5s）；静音窗口或口令/唤醒词立即
    恢复快节奏，避免「小灵」「巡检模式」「烹饪模式」和烹饪问答变慢。
    """
    try:
        fast = max(0.05, float(step))
    except (TypeError, ValueError):
        fast = 1.75
    raw = str(text or "").strip()
    if raw and any(h in raw for h in _WATCH_FAST_HINTS):
        return fast
    if not raw:
        base = min(3.5, fast * 1.75)
    elif len(raw) >= 8:
        base = min(3.5, fast * 1.75)
    else:
        base = min(2.8, fast * 1.35)
    if streak > 0:
        base *= 1.0 + min(0.45, float(streak) * 0.15)
    return max(fast, min(3.5, base))


def _pcm16_rms(data: bytes) -> float:
    """16bit little-endian PCM 的 RMS（优先 audioop C 实现，缺省回退抽样）。"""
    n = len(data) - (len(data) % 2)
    if n < 2:
        return 0.0
    data = data[:n]
    if _audioop is not None:
        try:
            return float(_audioop.rms(data, 2))
        except Exception:  # pragma: no cover - 坏数据回退
            pass
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return 0.0
    step = 1 if len(samples) <= 2048 else max(1, len(samples) // 1024)
    picked = samples[::step]
    return math.sqrt(sum(float(v) * float(v) for v in picked) / len(picked))


class BoardVoiceInput:
    """松果CAM 板载「随口说」+ v2a 模式切换监听：SenseVoice 本地识别（不上云）。

    真机实测约束（2026-12-21，MaixCAM2）：
    - 模型 `/root/models/sensevoice-maixcam2/model.mud`（预装），stream=False
      首次加载约 12s；同步 `Sensevoice.start()` 必须在**主线程**调用（后台线程会抛
      `ValueError: signal only works in main thread of the main interpreter`），
      因此板端启动改走 `warmup_async()`：后台线程 POST 独立 sensevoice.service
      `/start_model` 并等 `/status`，不阻塞 UI/触摸/语音模式；
    - 加载前把 `npu/ai_isp` 置 0，并且**保持 0**（直到 close() 才恢复）：ASR 持有时
      把 ai_isp 改回 1 会让相机 `engine init failed`；保持 0 时相机可正常打开，
      但 RealtimeCamera 必须先用 320×240 小口开一次，再开 640×480（见 preopen）；
    - 相机线程持续 read() 与录音、`asr.refer()` 互不打架（已真机并发验证）；
    - 录音 16k 单声道 → `asr.refer(audio_data=pcm)` 约 1.2s 出文本；失败如实抛错。
    """

    def __init__(self, model_path: str = "/root/models/sensevoice-maixcam2/model.mud",
                 seconds: float = 4.0, *, preload: bool = True):
        self.model_path = str(model_path)
        self.seconds = max(1.0, float(seconds))
        self._asr = None
        self._error = ""
        self._loading = False
        self._ready = False
        self._warming = False
        self._warm_thread: threading.Thread | None = None
        self._warm_stop = threading.Event()
        self._warm_started_at = 0.0
        self._warm_ready_ms: int | None = None
        self._lock = threading.Lock()
        self._mic_lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._ai_isp_prev: str | None = None
        self._ai_isp_changed = False
        self._watch_thread: threading.Thread | None = None
        self._watch_rec_thread: threading.Thread | None = None
        self._watch_stop = threading.Event()
        self._watch_pause = threading.Event()
        self._watch_error = ""
        self._watch_ring = bytearray()
        self._ring_lock = threading.Lock()
        self._watch_window_bytes = 112000   # 3.5s @16k/16bit 单声道
        # 常驻监听 VAD：自适应稳态噪声底 + 调制对比门控（跳过静音/噪声 ASR）
        self._watch_noise_floor = 60.0
        self._watch_skipped = 0
        self._watch_heard = 0
        # SenseVoice 官方服务（/root/models/sensevoice-maixcam2/server.py）带
        # 心跳保活：30s 没收到 /heartbeat 就卸载模型，之后所有 /asr 返回 500
        # （2026-12-23 18:25 实机事故：服务卸载模型后板端语音全部无反应）。
        # 这里由客户端主动补心跳 + 掉线自动 POST /start_model 重载，不依赖
        # maix.sensevoice 内部心跳时序，也不在后台线程调用 asr.start()。
        self._asr_url = os.environ.get(
            "KITCHEN_SENSEVOICE_URL", "http://127.0.0.1:12347").rstrip("/")
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        self._reload_lock = threading.Lock()
        self._last_reload_attempt = 0.0
        self._reload_count = 0
        self._pcm_endpoint: bool | None = None
        if preload:
            self.warmup_sync()

    @property
    def ready(self) -> bool:
        return self._ready or self._asr is not None

    @property
    def error(self) -> str:
        return self._error

    def _prepare_ai_isp_off(self) -> None:
        """加载 SenseVoice 前把 npu/ai_isp 置 0（与相机共存约束）。"""
        if self._ai_isp_changed:
            return
        try:
            from maix import app as maix_app  # type: ignore
            prev = None
            try:
                prev = maix_app.get_sys_config_kv("npu", "ai_isp")
            except Exception:  # noqa: BLE001
                prev = None
            if hasattr(maix_app, "set_sys_config_kv"):
                try:
                    maix_app.set_sys_config_kv("npu", "ai_isp", "0")
                    self._ai_isp_prev = prev
                    self._ai_isp_changed = True
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001 — 非板端/无 maix 时忽略
            pass

    def _restore_ai_isp(self) -> None:
        if not self._ai_isp_changed:
            return
        try:
            from maix import app as maix_app  # type: ignore
            maix_app.set_sys_config_kv(
                "npu", "ai_isp",
                str(self._ai_isp_prev if self._ai_isp_prev is not None else "1"))
        except Exception:  # noqa: BLE001
            pass
        self._ai_isp_changed = False

    def _mark_ready(self, started: float | None = None) -> None:
        self._ready = True
        self._error = ""
        if started:
            self._warm_ready_ms = int((time.time() - started) * 1000)
            print(f"[kitchen] SenseVoice 后台就绪（{self._warm_ready_ms / 1000:.1f}s）",
                  file=sys.stderr, flush=True)
        self._start_keepalive()

    def warmup_async(self) -> bool:
        """后台加载 SenseVoice（不阻塞 UI/触摸/语音模式）。

        板端服务进程 /start_model 自身约 12s 加载模型，这里只把它放到后台线程；
        主线程只负责把 npu/ai_isp 置 0 并入队，随后立即返回。语音模式（Omni）
        走 MiniCPM-o 音频通道，不依赖本地 ASR，可在加载期间直接使用。
        """
        if self.ready:
            return True
        with self._lock:
            if self._warm_thread is not None and self._warm_thread.is_alive():
                return True
            self._error = ""
            self._loading = True
            self._warming = True
            self._warm_stop.clear()
            self._warm_started_at = time.time()
            self._prepare_ai_isp_off()
            t = threading.Thread(target=self._warmup_worker, name="kitchen-asr-warm",
                                 daemon=True)
            self._warm_thread = t
        t.start()
        return True

    def _warmup_worker(self) -> None:
        started = self._warm_started_at or time.time()
        deadline = started + 35.0
        service_tried = False
        try:
            while time.time() < deadline and not self._warm_stop.is_set():
                st = self._sense_status()
                if st == "loaded":
                    self._mark_ready(started)
                    return
                if st == "unreachable":
                    if not service_tried:
                        service_tried = True
                        try:
                            subprocess.run(
                                ["systemctl", "start", "sensevoice.service"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=8, check=False)
                        except Exception:  # noqa: BLE001
                            pass
                    self._warm_stop.wait(0.25)
                    continue
                # not_loaded：POST /start_model 由独立服务进程加载（约 12s），
                # 本线程阻塞等待，不占 UI 主线程。
                if self._reload_model_http():
                    self._mark_ready(started)
                    return
                self._warm_stop.wait(0.35)
            if not self.ready and not self._warm_stop.is_set():
                self._error = self._error or "语音模型后台加载超时"
        finally:
            with self._lock:
                self._loading = False
                self._warming = False

    def _wait_ready(self, timeout: float = 25.0,
                    on_tick: Callable[[str], None] | None = None) -> bool:
        """等待后台预热完成（只在真正要录音/识别时阻塞，不在启动时阻塞 UI）。"""
        if self.ready:
            return True
        if not (self._warming or (self._warm_thread is not None
                                  and self._warm_thread.is_alive())):
            self.warmup_async()
        deadline = time.time() + max(0.1, float(timeout))
        last_tick = 0.0
        while time.time() < deadline:
            if self.ready:
                return True
            if (self._error and not self._loading and not self._warming):
                return False
            now = time.time()
            if on_tick and now - last_tick >= 0.8:
                last_tick = now
                on_tick("语音准备中…")
            time.sleep(0.08)
        return self.ready

    def warmup_sync(self) -> bool:
        """主线程同步加载模型（兼容旧入口/本地调试）；成功返回 True。"""
        with self._lock:
            if self.ready:
                return True
            if self._loading:
                return False
            self._loading = True
        try:
            self._load()
        finally:
            with self._lock:
                self._loading = False
        return self.ready

    def _load(self) -> None:
        maix_app = None
        prev = None
        changed = False
        self._error = ""
        try:
            from maix import app as maix_app  # type: ignore
            try:
                prev = maix_app.get_sys_config_kv("npu", "ai_isp")
            except Exception:  # noqa: BLE001
                prev = None
            if hasattr(maix_app, "set_sys_config_kv"):
                try:
                    maix_app.set_sys_config_kv("npu", "ai_isp", "0")
                    changed = True
                except Exception:  # noqa: BLE001
                    pass
            import importlib
            sv = importlib.import_module("maix.sensevoice")
            p = Path(self.model_path)
            if not p.exists():
                raise FileNotFoundError(f"缺语音模型：{p}")
            asr = sv.Sensevoice(str(p), stream=False)
            asr.start()
            deadline = time.time() + 35.0
            while time.time() < deadline and not asr.is_ready(block=False):
                time.sleep(0.2)
            if not asr.is_ready(block=False):
                try:
                    asr.stop()
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError("语音模型加载超时")
            self._asr = asr
            self._ready = True
            # 成功：保持 ai_isp=0 让相机能与 ASR 共存；close() 时恢复。
            self._ai_isp_prev = prev
            self._ai_isp_changed = changed
            self._start_keepalive()
        except Exception as e:  # noqa: BLE001 — 失败如实记下，listen 时上报
            self._error = f"{type(e).__name__}: {e}"
            if changed and maix_app is not None:
                try:
                    maix_app.set_sys_config_kv(
                        "npu", "ai_isp", str(prev if prev is not None else "1"))
                except Exception:  # noqa: BLE001
                    pass
            self._ai_isp_changed = False

    def _record(self, seconds: float, on_tick: Callable[[str], None] | None = None,
                abort_events: tuple[threading.Event, ...] = (),
                *, early_stop_silence: float = 0.0) -> bytes:
        """录一段 16k 单声道 PCM。

        ``early_stop_silence>0`` 时启用「说完即停」：检测到持续语音后，若尾部
        静音达到该秒数就提前结束（上限仍是 ``seconds``）。按钮语音不再傻等
        固定 4s，口令如「烹饪模式」约 1.5–2s 就能进入识别，响应快约 2s。
        """
        from maix import audio  # type: ignore
        rec = audio.Recorder(sample_rate=16000, channel=1, block=False)
        rec.volume(100)
        pcm = b""
        t0 = time.time()
        early = max(0.0, float(early_stop_silence or 0.0))
        speech_started = False
        speech_ms = 0.0
        speech_peak = 0.0
        silence_s = 0.0
        recorded_s = 0.0
        early_stopped = False
        stats = {"chunks": 0, "max_rms": 0.0, "speech_started": False,
                 "early_stopped": False}
        frame_bytes = 640  # 20ms @ 16k / 16bit / mono；按小帧判定，避免大 chunk 掩盖尾部静音
        while time.time() - t0 < seconds:
            if any(ev.is_set() for ev in abort_events):
                break
            chunk = rec.record(-1)
            if chunk:
                pcm += chunk
                recorded_s += len(chunk) / 32000.0
                stats["chunks"] += 1
                if early > 0 and len(chunk) >= 64:
                    usable = len(chunk) - (len(chunk) % 2)
                    for off in range(0, usable, frame_bytes):
                        sub = chunk[off:min(off + frame_bytes, usable)]
                        if len(sub) < 64:
                            continue
                        rms = _pcm16_rms(sub)
                        stats["max_rms"] = max(stats["max_rms"], rms)
                        dur = len(sub) / 32000.0
                        if not speech_started:
                            if rms >= 180.0:
                                speech_ms += dur * 1000.0
                                speech_peak = max(speech_peak, rms)
                                if speech_ms >= 80.0:
                                    speech_started = True
                            else:
                                speech_ms = max(0.0, speech_ms - dur * 1000.0)
                        else:
                            speech_peak = max(speech_peak, rms)
                            silence_thr = max(80.0, min(220.0, speech_peak * 0.22))
                            if rms >= silence_thr:
                                silence_s = 0.0
                            else:
                                silence_s += dur
                                if silence_s >= early and recorded_s >= 0.8:
                                    early_stopped = True
                                    break
                if early_stopped:
                    break
            rem = max(0, int(seconds - (time.time() - t0) + 0.999))
            if on_tick:
                on_tick(f"正在听…（剩 {rem}s）")
            time.sleep(0.02)
        stats["speech_started"] = speech_started
        stats["early_stopped"] = early_stopped
        stats["recorded_s"] = round(recorded_s, 2)
        self._last_record_stats = stats
        return pcm

    # ------------------------------------------------------------ ASR 服务保活/自愈
    def _transcribe_pcm(self, pcm: bytes) -> str:
        """走 /asr_pcm 传原始 16k/16bit PCM，避开 maix.sensevoice 客户端把
        56k 采样转 float list 再 json.dumps 的 ~0.3–0.6s CPU（板端 2026-12-24
        实测 watch 线程 17% user CPU 的主要来源）。服务端旧版无此端点时由
        transcribe 捕获 404 并自动回退 asr.refer。"""
        req = urllib.request.Request(
            self._asr_url + "/asr_pcm", data=pcm, method="POST",
            headers={"Content-Type": "application/octet-stream"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw or "{}")
        text = data.get("text", "")
        if isinstance(text, list):
            text = text[0] if text else ""
        return str(text or "").strip()

    def _local_http(self, path: str, *, method: str = "GET",
                    body: bytes | None = None, timeout: float = 1.5) -> str:
        """访问本机 SenseVoice HTTP 服务（绕过代理；测试可 monkeypatch）。"""
        req = urllib.request.Request(
            self._asr_url + path, data=body, method=method,
            headers={"Content-Type": "application/json"} if body else {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def _sense_status(self) -> str:
        """返回 loaded / not_loaded / unreachable，不抛异常。"""
        try:
            raw = self._local_http("/status", timeout=1.0)
            data = json.loads(raw or "{}")
            return "loaded" if data.get("status") == "loaded" else "not_loaded"
        except Exception:  # noqa: BLE001 — 状态探测失败不打断识别
            return "unreachable"

    def _reload_model_http(self) -> bool:
        """服务端模型被心跳看门狗卸载后，直接 POST /start_model 重新加载。"""
        with self._reload_lock:
            if self._sense_status() == "loaded":
                return True
            now = time.time()
            if now - self._last_reload_attempt < 3.0:
                return False
            self._last_reload_attempt = now
            try:
                body = json.dumps({
                    "model_path": self.model_path,
                    "language": "auto",
                    "stream": False,
                }).encode("utf-8")
                self._local_http("/start_model", method="POST", body=body,
                                 timeout=30.0)
            except Exception as e:  # noqa: BLE001
                self._error = f"SenseVoice 重载失败：{type(e).__name__}: {e}"
                return False
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if self._sense_status() == "loaded":
                    self._reload_count += 1
                    self._error = ""
                    print("[kitchen] SenseVoice 模型已自动重载", file=sys.stderr,
                          flush=True)
                    return True
                time.sleep(0.2)
            self._error = "SenseVoice 重载超时"
            return False

    def _keepalive_once(self, *, check_status: bool = False) -> None:
        """补一次心跳；按需检查模型状态并在被卸载时重载。"""
        try:
            self._local_http("/heartbeat", timeout=1.0)
        except Exception:  # noqa: BLE001 — 服务暂时不可达时继续下轮
            pass
        if check_status and self._sense_status() == "not_loaded":
            self._reload_model_http()

    def _keepalive_loop(self) -> None:
        """每 5s 心跳、每 15s 核对 /status；服务端 30s 超时仍留足余量。

        旧实现 2s 心跳 + 6s /status：在弱 CPU 板上每轮 urllib 连接/线程唤醒
        都是可见开销（采样 ~1.6% CPU），且和服务端 30s 卸载阈值相比过于频繁。
        """
        n = 0
        while not self._keepalive_stop.is_set():
            self._keepalive_once(check_status=(n % 3 == 0))
            n += 1
            self._keepalive_stop.wait(5.0)

    def _start_keepalive(self) -> None:
        if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
            return
        self._keepalive_stop.clear()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name="kitchen-asr-keepalive", daemon=True)
        self._keepalive_thread.start()

    def transcribe(self, pcm: bytes) -> str:
        if len(pcm) < 3200:
            return ""
        with self._infer_lock:
            if not self.ready:
                raise RuntimeError(f"语音识别不可用：{self._error or '未加载'}")
            # 不再每次 ASR 前都 GET /status：/asr_pcm 在模型未加载时会回 503，
            # 优先走 /asr_pcm（避开 maix 客户端 float list 转换的 CPU 开销）；
            # 旧服务端无此端点时再回退 maix.sensevoice 客户端。
            if self._pcm_endpoint is not False:
                try:
                    out = self._transcribe_pcm(pcm)
                    self._pcm_endpoint = True
                    self._ready = True
                    return out
                except Exception as e:  # noqa: BLE001
                    if getattr(e, "code", None) in (404, 405):
                        # 旧版服务端：永久回退 maix.sensevoice 客户端
                        self._pcm_endpoint = False
                    else:
                        # 服务端 5xx/超时：落回旧 refer 路径或 HTTP 重载重试。
                        self._error = f"{type(e).__name__}: {e}"
            if self._asr is None:
                # 纯 HTTP 模式（后台预热不创建 maix.sensevoice 客户端）：
                # 模型被心跳卸载/短暂不可用时同步重载一次再试。
                if self._pcm_endpoint is False:
                    raise RuntimeError("语音识别不可用：当前 SenseVoice 服务不支持 /asr_pcm")
                if self._sense_status() == "not_loaded" and self._reload_model_http():
                    try:
                        out = self._transcribe_pcm(pcm)
                        self._pcm_endpoint = True
                        self._error = ""
                        return out
                    except Exception as e:  # noqa: BLE001
                        self._error = f"{type(e).__name__}: {e}"
                if self._error:
                    raise RuntimeError(f"语音识别失败：{self._error}")
                return ""
            try:
                out = str(self._asr.refer(audio_data=pcm) or "").strip()
            except Exception as e:  # noqa: BLE001 — 尝试重载后重试一次
                self._error = f"{type(e).__name__}: {e}"
                if not self._reload_model_http():
                    raise
                out = str(self._asr.refer(audio_data=pcm) or "").strip()
            if not out and self._sense_status() == "not_loaded":
                # maix 客户端在服务端 500 时可能静默返回空串（2026-12-23 事故）；
                # 只有 /status 确认确实未加载才重载重试，避免把静音误当掉线。
                if self._reload_model_http():
                    out = str(self._asr.refer(audio_data=pcm) or "").strip()
            return out

    def listen(self, on_tick: Callable[[str], None] | None = None) -> str:
        """按钮触发的「随口说 / 语音」：录一句并返回文本（与常驻监听互斥）。"""
        if not self.ready:
            if on_tick:
                on_tick("语音准备中…")
            if not self._wait_ready(timeout=25.0, on_tick=on_tick):
                raise RuntimeError(f"语音识别不可用：{self._error or '加载失败'}")
        self._watch_pause.set()
        try:
            # 等常驻监听让出麦克风（它会在 20ms 内看到 pause 并退出当前窗口）
            with self._mic_lock:
                with self._ring_lock:
                    self._watch_ring.clear()
                t_rec = time.time()
                pcm = self._record(self.seconds, on_tick=on_tick,
                                   early_stop_silence=0.55)
                rec_s = time.time() - t_rec
                st = getattr(self, "_last_record_stats", {})
                print(f"[kitchen] 按钮录音 {rec_s:.2f}s"
                      f"（上限 {self.seconds:.1f}s · rms峰值={st.get('max_rms', 0):.0f}"
                      f" · 说完即停={'生效' if st.get('early_stopped') else '未触发'}"
                      f" · chunks={st.get('chunks', 0)}）", flush=True)
        finally:
            self._watch_pause.clear()
        return self.transcribe(pcm)

    # ------------------------------------------------------------ v2a 常驻模式监听
    def watch_active(self) -> bool:
        return bool(self._watch_thread and self._watch_thread.is_alive())

    def start_watch(self, on_text: Callable[[str], None], *,
                    seconds: float = 3.5) -> bool:
        """启动常驻模式口令监听（ASR 后台预热中也可先启动，就绪后自动识别）。

        双线程避免死区：录音线程持续写环形缓冲（不因 ASR 推理停录），识别线程
        每 ~seconds/2 秒取最近一段 ~seconds 窗口做重叠识别（一句话不会被窗口
        边界切断，也不会掉进「识别那 1.2s」之后的空窗）。非空文本交 `on_text`
        （线程回调，只做入队列，不要直接改 UI）。与相机实时预览并存。
        """
        if not self.ready and not (self._warming or self._loading
                                   or (self._warm_thread is not None
                                       and self._warm_thread.is_alive())):
            # 后台预热尚未启动（例如启动顺序变化/测试）：补一次异步预热；
            # 监听线程先起，等模型就绪后自动开始识别。
            self.warmup_async()
        if self._watch_thread is not None and self._watch_thread.is_alive():
            return True
        self._watch_stop.clear()
        sec = max(2.0, float(seconds))
        self._watch_window_bytes = int(sec * 32000)
        step = max(1.0, sec / 2.0)
        self._watch_rec_thread = threading.Thread(
            target=self._watch_record_loop, name="kitchen-voice-rec", daemon=True)
        self._watch_thread = threading.Thread(
            target=self._watch_loop, args=(on_text, step),
            name="kitchen-voice-watch", daemon=True)
        self._watch_rec_thread.start()
        self._watch_thread.start()
        return True

    def _watch_record_loop(self) -> None:
        """连续录音线程：只负责录音写环，不调用 ASR（避免推理期丢音）。"""
        while not self._watch_stop.is_set():
            if self._watch_pause.is_set():
                with self._ring_lock:
                    self._watch_ring.clear()
                time.sleep(0.03)
                continue
            try:
                from maix import audio  # type: ignore
                with self._mic_lock:
                    if self._watch_stop.is_set() or self._watch_pause.is_set():
                        continue
                    rec = None
                    try:
                        rec = audio.Recorder(sample_rate=16000, channel=1, block=False)
                        rec.volume(100)
                        while (not self._watch_stop.is_set()
                               and not self._watch_pause.is_set()):
                            chunk = rec.record(-1)
                            if chunk:
                                with self._ring_lock:
                                    self._watch_ring.extend(chunk)
                                    limit = self._watch_window_bytes * 3
                                    if len(self._watch_ring) > limit:
                                        # 只保留最近一个窗口：旧实现每 20ms 从
                                        # bytearray 头部删一个 chunk，336KB 内存
                                        # 反复搬移；降到约 3.5s 一次大搬移。
                                        del self._watch_ring[:len(self._watch_ring)
                                                             - self._watch_window_bytes]
                            time.sleep(0.02)
                    finally:
                        # 必须显式释放：局部变量 rec 仍存活时下一次 audio.Recorder()
                        # 会报 Busy: ai has been initialized（TTS 暂停后恢复即卡死）
                        rec = None
            except Exception as e:  # noqa: BLE001 — 单轮失败继续录
                msg = f"{type(e).__name__}: {e}"
                if msg != getattr(self, "_last_rec_err", ""):
                    self._last_rec_err = msg
                    print(f"[kitchen] 常驻录音失败：{msg}", file=sys.stderr, flush=True)
                self._watch_error = msg
                time.sleep(0.5)

    def _watch_speech_gate(self, pcm: bytes) -> bool:
        """常驻监听门控：静音/稳态噪声直接跳过 ASR，并缓慢学习环境噪声底。"""
        has_speech, _peak, median, _active_ms = pcm_is_speech_like(
            pcm, noise_floor=self._watch_noise_floor)
        if has_speech:
            self._watch_heard += 1
            return True
        self._watch_skipped += 1
        # 只在非语音窗口更新噪声底，避免把用户说话带高阈值。
        target = max(15.0, min(2000.0, float(median)))
        self._watch_noise_floor = max(
            15.0, min(2000.0, self._watch_noise_floor * 0.85 + target * 0.15))
        return False

    def _watch_loop(self, on_text: Callable[[str], None], step: float) -> None:
        """重叠窗口识别线程：动态间隔取最后 window 做本地 ASR。

        连续长句/空识别后退避，静音窗口恢复 `step`；重叠窗口仍保证短口令
        不会落在两轮之间被切掉。
        """
        last_text = ""
        last_ts = 0.0
        fast_step = max(0.05, float(step))
        cur_step = fast_step
        ambient_streak = 0
        while not self._watch_stop.is_set():
            if self._watch_pause.is_set():
                time.sleep(0.05)
                continue
            if not self.ready:
                # 后台预热中：先不跑 ASR，就绪后自动接上；失败则慢速等待，
                # 不刷错误日志（手动「语音」会跑 _wait_ready 并给出错误提示）。
                if self._warming or self._loading:
                    time.sleep(0.05)
                    continue
                if self._error:
                    time.sleep(0.2)
                    continue
            with self._ring_lock:
                if len(self._watch_ring) < self._watch_window_bytes:
                    pcm = b""
                else:
                    pcm = bytes(self._watch_ring[-self._watch_window_bytes:])
            if not pcm:
                time.sleep(0.05)
                continue
            t0 = time.time()
            # 静音/环境噪声不跑 ASR（否则 SenseVoice 每 1.75s 空转，且吐出
            # 「I.」「我.」等幻觉把内存和日志拖大）；有语音能量才识别。
            if not self._watch_speech_gate(pcm):
                cur_step = fast_step
                ambient_streak = 0
                wait = max(0.05, fast_step - (time.time() - t0))
                time.sleep(wait)
                continue
            try:
                txt = self.transcribe(pcm)
            except Exception as e:  # noqa: BLE001 — 单轮失败继续听
                msg = f"{type(e).__name__}: {e}"
                if msg != getattr(self, "_last_asr_err", ""):
                    self._last_asr_err = msg
                    print(f"[kitchen] 常驻识别失败：{msg}", file=sys.stderr, flush=True)
                self._watch_error = msg
                time.sleep(0.5)
                continue
            if txt and not self._watch_pause.is_set() and not self._watch_stop.is_set():
                now = time.time()
                # 重叠窗口会重复同一句：同文本短时间去重；用户重复同一口令也不影响
                # （页面已经切过去，重复同目标本就不需要再动作）。
                if not (txt == last_text and now - last_ts < max(2.5, fast_step * 1.4)):
                    last_text, last_ts = txt, now
                    try:
                        on_text(txt)
                    except Exception as e:  # noqa: BLE001 — 回调异常不能杀监听
                        print(f"[kitchen] 语音回调失败：{type(e).__name__}: {e}",
                              file=sys.stderr)
            cur_step = watch_backoff_step(
                fast_step, txt if isinstance(txt, str) else "", ambient_streak)
            if cur_step > fast_step + 0.01:
                ambient_streak = min(8, ambient_streak + 1)
            else:
                ambient_streak = 0
            wait = max(0.05, cur_step - (time.time() - t0))
            time.sleep(wait)

    def pause_watch(self, wait: bool = True, timeout: float = 0.75) -> None:
        """暂停常驻监听（播报 TTS 时用，避免麦克风听到自己的声音形成回环）。

        设 pause 后等到常驻录音线程真正释放 Recorder/麦克风锁再返回，避免
        TTS 命中缓存时立刻 aplay 与录音抢音频子系统（实测会 `Device or resource busy`）。
        """
        self._watch_pause.set()
        with self._ring_lock:
            self._watch_ring.clear()
        if wait:
            try:
                got = self._mic_lock.acquire(timeout=max(0.0, float(timeout)))
            except Exception:  # noqa: BLE001 — 锁异常不阻断暂停
                got = False
            if got:
                self._mic_lock.release()

    def resume_watch(self) -> None:
        """恢复常驻监听（调用方已等完播报尾音，空环重新开始采集）。"""
        with self._ring_lock:
            self._watch_ring.clear()
        self._watch_pause.clear()

    def stop_watch(self, timeout: float = 1.5) -> None:
        self._watch_stop.set()
        self._watch_pause.clear()
        for t in (self._watch_thread, self._watch_rec_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout)
        self._watch_thread = None
        self._watch_rec_thread = None

    def close(self, *, stop_service: bool = True) -> None:
        """停止监听并释放 ASR；恢复进入前的 ai_isp 配置。

        ``stop_service=False`` 时只卸载模型（/stop_model）保留 sensevoice.service
        进程，下一次 App 启动可省去 systemctl 冷启动并直接后台加载模型。
        """
        self.stop_watch(timeout=4.0)
        self._warm_stop.set()
        self._keepalive_stop.set()
        t = self._keepalive_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._keepalive_thread = None
        asr, self._asr = self._asr, None
        self._ready = False
        if asr is not None:
            if stop_service:
                try:
                    asr.stop()
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    self._local_http("/stop_model", method="POST", timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
        elif self._warm_thread is not None or self._warm_ready_ms is not None:
            try:
                self._local_http("/stop_model", method="POST", timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
            if stop_service:
                try:
                    subprocess.run(["systemctl", "stop", "sensevoice.service"],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL,
                                   timeout=8, check=False)
                except Exception:  # noqa: BLE001
                    pass
        self._restore_ai_isp()

class LiveFrameGrabber:
    """后台实时抓帧器：抓帧/预热在独立线程，主 UI 触摸循环不被 1.8s 预热卡住。

    只在 should_run() 为真时抓（如烹饪页）；抓到的帧经 latest() 非阻塞取用。
    与巡检共享相机时由调用方加同一把锁（board_run 的 cam_lock）串行化。
    """

    def __init__(self, capture_fn: Callable[[], str], *, interval: float = 2.5,
                 should_run: Callable[[], bool] | None = None):
        self.capture_fn = capture_fn
        self.interval = max(0.2, float(interval))
        self.should_run = should_run or (lambda: True)
        self._latest: str | None = None
        self._ts = 0.0
        self._error = ""
        self._lock = threading.Lock()
        self._stop = False
        self._thread = threading.Thread(target=self._loop, name="kitchen-live-frame",
                                        daemon=True)

    def start(self) -> "LiveFrameGrabber":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop = True

    def _loop(self) -> None:
        while not self._stop:
            try:
                active = bool(self.should_run())
            except Exception:  # noqa: BLE001
                active = False
            if not active:
                time.sleep(0.2)
                continue
            try:
                path = self.capture_fn()
                with self._lock:
                    self._latest = str(path) if path else None
                    self._ts = time.time()
                    self._error = ""
            except Exception as e:  # noqa: BLE001 — 保留上一帧，记错误给上层
                with self._lock:
                    self._error = f"{type(e).__name__}"
            # 分段 sleep，便于 stop 快速退出且保持间隔
            slept = 0.0
            while slept < self.interval and not self._stop:
                time.sleep(0.1)
                slept += 0.1

    def set_power_eco(self, enabled: bool) -> None:
        """闲时省电开关（主线程调用，只改标志；线程下一轮生效）。

        True：预览发布间隔拉到 eco_interval（默认 3s）、读帧 sleep 加大；
        False（唤醒）：立刻允许发布下一帧并唤醒等待中的相机线程，缩短恢复延迟。
        """
        enabled = bool(enabled)
        with self._lock:
            if self._eco == enabled:
                return
            self._eco = enabled
            if not enabled:
                self._next_save = min(self._next_save, time.time())
            self._wake_ev.set()

    def power_state(self) -> dict:
        with self._lock:
            return {"eco": bool(self._eco),
                    "interval": self.eco_interval if self._eco else self.save_interval,
                    "seq": self._seq}

    def latest(self) -> str | None:
        with self._lock:
            return self._latest

    def status(self) -> dict:
        with self._lock:
            return {"latest": self._latest, "ts": self._ts, "error": self._error}


class RealtimeCamera:
    """常驻单相机实时取帧器（真·实时预览 + 巡检快照共用）。

    官方 local_vlm / yolo demo 的做法：启动时只开一次 camera.Camera，
    常驻循环 cam.read()，UI 直接展示最新帧。不要每帧重开相机——MaixCAM2
    重开一次要预热约 2s，且并发开相机会触发 AX_POOL / engine init failed。

    - 后台线程持续 read()；每 save_interval 秒把最新帧原子写盘（a/b 两槽轮换，
      路径变化避免 image.load 缓存旧图）；
    - 启动后连续读帧 warmup_sec 秒（跳过刚开相机过曝的前几帧），再发布；
      2026-12-21 松果CAM 实测：open≈0.26s，连续读帧 0.1~0.2s 后过曝结束
      （首帧 JPEG 5.7KB → 第 3~4 帧 19~26KB），默认 0.5s 足够，不再空等 1.8s；
    - capture(out_path) 把当前内存帧写到巡检/识别用的证据路径，不二次开相机；
    - pause()/resume() 供语音模型加载前让出 AX 资源（模型加载完自动恢复）。
    """

    def __init__(self, width: int = 640, height: int = 480,
                 jpeg_quality: int = 80, *, warmup_sec: float = 0.5,
                 save_interval: float = 0.5, frame_sleep: float = 0.25,
                 capture_timeout: float = 8.0, out_dir: str | Path | None = None,
                 should_run: Callable[[], bool] | None = None, preopen: bool = False,
                 warm_small_first: bool = False, eco_interval: float = 3.0,
                 eco_frame_sleep: float = 2.0, fps: int = 5, _maix=None):
        self.preopen = bool(preopen)
        self.warm_small_first = bool(warm_small_first)
        self.width = int(width)
        self.height = int(height)
        self.jpeg_quality = int(jpeg_quality)
        # 相机传感器帧率：旧实现没传 fps，OS04D10 默认 30fps 持续触发 ISP，
        # 即使 Python 侧 sleep 0.25s 读一帧，ISP_RUN_0 仍长期 26% CPU
        # （2026-12-24 采样）。显式申请低 fps，让 sensor/ISP 在源头降频；
        # 驱动不接受时 _open_cam 自动回退旧 3 参构造，不改变功能语义。
        try:
            env_fps = int(os.environ.get("KITCHEN_CAMERA_FPS", "") or 0)
        except ValueError:
            env_fps = 0
        self.fps = max(1, int(env_fps or fps))
        self.warmup_sec = max(0.0, float(warmup_sec))
        self.save_interval = max(0.02, float(save_interval))
        # 读帧节流：640×480 RGB888 每读一帧都要走 ISP 拷贝/格式化，旧默认
        # 0.12s 约 4–8fps 空转（板端 ISP_RUN_0 长期 25% CPU）；0.25s 读帧
        # 约 3fps，仍覆盖 0.5s 预览/巡检快照，同时降低 ISP/内存带宽。
        self.frame_sleep = max(0.0, float(frame_sleep))
        # 闲时省电：预览发布降到 ~0.33fps、读帧约 0.5fps；巡检与轻量环境采样
        # 仍复用最新帧做安全判定/画面变化唤醒（唤醒时 set_power_eco(False) 立即
        # 打断等待并恢复 0.5s 预览，不牺牲交互响应）。
        self.eco_interval = max(self.save_interval, float(eco_interval))
        self.eco_frame_sleep = max(float(frame_sleep), float(eco_frame_sleep))
        self._eco = False
        self.capture_timeout = max(0.1, float(capture_timeout))
        self.should_run = should_run or (lambda: True)
        self._maix = _maix
        self._out_dir = (Path(out_dir) if out_dir else
                         Path(tempfile.gettempdir()) / "kitchen_board_frames")
        self._out_dir.mkdir(parents=True, exist_ok=True)
        self._latest: str | None = None
        self._jpeg: bytes | None = None
        self._ts = 0.0
        self._error = ""
        self._seq = 0
        self._cam = None
        self._opened_at = 0.0
        self._next_save = 0.0
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._stop_ev = threading.Event()
        self._pause_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._idle_ev = threading.Event()
        self._idle_ev.set()
        self._thread: threading.Thread | None = None

    def _modules(self):
        if self._maix is not None:
            return self._maix
        from maix import camera, image  # 延迟导入：dev 宿主无 maix 包
        return camera, image

    def _want(self) -> bool:
        try:
            return bool(self.should_run())
        except Exception:  # noqa: BLE001
            return False

    def start(self) -> "RealtimeCamera":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_ev.clear()
        if self.preopen and not self._pause_ev.is_set() and self._want():
            # 与常驻 ASR 共存时相机必须在主线程初始化：先 320×240 开一次小口
            # （释放/配置 AX_POOL），再开目标分辨率；后台线程里首次开相机会
            # engine init failed 甚至进程退出（2026-12-21 真机实测）。
            try:
                if self.warm_small_first:
                    self._warm_small_camera()
                self._cam = self._open_cam()
                self._cam.read(True)
                self._opened_at = time.time()
                self._next_save = self._opened_at + self.warmup_sec
                self._error = ""
            except Exception as e:  # noqa: BLE001
                self._error = f"{type(e).__name__}: {e}"
                self._close_cam()
        self._thread = threading.Thread(target=self._loop, name="kitchen-realtime-cam",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_ev.set()
        self._wake_ev.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout)
        self._close_cam()
        self._idle_ev.set()

    def pause(self, timeout: float = 3.0) -> None:
        """暂停实时预览并等待相机真正 close（供语音模型加载/其它独占方使用）。"""
        self._pause_ev.set()
        self._wake_ev.set()
        self._idle_ev.wait(max(0.0, timeout))

    def resume(self) -> None:
        self._pause_ev.clear()
        if self.preopen and self._cam is None and not self._stop_ev.is_set():
            # 主线程恢复（保持与 start 相同的线程约束）
            try:
                if self.warm_small_first:
                    self._warm_small_camera()
                self._cam = self._open_cam()
                self._cam.read(True)
                self._opened_at = time.time()
                self._next_save = self._opened_at + self.warmup_sec
                self._error = ""
            except Exception as e:  # noqa: BLE001
                self._error = f"{type(e).__name__}: {e}"
                self._close_cam()

    def _open_cam(self, width: int | None = None, height: int | None = None):
        camera, image = self._modules()
        w = int(width or self.width)
        h = int(height or self.height)
        try:
            return camera.Camera(w, h, image.Format.FMT_RGB888, fps=int(self.fps))
        except TypeError:
            # 老固件/测试 fake 的函数签名只接受 (w, h, format)
            return camera.Camera(w, h, image.Format.FMT_RGB888)
        except Exception as e:  # noqa: BLE001 — 驱动不支持低 fps 时退回默认帧率
            try:
                return camera.Camera(w, h, image.Format.FMT_RGB888)
            except Exception:  # noqa: BLE001
                raise e

    def _warm_small_camera(self) -> None:
        """ASR 常驻时先开一次 320×240 小口并关闭，之后 640×480 才能正常 VI init。"""
        w = min(self.width, 320)
        h = min(self.height, 240)
        cam = self._open_cam(w, h)
        try:
            cam.read(True)
        finally:
            try:
                cam.close()
            except Exception:  # noqa: BLE001
                pass

    def _close_cam(self) -> None:
        cam, self._cam = self._cam, None
        if cam is not None:
            try:
                cam.close()
            except Exception:  # noqa: BLE001
                pass

    def _publish(self, data: bytes) -> None:
        with self._lock:
            self._seq += 1
            seq = self._seq
        name = "live_a.jpg" if seq % 2 else "live_b.jpg"
        path = self._out_dir / name
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        with self._cv:
            self._latest = str(path)
            self._jpeg = bytes(data)
            self._ts = time.time()
            self._error = ""
            self._cv.notify_all()

    def _loop(self) -> None:
        try:
            while not self._stop_ev.is_set():
                if self._pause_ev.is_set() or not self._want():
                    self._close_cam()
                    self._idle_ev.set()
                    time.sleep(0.05)
                    continue
                self._idle_ev.clear()
                try:
                    if self._cam is None:
                        if self.preopen:
                            # 预开失败/关闭后不在后台线程重开（会和 ASR 打架）
                            time.sleep(0.2)
                            continue
                        self._cam = self._open_cam()
                        self._opened_at = time.time()
                        self._next_save = self._opened_at + self.warmup_sec
                    eco = self._eco
                    img = self._cam.read(True)
                    now = time.time()
                    if now >= self._next_save:
                        jpg = img.to_jpeg(self.jpeg_quality)
                        data = bytes(jpg.to_bytes()) if hasattr(jpg, "to_bytes") else bytes(jpg)
                        if data:
                            self._publish(data)
                        interval = self.eco_interval if eco else self.save_interval
                        self._next_save = now + interval
                    frame_sleep = self.eco_frame_sleep if eco else self.frame_sleep
                    if frame_sleep > 0:
                        # 用可唤醒等待替代 time.sleep：eco→active 时事件立即
                        # 打断长睡眠，避免唤醒后预览恢复多等 0.8s；超时自然轮询。
                        self._wake_ev.wait(frame_sleep)
                        self._wake_ev.clear()
                except Exception as e:  # noqa: BLE001 — 记错并重试，保留上一帧
                    with self._lock:
                        self._error = f"{type(e).__name__}: {e}"
                    self._close_cam()
                    time.sleep(0.5)
                finally:
                    if self._pause_ev.is_set() or not self._want():
                        self._close_cam()
                        self._idle_ev.set()
        finally:
            self._close_cam()
            self._idle_ev.set()

    def set_power_eco(self, enabled: bool) -> None:
        """闲时省电开关（主线程调用，只改标志；线程下一轮生效）。

        True：预览发布间隔拉到 eco_interval（默认 3s）、读帧 sleep 加大；
        False（唤醒）：立刻允许发布下一帧并唤醒等待中的相机线程，缩短恢复延迟。
        """
        enabled = bool(enabled)
        with self._lock:
            if self._eco == enabled:
                return
            self._eco = enabled
            if not enabled:
                self._next_save = min(self._next_save, time.time())
            self._wake_ev.set()

    def power_state(self) -> dict:
        with self._lock:
            return {"eco": bool(self._eco),
                    "interval": self.eco_interval if self._eco else self.save_interval,
                    "seq": self._seq}

    def latest(self) -> str | None:
        with self._lock:
            return self._latest

    def latest_jpeg(self) -> bytes | None:
        """最新一帧 JPEG 字节（供实时对话复用常驻相机，不二次开相机）。"""
        with self._lock:
            return bytes(self._jpeg) if self._jpeg else None

    def _wait_frame(self, timeout: float | None = None) -> bytes | None:
        """等首帧（或已有帧直接返回），返回内存 JPEG；超时返回 None。"""
        with self._cv:
            if self._jpeg is None:
                self._cv.wait(self.capture_timeout if timeout is None else max(0.0, timeout))
            return self._jpeg

    def capture(self, out_path: str | Path) -> str:
        """巡检/识别用快照：复制当前实时帧，不再二次开相机。"""
        data = self._wait_frame()
        if not data:
            with self._lock:
                err = self._error
            raise RuntimeError(f"实时相机暂不可用（{err or '等待首帧超时'}）")
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)
        return str(p)

    def status(self) -> dict:
        with self._lock:
            return {"latest": self._latest, "ts": self._ts,
                    "error": self._error, "seq": self._seq, "eco": bool(self._eco)}
