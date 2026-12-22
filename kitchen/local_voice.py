#!/usr/bin/env python3
"""dev 本机语音链路：SenseVoice(ASR) + VoxCPM2(TTS)，模型放在 ~/code/ai/。

设计：
- kitchen-agent 系统 Python 不装 torch/onnx；本模块用 ~/code/ai/voice-venv 的
  Python 启动常驻 worker 子进程（JSON-lines），避免每次调用重复加载模型。
- 模型路径可用环境变量覆盖：
    KITCHEN_VOICE_PYTHON   默认 ~/code/ai/voice-venv/bin/python
    KITCHEN_SENSEVOICE_DIR 默认 ~/code/ai/sensevoice
    KITCHEN_VOXCPM2_DIR    默认 ~/code/ai/voxcpm2
    KITCHEN_VOXCPM_TIMESTEPS 默认 4（dev 速度优先；质量可调 6–10）
    KITCHEN_VOXCPM_DEVICE  默认 auto（Apple Silicon 优先 mps，失败可显式 cpu）
    KITCHEN_VOICE_INPUT_DEVICE   可选，录音设备名/索引（如 "UGREEN USB MIC-CM564"）
    KITCHEN_VOICE_OUTPUT_DEVICE  可选，播放设备名/索引（如 "Mac mini Speakers"）
  也可用 env/dev.yaml 的 voice: 段覆盖。
- 只服务 dev；qa/prod 仍走板端 SenseVoice + MAP API，不受本模块影响。

CLI：
    python3 -m kitchen.local_voice status
    python3 -m kitchen.local_voice asr path/to/audio.wav
    python3 -m kitchen.local_voice tts "灶台有明火" --out /tmp/a.wav [--play]
    python3 -m kitchen.local_voice selftest
"""
from __future__ import annotations

import argparse
import atexit
import base64
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
WORKER_DIR = Path(__file__).resolve().parent / "voice_workers"
ASR_WORKER = WORKER_DIR / "asr_worker.py"
TTS_WORKER = WORKER_DIR / "tts_worker.py"
DEFAULT_DEV_WAV = ""


def _cfg(key: str, default=None):
    try:
        from . import settings
        v = settings.get(f"voice.{key}", None)
        return default if v in (None, "") else v
    except Exception:  # noqa: BLE001 — 无配置时回落环境变量/默认值
        return default


@dataclass
class VoiceConfig:
    python: Path
    sensevoice_dir: Path
    voxcpm2_dir: Path
    timesteps: int = 4
    device: str = "auto"


def voice_config() -> VoiceConfig:
    py = (os.environ.get("KITCHEN_VOICE_PYTHON") or _cfg("python")
          or "~/code/ai/voice-venv/bin/python")
    sv = (os.environ.get("KITCHEN_SENSEVOICE_DIR") or _cfg("sensevoice_dir")
          or "~/code/ai/sensevoice")
    vx = (os.environ.get("KITCHEN_VOXCPM2_DIR") or _cfg("voxcpm2_dir")
          or "~/code/ai/voxcpm2")
    ts = (os.environ.get("KITCHEN_VOXCPM_TIMESTEPS") or _cfg("timesteps") or 4)
    dev = os.environ.get("KITCHEN_VOXCPM_DEVICE") or _cfg("device") or "auto"
    try:
        steps = max(1, int(ts))
    except (TypeError, ValueError):
        steps = 4
    return VoiceConfig(
        python=Path(str(py)).expanduser(),
        sensevoice_dir=Path(str(sv)).expanduser(),
        voxcpm2_dir=Path(str(vx)).expanduser(),
        timesteps=steps,
        device=str(dev),
    )


def _asr_model_path(cfg: VoiceConfig) -> Path:
    int8 = cfg.sensevoice_dir / "model.int8.onnx"
    return int8 if int8.exists() else cfg.sensevoice_dir / "model.onnx"


def sensevoice_status(cfg: VoiceConfig | None = None) -> tuple[bool, str]:
    cfg = cfg or voice_config()
    missing: list[str] = []
    if not cfg.python.exists():
        missing.append(str(cfg.python))
    model = _asr_model_path(cfg)
    if not model.exists():
        missing.append(str(model))
    tokens = cfg.sensevoice_dir / "tokens.txt"
    if not tokens.exists():
        missing.append(str(tokens))
    if missing:
        return False, "缺 " + " / ".join(missing)
    return True, f"{model} · {tokens} · python={cfg.python}"


