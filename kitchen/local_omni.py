#!/usr/bin/env python3
"""Mac dev 本机 MiniCPM-o 4.5 适配（只服务 KITCHEN_ENV=dev）。

把 `misc_service/dev.sh omni` 拉起的 llama-omni-server（ws://127.0.0.1:19080/backend）
接进主链路时需要三件 Mac 替身：
- 服务生命周期：`ensure_service()` 懒加载/复用本机 `omni` 服务（退出时只停自己拉起的）；
- 音频通道：真实 Mac 麦克风/扬声器（voice-venv 的 sounddevice worker）或
  `KITCHEN_OMNI_AUDIO_WAV` 文件回放（无设备/回归测试用）；
- 画面来源：没有板端相机时用 `tests/fixtures` 夹具帧（或 `KITCHEN_OMNI_FRAME`），
  与 qa 的 RealtimeCamera.latest_jpeg 接口保持一致。

不触碰 qa/prod：这些 helper 只在 dev + local 协议下由 board_run / OmniConfig 调用。
"""
from __future__ import annotations

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_FRAME = ROOT / "tests" / "fixtures" / "ingredients1.jpg"
AUDIO_WORKER = ROOT / "kitchen" / "voice_workers" / "omni_audio_worker.py"

_LEASE = None
_LEASE_LOCK = threading.Lock()


