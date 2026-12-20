#!/usr/bin/env python3
"""松果CAM 板端适配层（qa profile）：相机、屏幕、语音、推送。

实测口径（2026-12-20，M5stack 松果CAM / MaixCAM2，Ubuntu 22.04 aarch64）：
- 相机：maix.camera.Camera(640,480,FMT_RGB888)；**刚开相机前几帧严重过曝**
  （灰度均值 234，约 2s 后才回落到 130 左右）→ capture 先预热 warmup_frames 帧；
  JPEG 必须在 `close()` 之后才交给模型（AX_POOL 约束，见 env/qa.yaml）。
- 语音：MAP `/v1/audio/speech`（VoxCPM2）返回 SSE `speech.audio.delta`，
  base64 音频拼成 WAV；播放必须指定 ALSA 设备 `plughw:0,1`（`aplay` 默认设备
  在板上会报 audio open error）。
- 屏幕：maix.display.Display() + image.Image.draw_string，字体用板载
  SourceHanSansCN-Regular.otf（同官方 MiniCPM-V 应用）。
- 独占：全程写 `/maixapp/modelbest/run/busy`（进程号），退出仅删自己的。
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from . import settings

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
def _wrap_text(text: str, width: int) -> list[str]:
    """按显示宽度折行（CJK 字符按 1 计，简单贪心；不截断单词也行——中文场景）。"""
    width = max(4, int(width))
    lines: list[str] = []
    for raw in str(text or "").splitlines() or [""]:
        while len(raw) > width:
            lines.append(raw[:width])
            raw = raw[width:]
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
        try:
            self._init()
            _, image = self._modules()
            c = self._canvas
            c.draw_rect(0, 0, self._w, self._h, image.Color.from_rgb(13, 18, 29), thickness=-1)
            c.draw_string(16, 12, "KitchenAgent", image.Color.from_rgb(244, 249, 255),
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


def synthesize_speech(text: str, out_wav: str | Path, *, opener=None,
                      api_base: str | None = None, api_key: str | None = None,
                      model: str | None = None, timeout: float = 30) -> str:
    """MAP VoxCPM2 合成语音写入 out_wav；返回 WAV 路径。失败抛异常。"""
    base = (api_base or os.environ.get("MAP_API_BASE") or "").strip().rstrip("/")
    key = (api_key or settings.model_api_key() or "").strip()
    mdl = model or os.environ.get("VOXCPM_MODEL") or "VoxCPM2"
    if not base or not key or not str(text or "").strip():
        raise RuntimeError("TTS 配置不全（MAP_API_BASE / MAP_API_KEY / text）")
    req = urllib.request.Request(
        base + "/audio/speech",
        data=json.dumps({"model": mdl, "input": str(text),
                         "response_format": "wav"}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"},
    )
    op = opener or urllib.request.urlopen
    with op(req, timeout=timeout) as resp:
        raw = resp.read()
    wav = _parse_sse_audio(raw)
    if len(wav) < 44:
        raise RuntimeError("TTS 未返回有效音频")
    p = Path(out_wav)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(wav)
    return str(p)


def play_wav(path: str | Path, *, device: str | None = None,
             timeout: float = 30) -> bool:
    """用 aplay 播 WAV；显式指定 `plughw:0,1`（板载默认设备会 open error）。"""
    dev = device or os.environ.get("KITCHEN_AUDIO_DEV") or "plughw:0,1"
    try:
        proc = subprocess.run(["aplay", "-q", "-D", dev, str(path)],
                              timeout=timeout, capture_output=True)
        if proc.returncode != 0:
            print(f"[kitchen] aplay 失败 rc={proc.returncode}："
                  f"{proc.stderr.decode('utf-8', 'ignore')[:160]}", file=sys.stderr)
        return proc.returncode == 0
    except Exception as e:  # noqa: BLE001
        print(f"[kitchen] 播放失败：{type(e).__name__}: {e}", file=sys.stderr)
        return False


class VoiceSink:
    """voice_callout sink：VoxCPM2 合成 → aplay 播放；失败返回 False（动作不记已执行）。"""

    def __init__(self, *, synth=synthesize_speech, player=play_wav,
                 tmp_dir: str | None = None):
        self._synth = synth
        self._player = player
        self._tmp_dir = tmp_dir
        self._seq = 0

    def __call__(self, msg: str) -> bool:
        self._seq += 1
        d = Path(self._tmp_dir) if self._tmp_dir else Path(tempfile.gettempdir())
        out = d / f"kitchen_tts_{os.getpid()}_{self._seq}.wav"
        try:
            wav = self._synth(msg, out)
        except Exception as e:  # noqa: BLE001 — 语音失败不能中断处置链
            print(f"[kitchen] TTS 失败：{type(e).__name__}: {e}", file=sys.stderr)
            return False
        try:
            return bool(self._player(wav))
        finally:
            try:
                Path(wav).unlink()
            except OSError:
                pass


# ---------------------------------------------------------------- 推送 / sinks
def make_push_sink():
    """Server酱推送 sink；未配 WX_SENDKEY 返回 False（不伪装成已执行）。"""
    from . import notifier

    def push(msg: str) -> bool:
        if not os.environ.get("WX_SENDKEY", "").strip():
            print("[kitchen] 推送未配置（WX_SENDKEY 缺失），跳过", file=sys.stderr)
            return False
        try:
            return bool(notifier.send_wechat(msg))
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 推送失败：{type(e).__name__}: {e}", file=sys.stderr)
            return False

    return push


def make_sinks(*, screen: BoardScreen | None = None,
               voice: VoiceSink | None = None,
               push: bool = True) -> dict[str, Callable[[str], object]]:
    """返回 actions.run 需要的 sink 表（缺硬件时保留 console 语义）。"""
    scr = screen if screen is not None else BoardScreen()
    voc = voice if voice is not None else VoiceSink()

    def screen_sink(msg: str) -> bool:
        print(f"<screen_alert> {msg}")
        return scr.show(msg)

    def voice_sink(msg: str) -> bool:
        print(f"<voice_callout> {msg}")
        return bool(voc(msg))

    def manual_sink(msg: str) -> bool:
        print(f"<manual_confirm> {msg}")
        return scr.show(f"请确认：{msg}")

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

# ---------------------------------------------------------------- 随口说（板载 ASR）
class BoardVoiceInput:
    """松果CAM 板载「随口说」：SenseVoice 本地识别（不把语音传云端）。

    实测（2026-12-21 真机）：
    - 模型 `/root/models/sensevoice-maixcam2/model.mud`（预装），stream=False
      首次加载约 12s、占约 50MB 可用内存；所以构造后后台预热，不阻塞 UI；
    - 加载前需临时关 NPU AI ISP（`app.set_sys_config_kv('npu','ai_isp','0')`），
      模型就绪后立刻恢复原值；恢复成 1 后 refer 推理仍正常（已真机验证）；
    - 录音 16k 单声道 4 秒 → `asr.refer(audio_data=pcm)` 约 0.8–1.2s 出文本。
    失败如实抛错，不伪造识别结果；warmup 失败后 listen 会报错让 UI 降级到手机补图。
    """

    def __init__(self, model_path: str = "/root/models/sensevoice-maixcam2/model.mud",
                 seconds: float = 4.0, *, preload: bool = True):
        self.model_path = str(model_path)
        self.seconds = max(1.0, float(seconds))
        self._asr = None
        self._error = ""
        self._loading = False
        self._lock = threading.Lock()
        if preload:
            self.warmup_async()

    def warmup_async(self) -> None:
        with self._lock:
            if self._asr is not None or self._loading:
                return
            self._loading = True
        threading.Thread(target=self._load, name="kitchen-asr-warmup",
                         daemon=True).start()

    def _load(self) -> None:
        maix_app = None
        prev = None
        changed = False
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
        except Exception as e:  # noqa: BLE001 — 失败如实记下，listen 时上报
            self._error = f"{type(e).__name__}: {e}"
        finally:
            if changed and maix_app is not None:
                try:
                    maix_app.set_sys_config_kv(
                        "npu", "ai_isp", str(prev if prev is not None else "1"))
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._loading = False

    def listen(self, on_tick: Callable[[str], None] | None = None) -> str:
        """录一句「还有…」并返回文本；模型未就绪时短暂等待并回报进度。"""
        if self._asr is None and not self._loading:
            self.warmup_async()
        t0 = time.time()
        while self._asr is None:
            if self._error:
                raise RuntimeError(f"语音识别不可用：{self._error}")
            if time.time() - t0 > 40.0:
                raise RuntimeError("语音模型准备超时")
            if on_tick:
                on_tick("语音准备中…（首次约 10–15 秒）")
            time.sleep(0.25)
        from maix import audio  # type: ignore
        rec = audio.Recorder(sample_rate=16000, channel=1, block=False)
        rec.volume(100)
        pcm = b""
        rec_t0 = time.time()
        while time.time() - rec_t0 < self.seconds:
            chunk = rec.record(-1)
            if chunk:
                pcm += chunk
            rem = max(0, int(self.seconds - (time.time() - rec_t0) + 0.999))
            if on_tick:
                on_tick(f"正在听… 请说「还有…」（剩 {rem}s）")
            time.sleep(0.02)
        if len(pcm) < 3200:
            return ""
        return str(self._asr.refer(audio_data=pcm) or "").strip()


class LiveFrameGrabber:
    """后台实时抓帧器：抓帧/预热在独立线程，主 UI 触摸循环不被 1.8s 预热卡住。

    只在 should_run() 为真时抓（如菜谱页）；抓到的帧经 latest() 非阻塞取用。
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
    - 启动后先连续读帧 warmup_sec 秒（跳过刚开相机过曝的前几帧），再发布；
    - capture(out_path) 把当前内存帧写到巡检/识别用的证据路径，不二次开相机；
    - pause()/resume() 供语音模型加载前让出 AX 资源（模型加载完自动恢复）。
    """

    def __init__(self, width: int = 640, height: int = 480,
                 jpeg_quality: int = 80, *, warmup_sec: float = 1.8,
                 save_interval: float = 0.33, frame_sleep: float = 0.02,
                 capture_timeout: float = 8.0, out_dir: str | Path | None = None,
                 should_run: Callable[[], bool] | None = None, _maix=None):
        self.width = int(width)
        self.height = int(height)
        self.jpeg_quality = int(jpeg_quality)
        self.warmup_sec = max(0.0, float(warmup_sec))
        self.save_interval = max(0.02, float(save_interval))
        self.frame_sleep = max(0.0, float(frame_sleep))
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
        self._thread = threading.Thread(target=self._loop, name="kitchen-realtime-cam",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_ev.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout)
        self._close_cam()
        self._idle_ev.set()

    def pause(self, timeout: float = 3.0) -> None:
        """暂停实时预览并等待相机真正 close（供语音模型加载/其它独占方使用）。"""
        self._pause_ev.set()
        self._idle_ev.wait(max(0.0, timeout))

    def resume(self) -> None:
        self._pause_ev.clear()

    def _open_cam(self):
        camera, image = self._modules()
        return camera.Camera(self.width, self.height, image.Format.FMT_RGB888)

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
                        self._cam = self._open_cam()
                        self._opened_at = time.time()
                        self._next_save = self._opened_at + self.warmup_sec
                    img = self._cam.read(True)
                    now = time.time()
                    if now >= self._next_save:
                        jpg = img.to_jpeg(self.jpeg_quality)
                        data = bytes(jpg.to_bytes()) if hasattr(jpg, "to_bytes") else bytes(jpg)
                        if data:
                            self._publish(data)
                        self._next_save = now + self.save_interval
                    if self.frame_sleep > 0:
                        time.sleep(self.frame_sleep)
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

    def latest(self) -> str | None:
        with self._lock:
            return self._latest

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
                    "error": self._error, "seq": self._seq}