def voxcpm2_status(cfg: VoiceConfig | None = None) -> tuple[bool, str]:
    cfg = cfg or voice_config()
    needed = [
        cfg.python,
        cfg.voxcpm2_dir / "model.safetensors",
        cfg.voxcpm2_dir / "audiovae.pth",
        cfg.voxcpm2_dir / "tokenizer.json",
    ]
    missing = [str(p) for p in needed if not p.exists()]
    if missing:
        return False, "缺 " + " / ".join(missing)
    return True, (f"{cfg.voxcpm2_dir} · python={cfg.python} "
                  f"· timesteps={cfg.timesteps} · device={cfg.device}")


class WorkerError(RuntimeError):
    pass


class ServiceUnavailable(RuntimeError):
    """常驻语音服务未运行/不可达时回落本地 worker。"""


# 本机 HTTP 服务绝不能被系统 HTTP_PROXY/HTTPS_PROXY 劫持到代理
_SERVICE_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _service_state_file() -> Path:
    return (Path(os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()
            / "run" / "voice-service.json")


def _service_base(cfg: VoiceConfig | None = None) -> str:
    """返回常驻服务 URL：显式 env 优先；否则 dev 下看 state 文件且 pid 存活。"""
    if os.environ.get("KITCHEN_VOICE_IN_SERVICE") == "1":
        return ""  # 服务自身/其 worker 内直接走本地 worker，避免 HTTP 自调用
    url = (os.environ.get("KITCHEN_VOICE_SERVICE_URL") or "").strip().rstrip("/")
    if url:
        return url
    try:
        from . import settings
        if settings.profile() != "dev":
            return ""
    except Exception:  # noqa: BLE001
        return ""
    try:
        state = json.loads(_service_state_file().read_text(encoding="utf-8"))
        pid = int(state.get("pid") or 0)
        if pid <= 0:
            return ""
        os.kill(pid, 0)
        return str(state.get("url") or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001 — 无服务/状态坏/pid 已退，回落本地
        return ""


_AUTO_LEASE = None
_AUTO_LEASE_LOCK = threading.Lock()


def _autostart_service_base(cfg: VoiceConfig | None = None) -> str:
    """dev 本地运行：服务未起时自动拉起 voice 服务；本次拉起会在进程退出时释放。

    仅在 dev、未显式指定服务 URL、不在服务进程内、ASR/TTS 模型都就绪时启用；
    测试里 monkeypatch 了 _service_base/状态函数或没有模型的机器不会触发。
    """
    global _AUTO_LEASE
    if os.environ.get("KITCHEN_VOICE_IN_SERVICE") == "1":
        return ""
    if (os.environ.get("KITCHEN_VOICE_SERVICE_URL") or "").strip():
        return ""
    if (os.environ.get("KITCHEN_DEV_AUTOSTART") or "1").strip() == "0":
        return ""
    if (os.environ.get("KITCHEN_VOICE_AUTOSTART") or "1").strip() == "0":
        return ""
    try:
        from . import settings
        if settings.profile() != "dev":
            return ""
    except Exception:  # noqa: BLE001
        return ""
    cfg = cfg or voice_config()
    if not (sensevoice_status(cfg)[0] and voxcpm2_status(cfg)[0]):
        return ""
    with _AUTO_LEASE_LOCK:
        if _AUTO_LEASE is None:
            try:
                from misc_service import lifecycle
                _AUTO_LEASE = lifecycle.acquire(
                    ["voice"], default=("voice",), best_effort=True,
                    source="local_voice")
            except Exception as e:  # noqa: BLE001 — 自动拉起失败则走原有本地 worker 回落
                print(f"[kitchen] voice 服务自动拉起失败：{type(e).__name__}: {e}",
                      file=sys.stderr)
                return ""
    return _service_base(cfg)


def _service_base_or_autostart(cfg: VoiceConfig | None = None) -> str:
    base = _service_base(cfg)
    if base:
        return base
    return _autostart_service_base(cfg)


def _service_json(path: str, payload: dict | None = None, *,
                  timeout: float = 5.0, base: str = "",
                  allow_not_ok: bool = False) -> dict:
    base = (base or _service_base() or "").rstrip("/")
    if not base:
        raise ServiceUnavailable("voice service 未运行")
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        base + path, data=data, headers=headers,
        method="GET" if payload is None else "POST")
    try:
        with _SERVICE_OPENER.open(req, timeout=max(0.5, float(timeout))) as resp:
            raw = resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        try:
            msg = str((json.loads(body) or {}).get("error") or body)
        except Exception:  # noqa: BLE001
            msg = body
        raise WorkerError(f"voice service HTTP {e.code}: {msg}") from e
    except Exception as e:  # noqa: BLE001 — 连不上/超时：调用方决定是否回落
        raise ServiceUnavailable(f"{type(e).__name__}: {e}") from e
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        raise WorkerError(f"voice service 返回非 JSON：{raw[:120]}") from e
    if not isinstance(obj, dict):
        raise WorkerError("voice service 返回非对象 JSON")
    if obj.get("ok") is False and not allow_not_ok:
        raise WorkerError(str(obj.get("error") or "voice service 失败"))
    return obj


class PersistentWorker:
    """JSON-lines 常驻子进程；线程安全，自动跳过库日志非 JSON 行。"""

    def __init__(self, cmd: list[str], *, name: str, env: dict | None = None,
                 log_dir: str | Path | None = None, cwd: str | Path | None = None):
        self.cmd = [str(x) for x in cmd]
        self.name = name
        self.env = dict(env or {})
        self.cwd = str(cwd) if cwd else str(ROOT)
        self.log_dir = Path(log_dir) if log_dir else Path.home() / "code" / "ai" / "voice-logs"
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._log_fh = None
        self._q: queue.Queue = queue.Queue()
        self._ready = False
        self._seq = 0
        self._closing = threading.Event()
        self._reader: threading.Thread | None = None

    @property
    def alive(self) -> bool:
        return bool(self._proc and self._proc.poll() is None and self._ready)

    def _log_path(self) -> Path:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        return self.log_dir / f"{self.name}.log"

    def _log_tail(self, chars: int = 600) -> str:
        try:
            data = self._log_path().read_bytes()[-chars:]
            return data.decode("utf-8", "ignore").strip().replace("\n", " | ")
        except OSError:
            return ""

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    self._q.put(obj)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._q.put({"event": "eof", "returncode": proc.poll()})

    def start(self, timeout: float = 180.0) -> "PersistentWorker":
        with self._lock:
            if self.alive:
                return self
            self._closing.clear()
            self._stop_proc()
            self._q = queue.Queue()
            self._ready = False
            env = os.environ.copy()
            env.update(self.env)
            env.setdefault("PYTHONUNBUFFERED", "1")
            env.setdefault("TQDM_DISABLE", "1")
            env.setdefault("HF_HUB_OFFLINE", "1")
            env.setdefault("TRANSFORMERS_OFFLINE", "1")
            try:
                self._log_fh = open(self._log_path(), "ab")
                self._proc = subprocess.Popen(
                    self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=self._log_fh, text=True, bufsize=1,
                    cwd=self.cwd, env=env,
                )
            except Exception as e:  # noqa: BLE001
                self._stop_proc()
                raise WorkerError(f"{self.name} worker 启动失败：{type(e).__name__}: {e}")
            self._reader = threading.Thread(
                target=self._reader_loop, args=(self._proc,),
                name=f"kitchen-{self.name}-reader", daemon=True)
            self._reader.start()
            deadline = time.monotonic() + max(1.0, float(timeout))
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self._stop_proc()
                    tail = self._log_tail()
                    raise WorkerError(f"{self.name} worker {timeout:.0f}s 内未就绪"
                                      + (f"：{tail}" if tail else ""))
                try:
                    ev = self._q.get(timeout=min(rem, 0.25))
                except queue.Empty:
                    if self._closing.is_set():
                        self._stop_proc()
                        raise WorkerError(f"{self.name} worker 启动被中止")
                    continue
                if self._closing.is_set():
                    self._stop_proc()
                    raise WorkerError(f"{self.name} worker 启动被中止")
                if ev.get("event") == "error" or (ev.get("ok") is False and ev.get("event") != "pong"):
                    err = str(ev.get("error") or "模型加载失败")
                    self._stop_proc()
                    raise WorkerError(f"{self.name} worker：{err}")
                if ev.get("event") == "ready":
                    self._ready = True
                    return self
                if ev.get("event") == "eof":
                    rc = ev.get("returncode")
                    tail = self._log_tail()
                    self._stop_proc()
                    raise WorkerError(f"{self.name} worker 提前退出 rc={rc}"
                                      + (f"：{tail}" if tail else ""))

    def request(self, payload: dict, timeout: float = 120.0) -> dict:
        with self._lock:
            self.start(timeout=max(180.0, float(timeout)) if self.name == "tts" else 60.0)
            self._seq += 1
            rid = self._seq
            msg = dict(payload)
            msg["id"] = rid
            try:
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except Exception as e:  # noqa: BLE001
                self._stop_proc()
                raise WorkerError(f"{self.name} worker 写入失败：{type(e).__name__}: {e}")
            deadline = time.monotonic() + max(1.0, float(timeout))
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise WorkerError(f"{self.name} worker 请求超时（{timeout:.0f}s）")
                try:
                    resp = self._q.get(timeout=min(rem, 0.25))
                except queue.Empty:
                    if self._closing.is_set():
                        raise WorkerError(f"{self.name} worker 已关闭")
                    continue
                if self._closing.is_set():
                    raise WorkerError(f"{self.name} worker 已关闭")
                if resp.get("event") == "eof":
                    rc = resp.get("returncode")
                    tail = self._log_tail()
                    self._stop_proc()
                    raise WorkerError(f"{self.name} worker 退出 rc={rc}"
                                      + (f"：{tail}" if tail else ""))
                if resp.get("id") != rid:
                    continue
                if resp.get("ok") is False:
                    raise WorkerError(str(resp.get("error") or f"{self.name} worker 失败"))
                return resp

    def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        self._ready = False
        if proc is not None:
            try:
                if proc.poll() is None:
                    if proc.stdin:
                        try:
                            proc.stdin.write('{"cmd":"quit"}\n')
                            proc.stdin.flush()
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        proc.wait(timeout=1.5)
                    except Exception:  # noqa: BLE001
                        try:
                            proc.kill()
                        except Exception:  # noqa: BLE001
                            pass
            finally:
                for stream in (proc.stdin, proc.stdout):
                    try:
                        if stream:
                            stream.close()
                    except Exception:  # noqa: BLE001
                        pass
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._log_fh = None

    def close(self) -> None:
        # 先标记 closing 唤醒正在 start()/request() 中等待的线程，避免 close 卡在模型加载上
        self._closing.set()
        with self._lock:
            self._stop_proc()


_GLOBAL_LOCK = threading.Lock()
_ASR_WORKER: PersistentWorker | None = None
_TTS_WORKER: PersistentWorker | None = None


def _worker_cmd(kind: str, cfg: VoiceConfig) -> list[str]:
    if kind == "asr":
        return [str(cfg.python), "-u", str(ASR_WORKER),
                "--model-dir", str(cfg.sensevoice_dir)]
    return [str(cfg.python), "-u", str(TTS_WORKER),
            "--model-dir", str(cfg.voxcpm2_dir),
            "--device", cfg.device,
            "--timesteps", str(cfg.timesteps)]


def _get_worker(kind: str, cfg: VoiceConfig | None = None) -> PersistentWorker:
    global _ASR_WORKER, _TTS_WORKER
    cfg = cfg or voice_config()
    with _GLOBAL_LOCK:
        cur = _ASR_WORKER if kind == "asr" else _TTS_WORKER
        if cur is None or cur.cmd != _worker_cmd(kind, cfg):
            if cur is not None:
                cur.close()
            log_dir = Path(os.environ.get("KITCHEN_VOICE_LOG_DIR")
                           or Path.home() / "code" / "ai" / "voice-logs")
            cur = PersistentWorker(
                _worker_cmd(kind, cfg), name=kind,
                env={"KITCHEN_ENV": "dev"},
                log_dir=log_dir,
            )
            if kind == "asr":
                _ASR_WORKER = cur
            else:
                _TTS_WORKER = cur
        return cur


def asr_transcribe_wav(path: str | Path, *, cfg: VoiceConfig | None = None,
                       timeout: float = 60.0) -> str:
    cfg = cfg or voice_config()
    ok, detail = sensevoice_status(cfg)
    if not ok:
        raise RuntimeError(f"SenseVoice 未就绪：{detail}")
    base = _service_base_or_autostart(cfg)
    if base:
        try:
            resp = _service_json("/asr/transcribe_wav", {"wav": str(path)},
                                 timeout=float(timeout) + 5.0, base=base)
            return str(resp.get("text") or "").strip()
        except ServiceUnavailable as e:
            print(f"[kitchen] voice service 不可用，回落本地 ASR：{e}", file=sys.stderr)
    resp = _get_worker("asr", cfg).request(
        {"cmd": "transcribe_wav", "wav": str(path)}, timeout=timeout)
    return str(resp.get("text") or "").strip()


def asr_transcribe_pcm(pcm: bytes, *, cfg: VoiceConfig | None = None,
                       sample_rate: int = 16000, timeout: float = 60.0) -> str:
    if len(pcm) < 3200:
        return ""
    cfg = cfg or voice_config()
    ok, detail = sensevoice_status(cfg)
    if not ok:
        raise RuntimeError(f"SenseVoice 未就绪：{detail}")
    base = _service_base_or_autostart(cfg)
    if base:
        try:
            resp = _service_json(
                "/asr/transcribe_pcm",
                {"pcm16_b64": base64.b64encode(bytes(pcm)).decode(),
                 "sample_rate": int(sample_rate)},
                timeout=float(timeout) + 5.0, base=base)
            return str(resp.get("text") or "").strip()
        except ServiceUnavailable as e:
            print(f"[kitchen] voice service 不可用，回落本地 ASR：{e}", file=sys.stderr)
    resp = _get_worker("asr", cfg).request(
        {"cmd": "transcribe_pcm",
         "pcm16_b64": base64.b64encode(bytes(pcm)).decode(),
         "sample_rate": int(sample_rate)}, timeout=timeout)
    return str(resp.get("text") or "").strip()


def asr_record_pcm(seconds: float = 4.0, *, cfg: VoiceConfig | None = None,
                   timeout: float | None = None,
                   device: str | int | None = None) -> bytes:
    cfg = cfg or voice_config()
    ok, detail = sensevoice_status(cfg)
    if not ok:
        raise RuntimeError(f"SenseVoice 未就绪：{detail}")
    to = float(timeout if timeout is not None else max(15.0, float(seconds) + 30.0))
    dev = (device if device not in (None, "")
           else os.environ.get("KITCHEN_VOICE_INPUT_DEVICE"))
    payload = {"seconds": float(seconds)}
    if dev not in (None, ""):
        payload["device"] = dev
    base = _service_base_or_autostart(cfg)
    if base:
        try:
            resp = _service_json("/asr/record", payload, timeout=to + 5.0,
                                 base=base)
            return base64.b64decode(str(resp.get("pcm16_b64") or ""))
        except ServiceUnavailable as e:
            print(f"[kitchen] voice service 不可用，回落本地录音：{e}", file=sys.stderr)
    req = {"cmd": "record", **payload}
    resp = _get_worker("asr", cfg).request(req, timeout=to)
    return base64.b64decode(str(resp.get("pcm16_b64") or ""))


def synthesize_speech_local(text: str, out_wav: str | Path, *,
                            timesteps: int | None = None,
                            timeout: float | None = None,
                            cfg: VoiceConfig | None = None) -> str:
    text = str(text or "").strip()
    if not text:
        raise ValueError("TTS 文本为空")
    cfg = cfg or voice_config()
    ok, detail = voxcpm2_status(cfg)
    if not ok:
        raise RuntimeError(f"VoxCPM2 未就绪：{detail}")
    to = float(timeout if timeout is not None
               else os.environ.get("KITCHEN_VOXCPM_TIMEOUT", "300"))
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    base = _service_base_or_autostart(cfg)
    if base:
        try:
            resp = _service_json(
                "/tts/speak",
                {"text": text, "out_wav": str(out),
                 "timesteps": int(timesteps or cfg.timesteps)},
                timeout=to + 5.0, base=base)
            if not out.exists() or out.stat().st_size < 44:
                raise WorkerError(f"voice service 未写出有效 WAV：{out}")
            return str(resp.get("wav") or out)
        except ServiceUnavailable as e:
            print(f"[kitchen] voice service 不可用，回落本地 TTS：{e}", file=sys.stderr)
    resp = _get_worker("tts", cfg).request(
        {"cmd": "speak", "text": text, "out_wav": str(out),
         "timesteps": int(timesteps or cfg.timesteps)}, timeout=to)
    if not out.exists() or out.stat().st_size < 44:
        raise WorkerError(f"VoxCPM2 未写出有效 WAV：{out}")
    return str(out)


def play_wav_mac(path: str | Path, *, timeout: float = 120.0,
                 device: str | int | None = None) -> bool:
    """Mac 本机播放 WAV；默认 afplay，可用 KITCHEN_VOICE_OUTPUT_DEVICE 指定设备。

    指定设备时走 scripts/dev_audio_loop.py（sounddevice/PortAudio，支持
    "Mac mini Speakers" / USB 声卡），避免 afplay 跟随系统默认输出跑到虚拟声卡。
    dev 全 mimic 时可设 `KITCHEN_VOICE_OUTPUT_CAPTURE_DIR`：不物理发声，改把
    合成 WAV 复制到捕获目录并写 manifest（虚拟扬声器）。失败返回 False 不伪装已执行。
    """
    cap = os.environ.get("KITCHEN_VOICE_OUTPUT_CAPTURE_DIR")
    if cap:
        try:
            from . import dev_mimic
            dev_mimic.capture_wav_for_tts(path, cap)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 虚拟扬声器捕获失败：{type(e).__name__}: {e}",
                  file=sys.stderr)
            return False
    dev = (device if device not in (None, "")
           else os.environ.get("KITCHEN_VOICE_OUTPUT_DEVICE"))
    if dev not in (None, ""):
        helper = ROOT / "scripts" / "dev_audio_loop.py"
        try:
            cfg = voice_config()
            proc = subprocess.run(
                [str(cfg.python), str(helper), "play", "--wav", str(path),
                 "--out-device", str(dev)],
                timeout=timeout, capture_output=True)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", "ignore")[:200]
                print(f"[kitchen] 指定设备播放失败 rc={proc.returncode}：{err}",
                      file=sys.stderr)
            return proc.returncode == 0
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] 指定设备播放失败：{type(e).__name__}: {e}",
                  file=sys.stderr)
            return False
    try:
        proc = subprocess.run(["afplay", str(path)], timeout=timeout,
                              capture_output=True)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "ignore")[:160]
            print(f"[kitchen] afplay 失败 rc={proc.returncode}：{err}", file=sys.stderr)
        return proc.returncode == 0
    except Exception as e:  # noqa: BLE001
        print(f"[kitchen] afplay 播放失败：{type(e).__name__}: {e}", file=sys.stderr)
        return False