def ensure_service() -> bool:
    """确保 dev 本机 omni 服务在跑；只复用/只释放本次拉起的服务。"""
    global _LEASE
    if (os.environ.get("KITCHEN_ENV") or "dev").strip().lower() not in ("", "dev"):
        return False
    if os.environ.get("KITCHEN_DEV_AUTOSTART") == "0":
        return True
    if str(os.environ.get("KITCHEN_OMNI_AUTOSTART") or "1") == "0":
        return True
    with _LEASE_LOCK:
        if _LEASE is not None and not getattr(_LEASE, "_closed", False):
            return True
        try:
            from misc_service import lifecycle
            _LEASE = lifecycle.acquire(
                ["omni"], default=("omni",), best_effort=True,
                source="omni_mode", release_on_exit=True)
        except Exception as e:  # noqa: BLE001 — 服务起不来由后续建连诚实报错
            print(f"[kitchen] 本机 omni 服务自动拉起跳过：{type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)
            return False
        return True


def _fixture_path() -> Path:
    raw = str(os.environ.get("KITCHEN_OMNI_FRAME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return FIXTURE_FRAME


def make_dev_frame_fn(base_fn: Callable[[], Any] | None = None) -> Callable[[], bytes | None]:
    """dev 帧源：优先真实/实时帧，拿不到时回落夹具帧。"""
    fallback_cache: dict[str, Any] = {"path": "", "bytes": None}

    def _fixture() -> bytes | None:
        p = _fixture_path()
        key = str(p)
        if fallback_cache["path"] != key:
            fallback_cache["path"] = key
            try:
                fallback_cache["bytes"] = p.read_bytes()
            except OSError:
                fallback_cache["bytes"] = None
        data = fallback_cache["bytes"]
        if isinstance(data, bytes) and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
            return data
        return None

    def frame_fn() -> bytes | None:
        if callable(base_fn):
            try:
                got = base_fn()
            except Exception:  # noqa: BLE001 — 真板相机不在 Mac 时安静回落夹具
                got = None
            if isinstance(got, (bytes, bytearray)) and bytes(got).startswith(b"\xff\xd8"):
                return bytes(got)
        return _fixture()

    return frame_fn


class _FileSpeaker:
    def __init__(self, owner: "FileOmniAudio"):
        self.owner = owner

    def put(self, pcm: bytes, sample_rate: int = 24000, device: str | None = None) -> None:
        if pcm:
            self.owner.played_bytes += len(pcm)
            self.owner.last_played_rate = int(sample_rate)
            self.owner.play_chunks += 1

    def stop(self) -> None:
        pass


class FileOmniAudio:
    """确定性本地音频替身：把 WAV（16k mono S16）切成 1s unit 循环喂给 Omni。"""

    def __init__(self, wav_path: str | Path):
        self.wav_path = Path(wav_path).expanduser()
        self._units: list[bytes] = []
        self._load_wav()
        self._on_unit: Callable[[bytes], None] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = 0.0
        self._last_unit_ts = 0.0
        self.played_bytes = 0
        self.play_chunks = 0
        self.last_played_rate = 0

    def _load_wav(self) -> None:
        with wave.open(str(self.wav_path), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if width != 2 or rate != 16000:
            raise ValueError("KITCHEN_OMNI_AUDIO_WAV 需 16k/16bit PCM WAV")
        if channels == 2:
            import array
            a = array.array("h")
            a.frombytes(raw)
            mono = array.array("h", ((a[i] + a[i + 1]) // 2
                                     for i in range(0, len(a) - 1, 2)))
            raw = mono.tobytes()
        elif channels != 1:
            raise ValueError(f"不支持的声道数：{channels}")
        unit = 32000  # 16000 * 2 bytes = 1s
        self._units = [raw[i:i + unit] for i in range(0, len(raw), unit) if raw[i:i + unit]]
        if not self._units:
            raise ValueError("WAV 为空")

    def start_speaker(self):
        return _FileSpeaker(self)

    def set_on_unit(self, fn: Callable[[bytes], None]) -> None:
        self._on_unit = fn

    def start_mic(self) -> None:
        self._started_at = time.time()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="dev-omni-wav",
                                        daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        idx = 0
        while not self._stop.is_set():
            unit = self._units[idx % len(self._units)]
            idx += 1
            self._last_unit_ts = time.time()
            cb = self._on_unit
            if callable(cb):
                try:
                    cb(unit)
                except Exception:  # noqa: BLE001
                    pass
            self._stop.wait(1.0)

    def mic_healthy(self) -> bool:
        if self._stop.is_set():
            return False
        if self._last_unit_ts:
            return time.time() - self._last_unit_ts < 4.0
        return time.time() - self._started_at < 5.0

    def stop_mic(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def stop_speaker(self) -> None:
        pass


class _MacSpeaker:
    def __init__(self, owner: "MacOmniAudio"):
        self.owner = owner

    def put(self, pcm: bytes, sample_rate: int = 24000, device: str | None = None) -> None:
        self.owner._send({"cmd": "play",
                          "pcm16_b64": base64.b64encode(bytes(pcm)).decode("ascii"),
                          "sample_rate": int(sample_rate)})

    def stop(self) -> None:
        pass


class MacOmniAudio:
    """Mac 真实麦克风/扬声器：交给 voice-venv 里的 sounddevice worker 执行。"""

    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._out_q: queue.Queue = queue.Queue()
        self._reader: threading.Thread | None = None
        self._on_unit: Callable[[bytes], None] | None = None
        self._stop = threading.Event()
        self._started_at = 0.0
        self._last_unit_ts = 0.0
        self.error = ""
        self._lock = threading.Lock()

    def _python(self) -> str:
        raw = str(os.environ.get("KITCHEN_OMNI_AUDIO_PYTHON") or "").strip()
        if raw:
            return raw
        cand = Path.home() / "code" / "ai" / "voice-venv" / "bin" / "python"
        if cand.is_file():
            return str(cand)
        return sys.executable

    def _send(self, obj: dict) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise RuntimeError(self.error or "本机音频 worker 未运行")
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def start_speaker(self):
        if not AUDIO_WORKER.is_file():
            raise RuntimeError(f"缺本地音频 worker：{AUDIO_WORKER}")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        cmd = [self._python(), "-u", str(AUDIO_WORKER)]
        self._proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1)
        self._reader = threading.Thread(target=self._read_loop, name="dev-omni-audio",
                                        daemon=True)
        self._reader.start()
        return _MacSpeaker(self)

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in proc.stdout:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except Exception:  # noqa: BLE001 — 非协议输出忽略
                continue
            kind = ev.get("event")
            if kind == "unit":
                try:
                    pcm = base64.b64decode(str(ev.get("pcm16_b64") or ""))
                except Exception:  # noqa: BLE001
                    continue
                if not pcm:
                    continue
                self._last_unit_ts = time.time()
                cb = self._on_unit
                if callable(cb):
                    try:
                        cb(pcm)
                    except Exception:  # noqa: BLE001
                        pass
            elif kind == "error":
                self.error = str(ev.get("error") or "audio worker error")[:200]

    def set_on_unit(self, fn: Callable[[bytes], None]) -> None:
        self._on_unit = fn

    def start_mic(self) -> None:
        self._started_at = time.time()
        self._send({"cmd": "start_mic"})

    def mic_healthy(self) -> bool:
        proc = self._proc
        if self.error or proc is None or proc.poll() is not None:
            return False
        if self._last_unit_ts:
            return time.time() - self._last_unit_ts < 4.0
        return time.time() - self._started_at < 5.0

    def _shutdown(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=1.5)
                except Exception:  # noqa: BLE001
                    proc.kill()
        finally:
            for s in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if s:
                        s.close()
                except Exception:  # noqa: BLE001
                    pass

    def stop_mic(self) -> None:
        self._shutdown()

    def stop_speaker(self) -> None:
        self._shutdown()


def make_local_audio_factory() -> Callable[[], Any] | None:
    """dev Mac 音频通道：优先显式 WAV 回放，否则真实麦克风/扬声器 worker。"""
    wav = str(os.environ.get("KITCHEN_OMNI_AUDIO_WAV") or "").strip()
    if wav:
        if not Path(wav).expanduser().is_file():
            return None

        def wav_factory():
            return FileOmniAudio(wav)
        return wav_factory
    if not AUDIO_WORKER.is_file():
        return None
    return lambda: MacOmniAudio()