def make_local_voice_sink(*, tmp_dir: str | None = None,
                          synth: Callable[[str, Path], str] | None = None,
                          player: Callable[[str], bool] | None = None,
                          timesteps: int | None = None):
    """返回与 board.VoiceSink 同接口的可调用 sink；模型懒加载。"""
    from . import board

    if synth is None:
        if timesteps is None:
            synth = synthesize_speech_local
        else:
            def synth(msg: str, out: Path) -> str:
                return synthesize_speech_local(msg, out, timesteps=timesteps)
    if player is None:
        player = play_wav_mac
    return board.VoiceSink(synth=synth, player=player, tmp_dir=tmp_dir)


def preload_tts_async(cfg: VoiceConfig | None = None) -> threading.Thread:
    """后台预加载 VoxCPM2（约 20s+），不阻塞 UI 启动。"""
    cfg = cfg or voice_config()
    base = _service_base_or_autostart(cfg)
    if base:
        try:
            # /health 的 ok=False 可能只是 TTS 后台加载中；服务本身已接管加载
            _service_json("/health", None, timeout=2.0, base=base,
                          allow_not_ok=True)
            t = threading.Thread(target=lambda: None,
                                 name="kitchen-tts-preload-service", daemon=True)
            t.start()
            return t
        except ServiceUnavailable:
            pass

    def _run() -> None:
        try:
            ok, detail = voxcpm2_status(cfg)
            if not ok:
                print(f"[kitchen] VoxCPM2 预加载跳过：{detail}", file=sys.stderr)
                return
            _get_worker("tts", cfg).start(timeout=300.0)
        except Exception as e:  # noqa: BLE001
            print(f"[kitchen] VoxCPM2 预加载失败：{type(e).__name__}: {e}",
                  file=sys.stderr)

    t = threading.Thread(target=_run, name="kitchen-tts-preload", daemon=True)
    t.start()
    return t


def close_asr_worker() -> None:
    global _ASR_WORKER
    with _GLOBAL_LOCK:
        w, _ASR_WORKER = _ASR_WORKER, None
    if w is not None:
        w.close()


def close_local_voice() -> None:
    global _ASR_WORKER, _TTS_WORKER
    with _GLOBAL_LOCK:
        asr, _ASR_WORKER = _ASR_WORKER, None
        tts, _TTS_WORKER = _TTS_WORKER, None
    for w in (asr, tts):
        if w is not None:
            w.close()


atexit.register(close_local_voice)


class LocalVoiceInput:
    """Mac dev 版「随口说」：接口与 board.BoardVoiceInput 同构。

    - `transcribe(pcm)` / `listen()` 走 SenseVoiceWorker（16k 单声道 PCM，与板端同口径）；
    - 录音默认用本机麦克风（worker 内 sounddevice）；测试可用 `KITCHEN_VOICE_WAV`
      或 `listen(wav_path=...)` 注入 WAV，不依赖麦克风权限；
    - `start_watch()` 用固定窗口轮询（dev mimic），重叠去重语义保持与板端一致。
    """

    def __init__(self, seconds: float = 4.0, *, preload: bool = True,
                 cfg: VoiceConfig | None = None):
        self.seconds = max(1.0, float(seconds))
        self._cfg = cfg or voice_config()
        self._error = ""
        self._ready = False
        self._watch_thread: threading.Thread | None = None
        self._watch_stop = threading.Event()
        self._watch_pause = threading.Event()
        self._watch_error = ""
        if preload:
            self.warmup_sync()

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def error(self) -> str:
        return self._error

    def warmup_sync(self) -> bool:
        if self._ready:
            return True
        base = _service_base(self._cfg)
        if base:
            try:
                health = _service_json("/health", None, timeout=2.0, base=base,
                                       allow_not_ok=True)
                asr = health.get("asr") or {}
                if asr.get("ready"):
                    self._error = ""
                    self._ready = True
                    return True
                state = str(asr.get("state") or "")
                if state:
                    self._error = (str(asr.get("error") or "") if state == "error"
                                   else f"voice service ASR {state}")
                    return False
            except ServiceUnavailable:
                pass
        ok, detail = sensevoice_status(self._cfg)
        if not ok:
            self._error = detail
            return False
        try:
            _get_worker("asr", self._cfg).start(timeout=60.0)
            self._error = ""
            self._ready = True
            return True
        except Exception as e:  # noqa: BLE001
            self._error = f"{type(e).__name__}: {e}"
            return False

    def transcribe(self, pcm: bytes) -> str:
        if len(pcm) < 3200:
            return ""
        if not self.warmup_sync():
            raise RuntimeError(f"语音识别不可用：{self._error or '未加载'}")
        return asr_transcribe_pcm(pcm, cfg=self._cfg)

    def transcribe_wav(self, path: str | Path) -> str:
        if not self.warmup_sync():
            raise RuntimeError(f"语音识别不可用：{self._error or '未加载'}")
        return asr_transcribe_wav(path, cfg=self._cfg)

    def listen(self, on_tick: Callable[[str], None] | None = None,
               wav_path: str | Path | None = None) -> str:
        if not self.warmup_sync():
            raise RuntimeError(f"语音识别不可用：{self._error or '未加载'}")
        src = wav_path or os.environ.get("KITCHEN_VOICE_WAV") or DEFAULT_DEV_WAV
        if src:
            if on_tick:
                on_tick("识别音频…")
            return self.transcribe_wav(src)
        self._watch_pause.set()
        try:
            if on_tick:
                on_tick(f"正在听…（{self.seconds:.0f}s）")
            try:
                pcm = asr_record_pcm(self.seconds, cfg=self._cfg)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(
                    f"Mac 麦克风录音失败：{type(e).__name__}: {e}；"
                    "可设置 KITCHEN_VOICE_WAV 用音频文件测试") from e
            if on_tick:
                on_tick("识别中…")
            return self.transcribe(pcm)
        finally:
            self._watch_pause.clear()

    def watch_active(self) -> bool:
        return bool(self._watch_thread and self._watch_thread.is_alive())

    def start_watch(self, on_text: Callable[[str], None], *,
                    seconds: float = 3.5) -> bool:
        if not self._ready:
            return False
        if self.watch_active():
            return True
        window = max(1.5, float(seconds))
        self._watch_stop.clear()
        self._watch_thread = threading.Thread(
            target=self._watch_loop, args=(on_text, window),
            name="kitchen-voice-watch-mac", daemon=True)
        self._watch_thread.start()
        return True

    def _watch_loop(self, on_text: Callable[[str], None], window: float) -> None:
        last_text = ""
        last_ts = 0.0
        while not self._watch_stop.is_set():
            if self._watch_pause.is_set():
                time.sleep(0.05)
                continue
            t0 = time.time()
            try:
                pcm = asr_record_pcm(window, cfg=self._cfg)
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"
                if msg != self._watch_error:
                    self._watch_error = msg
                    print(f"[kitchen] Mac 常驻录音失败：{msg}", file=sys.stderr)
                time.sleep(0.5)
                continue
            if self._watch_stop.is_set() or self._watch_pause.is_set():
                continue
            try:
                txt = self.transcribe(pcm)
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"
                if msg != self._watch_error:
                    self._watch_error = msg
                    print(f"[kitchen] Mac 常驻识别失败：{msg}", file=sys.stderr)
                time.sleep(0.5)
                continue
            if not txt or self._watch_pause.is_set() or self._watch_stop.is_set():
                time.sleep(max(0.05, window - (time.time() - t0)))
                continue
            now = time.time()
            if not (txt == last_text and now - last_ts < max(2.5, window)):
                last_text, last_ts = txt, now
                try:
                    on_text(txt)
                except Exception as e:  # noqa: BLE001
                    print(f"[kitchen] 语音回调失败：{type(e).__name__}: {e}",
                          file=sys.stderr)
            time.sleep(max(0.05, window * 0.25 - (time.time() - t0)))

    def pause_watch(self) -> None:
        self._watch_pause.set()

    def resume_watch(self) -> None:
        self._watch_pause.clear()

    def stop_watch(self, timeout: float = 1.5) -> None:
        self._watch_stop.set()
        self._watch_pause.clear()
        t, self._watch_thread = self._watch_thread, None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout)

    def close(self) -> None:
        self.stop_watch(timeout=4.0)
        self._ready = False
        close_asr_worker()


def status_dict() -> dict:
    cfg = voice_config()
    asr_ok, asr_detail = sensevoice_status(cfg)
    tts_ok, tts_detail = voxcpm2_status(cfg)
    service: dict = {"url": _service_base(cfg), "running": False}
    if service["url"]:
        try:
            service["health"] = _service_json("/health", None, timeout=1.5,
                                              base=service["url"])
            service["running"] = True
        except Exception as e:  # noqa: BLE001
            service["error"] = f"{type(e).__name__}: {e}"
    return {
        "python": str(cfg.python),
        "sensevoice_dir": str(cfg.sensevoice_dir),
        "voxcpm2_dir": str(cfg.voxcpm2_dir),
        "timesteps": cfg.timesteps,
        "device": cfg.device,
        "sensevoice": {"ready": asr_ok, "detail": asr_detail},
        "voxcpm2": {"ready": tts_ok, "detail": tts_detail},
        "service": service,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dev 本机语音链路 CLI（SenseVoice + VoxCPM2）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="查看模型/venv 是否就绪")
    p_asr = sub.add_parser("asr", help="转写 WAV 文件")
    p_asr.add_argument("wav")
    p_asr.add_argument("--json", action="store_true")
    p_tts = sub.add_parser("tts", help="本地 VoxCPM2 合成语音")
    p_tts.add_argument("text")
    p_tts.add_argument("--out", default="")
    p_tts.add_argument("--timesteps", type=int, default=0)
    p_tts.add_argument("--play", action="store_true")
    p_smoke = sub.add_parser("selftest", help="跑一遍 ASR + TTS 冒烟")
    p_smoke.add_argument("--out", default="")
    args = ap.parse_args(argv)

    if args.cmd == "status":
        print(json.dumps(status_dict(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "asr":
        t0 = time.time()
        text = asr_transcribe_wav(args.wav)
        if args.json:
            print(json.dumps({"text": text, "sec": round(time.time() - t0, 2)},
                             ensure_ascii=False))
        else:
            print(text)
        return 0
    if args.cmd == "tts":
        out = Path(args.out).expanduser() if args.out else (
            Path(tempfile.gettempdir()) / "kitchen_local_tts.wav")
        t0 = time.time()
        wav = synthesize_speech_local(
            args.text, out, timesteps=args.timesteps or None)
        dur = 0.0
        try:
            import soundfile as sf  # 系统 Python 可能无 soundfile，失败不影响
            info = sf.info(wav)
            dur = info.duration
        except Exception:  # noqa: BLE001
            try:
                with wave.open(str(wav), "rb") as wf:
                    dur = wf.getnframes() / float(wf.getframerate() or 1)
            except Exception:  # noqa: BLE001
                pass
        print(json.dumps({"wav": wav, "seconds": round(dur, 2),
                          "elapsed": round(time.time() - t0, 2)},
                         ensure_ascii=False))
        if args.play:
            play_wav_mac(wav)
        return 0
    if args.cmd == "selftest":
        cfg = voice_config()
        asr_ok, asr_detail = sensevoice_status(cfg)
        tts_ok, tts_detail = voxcpm2_status(cfg)
        result = {"asr_ready": asr_ok, "asr_detail": asr_detail,
                  "tts_ready": tts_ok, "tts_detail": tts_detail}
        rc = 0
        if asr_ok:
            sample = cfg.sensevoice_dir / "test_wavs" / "zh.wav"
            if not sample.exists():
                result["asr"] = {"ok": False, "error": "缺 test_wavs/zh.wav"}
                rc = 1
            else:
                t0 = time.time()
                txt = asr_transcribe_wav(sample, cfg=cfg)
                result["asr"] = {"ok": bool(txt), "text": txt,
                                 "sec": round(time.time() - t0, 2)}
                rc |= 0 if txt else 1
        else:
            rc = 1
        if tts_ok:
            out = Path(args.out).expanduser() if args.out else (
                Path(tempfile.gettempdir()) / "kitchen_local_tts_selftest.wav")
            t0 = time.time()
            from . import brand
            wav = synthesize_speech_local(f"你好，{brand.BRAND_NAME}本地语音就绪。",
                                          out, cfg=cfg)
            result["tts"] = {"ok": Path(wav).stat().st_size > 44,
                             "wav": wav, "sec": round(time.time() - t0, 2)}
            rc |= 0 if result["tts"]["ok"] else 1
        else:
            rc = 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        close_local_voice()
        return rc
    return 1


if __name__ == "__main__":
    raise SystemExit(main())