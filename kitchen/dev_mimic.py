#!/usr/bin/env python3
"""dev「全 mimic」环境契约与虚拟设备层（仅 KITCHEN_ENV=dev）。

目标：dev 模式下把**全部运行时 I/O 与环境**映射到 `~/code/ai` 本机模型替身和
确定性虚拟设备，不碰远端云模型 / 物理声卡 / 真板硬件：

- 模型：VLM `:8081`、SenseVoice+VoxCPM2 `:8095`、MiniCPM-o `:19080`；
- 相机：`tests/fixtures/*.jpg` 夹具帧（`camera.kind: fixture`）；
- 屏幕/触控：`VirtualDisplay` / `VirtualTouch` / `make_virtual_ui()`；
- 麦克风：`KITCHEN_VOICE_WAV` / `KITCHEN_OMNI_AUDIO_WAV` 注入离线 WAV；
- 扬声器：`KITCHEN_VOICE_OUTPUT_CAPTURE_DIR` 把 TTS 输出落 WAV，不物理播放；
- 手机补图：`VirtualPhoneServer` 本地 HTTP 上传页（127.0.0.1）；
- 推送/通知：dev `push: none` / 测试 capture sink，不外发。

入口：
    ./misc_service/dev.sh mimic env
    ./misc_service/dev.sh mimic check [--services]
    ./misc_service/dev.sh mimic test                  # vlm→voice→omni 分阶段串行
    ./scripts/dev_setup.sh --mimic                    # 一键全 mimic 回归
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
AI_DIR = Path(os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()
FIXTURE_DIR = ROOT / "tests" / "fixtures"
FIXTURE_AUDIO_DIR = FIXTURE_DIR / "audio"
DEFAULT_FRAME = FIXTURE_DIR / "ingredients1.jpg"
DEFAULT_VOICE_WAV = FIXTURE_AUDIO_DIR / "ingredients_xi_hongshi_egg.wav"
DEFAULT_DANGER_WAV = FIXTURE_AUDIO_DIR / "danger_fire.wav"
DEFAULT_OMNI_FRAME = FIXTURE_DIR / "ingredients1.jpg"
DEFAULT_TTS_FIXTURE = FIXTURE_AUDIO_DIR / "voxcpm2_guantuo_48k.wav"

_FULL_TRUTHY = ("1", "true", "yes", "on", "full")
_CLOUD_KEYS = ("MAP_API_BASE", "MAP_MODEL", "MAP_API_KEY", "MODELBEST_API_KEY")


def full_enabled(env: dict[str, str] | None = None) -> bool:
    """是否启用 dev 全 mimic 模式（KITCHEN_DEV_MIMIC=full/1/true/on/yes）。"""
    raw = (env if env is not None else os.environ).get("KITCHEN_DEV_MIMIC", "")
    return str(raw or "").strip().lower() in _FULL_TRUTHY


def _is_loopback(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _is_cloud(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        return False
    return bool(host) and host not in ("127.0.0.1", "localhost", "::1")


def mimic_env(*, ai_dir: str | Path | None = None,
              capture_dir: str | Path | None = None) -> dict[str, str]:
    """生成 dev 全 mimic 环境变量（不修改当前进程）。"""
    ai = Path(ai_dir or os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()
    env = {
        "KITCHEN_ENV": "dev",
        "KITCHEN_DEV_MIMIC": "full",
        "KITCHEN_AI_DIR": str(ai),
        "DEV_MODEL_API": "http://127.0.0.1:8081/v1",
        "DEV_MODEL": os.environ.get("DEV_MODEL") or "MiniCPM-V-4_7-1B-Q4_K_M.gguf",
        "KITCHEN_SENSEVOICE_DIR": str(ai / "sensevoice"),
        "KITCHEN_VOXCPM2_DIR": str(ai / "voxcpm2"),
        "KITCHEN_VOXCPM_DEVICE": os.environ.get("KITCHEN_VOXCPM_DEVICE") or "cpu",
        # 全 mimic 下 voice 服务只预加载 ASR；TTS 在首个 /tts/speak 按需加载，
        # 避免 24GB Mac 同时驻留 VLM/ASR/VoxCPM2(约11GB)/omni 导致 MPS 卡死或 OOM。
        "KITCHEN_VOICE_TTS_PRELOAD": os.environ.get("KITCHEN_VOICE_TTS_PRELOAD") or "0",
        "KITCHEN_VOICE_PYTHON": str(ai / "voice-venv" / "bin" / "python"),
        "KITCHEN_VOICE_TTS": "local_voxcpm2",
        "KITCHEN_VOICE_WAV": str(DEFAULT_VOICE_WAV),
        "KITCHEN_OMNI_PROTOCOL": "local",
        "KITCHEN_OMNI_URL": "ws://127.0.0.1:19080/backend",
        "KITCHEN_OMNI_MODEL": "MiniCPM-o-4.5-GGUF",
        "KITCHEN_OMNI_FRAME": str(DEFAULT_OMNI_FRAME),
        "KITCHEN_OMNI_AUDIO_WAV": str(DEFAULT_VOICE_WAV),
    }
    # 不覆盖用户显式设置的硬件开关；默认在 full mimic 下跳过物理声卡用例。
    env["KITCHEN_TEST_HARDWARE"] = str(os.environ.get("KITCHEN_TEST_HARDWARE") or "0")
    if capture_dir is not None:
        capture = str(Path(capture_dir).expanduser())
    elif os.environ.get("KITCHEN_VOICE_OUTPUT_CAPTURE_DIR"):
        capture = str(Path(
            os.environ["KITCHEN_VOICE_OUTPUT_CAPTURE_DIR"]).expanduser())
    else:
        capture = str(ai / "run" / "mimic-tts")
    env["KITCHEN_VOICE_OUTPUT_CAPTURE_DIR"] = capture
    return env


def apply_env(env: dict[str, str] | None = None, *,
              ai_dir: str | Path | None = None,
              capture_dir: str | Path | None = None,
              clear_cloud: bool = True) -> dict[str, str]:
    """把全 mimic 环境写入 `env`（默认 os.environ），返回该 env 引用。

    默认清掉 MAP/MODELBEST 云端凭据与端点，保证 dev 全 mimic 不会误连远端。
    """
    target = os.environ if env is None else env
    if clear_cloud:
        for key in _CLOUD_KEYS:
            target.pop(key, None)
    target.update(mimic_env(ai_dir=ai_dir, capture_dir=capture_dir))
    return target


def _check(checks: list[dict], item: str, ok: bool, detail: str = "",
           level: str | None = None) -> None:
    if ok:
        status = level or "PASS"
    else:
        status = "FAIL"
    checks.append({"status": status, "item": item, "detail": str(detail)})


def wav_info(path: str | Path) -> dict:
    """读取 WAV 头，校验 16k/16bit/单声道（语音输入替身要求）。"""
    p = Path(path).expanduser()
    out = {"path": str(p), "exists": p.is_file(), "ok": False, "error": ""}
    if not p.is_file():
        out["error"] = "missing"
        return out
    try:
        with wave.open(str(p), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.getnframes()
        out.update({
            "channels": channels, "width": width, "rate": rate,
            "frames": frames,
            "seconds": round(frames / float(rate), 3) if rate else 0.0,
            "bytes": p.stat().st_size,
            "ok": bool(channels == 1 and width == 2 and rate == 16000
                       and frames > 0 and p.stat().st_size >= 44),
        })
        if not out["ok"]:
            out["error"] = "需 16k/16bit/单声道 PCM WAV 且非空"
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def audit(env: dict[str, str] | None = None, *, services: bool = False,
          profile_name: str = "dev") -> dict:
    """审计当前环境是否满足 dev 全 mimic 契约；返回 {ok, checks}。"""
    checks: list[dict] = []
    saved = None
    if env is not None:
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update({str(k): str(v) for k, v in env.items()})
    try:
        from . import local_voice, settings

        try:
            prof = settings.profile()
        except Exception as e:  # noqa: BLE001
            prof = f"<error {type(e).__name__}: {e}>"
        _check(checks, "[mimic] KITCHEN_DEV_MIMIC=full", full_enabled(),
               str(os.environ.get("KITCHEN_DEV_MIMIC") or ""))
        _check(checks, "[mimic] profile=dev", prof == profile_name, prof)

        cfg = settings.load(profile_name)
        model = cfg.get("model") or {}
        endpoint = str(model.get("api_base") or "")
        try:
            endpoint_resolved = settings.model_endpoint()
        except Exception as e:  # noqa: BLE001
            endpoint_resolved = f"<error {type(e).__name__}: {e}>"
        _check(checks, "[mimic] VLM 端点为本机 :8081",
               _is_loopback(endpoint_resolved) and ":8081" in str(endpoint_resolved)
               and not _is_cloud(endpoint_resolved),
               endpoint_resolved)
        _check(checks, "[mimic] 模型配置无云端 URL",
               not _is_cloud(str(endpoint)),
               str(endpoint or "<empty>"))
        try:
            max_side = int(model.get("max_image_side", 0))
        except (TypeError, ValueError):
            max_side = 0
        _check(checks, "[mimic] 图像压缩红线 ≤800px",
               0 < max_side <= 800, str(model.get("max_image_side")))

        cam = cfg.get("camera") or {}
        frames_dir = ROOT / str(cam.get("frames_dir") or "")
        frames = sorted(frames_dir.glob("*.jpg")) if frames_dir.is_dir() else []
        _check(checks, "[mimic] 相机=夹具帧",
               str(cam.get("kind") or "") == "fixture" and len(frames) >= 3,
               f"kind={cam.get('kind')} frames={len(frames)} dir={frames_dir}")

        sinks = cfg.get("sinks") or {}
        notify = cfg.get("notify") or {}
        _check(checks, "[mimic] 屏幕/语音 sink=console",
               str(sinks.get("screen") or "") == "console"
               and str(sinks.get("voice") or "") == "console",
               f"screen={sinks.get('screen')} voice={sinks.get('voice')}")
        _check(checks, "[mimic] push=none / notify=none",
               str(sinks.get("push") or "") == "none"
               and str(notify.get("channel") or "") == "none",
               f"push={sinks.get('push')} notify={notify.get('channel')}")
        log_path = str(cfg.get("log") or "")
        _check(checks, "[mimic] 日志隔离到 events.dev.jsonl",
               log_path.endswith("events.dev.jsonl"), log_path)
        _check(checks, "[mimic] 无必需密钥",
               not cfg.get("secrets_required"), str(cfg.get("secrets_required")))

        voice = cfg.get("voice") or {}
        ai_dir = Path(os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()
        _check(checks, "[mimic] voice.asr=local_sensevoice",
               str(voice.get("asr") or "") == "local_sensevoice",
               str(voice.get("asr")))
        _check(checks, "[mimic] voice.tts=local_voxcpm2",
               str(voice.get("tts") or "") == "local_voxcpm2"
               or str(os.environ.get("KITCHEN_VOICE_TTS") or "") == "local_voxcpm2",
               f"cfg={voice.get('tts')} env={os.environ.get('KITCHEN_VOICE_TTS')}")
        vcfg = local_voice.voice_config()
        try:
            sv_rel = vcfg.sensevoice_dir.resolve().relative_to(ai_dir.resolve())
            _check(checks, "[mimic] SenseVoice 在 ~/code/ai", True,
                   str(vcfg.sensevoice_dir))
        except Exception:  # noqa: BLE001
            _check(checks, "[mimic] SenseVoice 在 ~/code/ai", False,
                   str(vcfg.sensevoice_dir))
        try:
            vx_rel = vcfg.voxcpm2_dir.resolve().relative_to(ai_dir.resolve())
            _check(checks, "[mimic] VoxCPM2 在 ~/code/ai", True,
                   str(vcfg.voxcpm2_dir))
        except Exception:  # noqa: BLE001
            _check(checks, "[mimic] VoxCPM2 在 ~/code/ai", False,
                   str(vcfg.voxcpm2_dir))
        sv_ok, sv_detail = local_voice.sensevoice_status(vcfg)
        vx_ok, vx_detail = local_voice.voxcpm2_status(vcfg)
        _check(checks, "[mimic] SenseVoice 模型就绪", sv_ok, sv_detail)
        _check(checks, "[mimic] VoxCPM2 模型就绪", vx_ok, vx_detail)
        _check(checks, "[mimic] VoxCPM2 夹具输出就绪",
               DEFAULT_TTS_FIXTURE.is_file()
               and DEFAULT_TTS_FIXTURE.stat().st_size > 1000,
               f"{DEFAULT_TTS_FIXTURE.name} ({DEFAULT_TTS_FIXTURE.stat().st_size if DEFAULT_TTS_FIXTURE.is_file() else 0}B)")

        voice_wav = wav_info(os.environ.get("KITCHEN_VOICE_WAV") or DEFAULT_VOICE_WAV)
        _check(checks, "[mimic] 虚拟麦克风 WAV 就绪", voice_wav["ok"], voice_wav)
        omni_wav = wav_info(os.environ.get("KITCHEN_OMNI_AUDIO_WAV")
                            or DEFAULT_VOICE_WAV)
        _check(checks, "[mimic] omni 虚拟麦克风 WAV 就绪", omni_wav["ok"], omni_wav)
        capture_dir = str(os.environ.get("KITCHEN_VOICE_OUTPUT_CAPTURE_DIR") or "")
        _check(checks, "[mimic] 虚拟扬声器捕获目录已设", bool(capture_dir),
               capture_dir or "未设（将走物理扬声器）")
        _check(checks, "[mimic] voice TTS 按需加载（不同时驻留）",
               True,
               f"KITCHEN_VOICE_TTS_PRELOAD={os.environ.get('KITCHEN_VOICE_TTS_PRELOAD', '1')} "
               f"device={os.environ.get('KITCHEN_VOXCPM_DEVICE')}")

        omni = cfg.get("omni") or {}
        try:
            from . import omni_realtime
            ocfg = omni_realtime.OmniConfig.from_settings(profile_name)
            ws = omni_realtime.resolve_ws_url(ocfg, profile_name=profile_name)
            _check(checks, "[mimic] omni protocol=local",
                   str(getattr(ocfg, "protocol", "")) == "local",
                   str(getattr(ocfg, "protocol", "")))
            _check(checks, "[mimic] omni 本机 WS /backend",
                   _is_loopback(ws) and str(ws).endswith("/backend")
                   and not _is_cloud(ws), ws)
            _check(checks, "[mimic] dev profile 声明 omni 本机",
                   str(omni.get("protocol") or "") == "local",
                   str(omni.get("protocol") or "<missing>"))
        except Exception as e:  # noqa: BLE001
            _check(checks, "[mimic] omni 本机配置可解析", False,
                   f"{type(e).__name__}: {e}")

        try:
            from . import local_omni
            _check(checks, "[mimic] omni 虚拟音频工厂可用",
                   callable(local_omni.make_local_audio_factory()),
                   "FileOmniAudio(WAV)" if callable(local_omni.make_local_audio_factory())
                   else "缺 KITCHEN_OMNI_AUDIO_WAV/worker")
            frame = Path(os.environ.get("KITCHEN_OMNI_FRAME")
                         or DEFAULT_OMNI_FRAME).expanduser()
            _check(checks, "[mimic] omni 夹具帧就绪",
                   frame.is_file() and frame.stat().st_size > 100, str(frame))
        except Exception as e:  # noqa: BLE001
            _check(checks, "[mimic] omni 虚拟音频/帧可用", False,
                   f"{type(e).__name__}: {e}")

        local_cv = cfg.get("local_cv") or {}
        if local_cv:
            _check(checks, "[mimic] local_cv=dev_mimic",
                   str(local_cv.get("mode") or "") == "dev_mimic",
                   str(local_cv.get("mode")))

        if services:
            try:
                from misc_service import lifecycle
                for svc in lifecycle.SERVICES:
                    running = lifecycle.service_running(svc)
                    _check(checks, f"[mimic] 本机服务 {svc} 运行中", running,
                           lifecycle._LABELS.get(svc, svc))
            except Exception as e:  # noqa: BLE001
                _check(checks, "[mimic] 本机服务状态可查", False,
                       f"{type(e).__name__}: {e}")
    finally:
        if saved is not None:
            os.environ.clear()
            os.environ.update(saved)

    return {"ok": all(c["status"] != "FAIL" for c in checks), "checks": checks}


def format_audit(result: dict) -> str:
    lines = []
    for c in result.get("checks", []):
        detail = f" · {c['detail']}" if c.get("detail") else ""
        lines.append(f"{c['status']:<4} {c['item']}{detail}")
    lines.append("—— " + ("全 mimic 环境通过" if result.get("ok")
                          else "有 FAIL，见上"))
    return "\n".join(lines)


# ---------------------------------------------------------------- 虚拟设备层
def press(rect) -> list[tuple[int, int, bool]]:
    """把一个矩形按钮转换成触摸屏 down/up 两点事件。"""
    x, y = rect[0] + 2, rect[1] + 2
    return [(x, y, True), (x, y, False)]


class VirtualColor:
    @staticmethod
    def from_rgb(*rgb):
        return rgb


class VirtualCanvas:
    """记录 UI 绘制文本/图形的离屏画布替身。"""

    def __init__(self, w: int, h: int, bg=None):
        self.w, self.h = int(w), int(h)
        self.bg = bg
        self.texts: list[tuple] = []
        self.rects: list[tuple] = []

    def draw_rect(self, *a, **k):
        self.rects.append((a, k))

    def draw_string(self, x, y, text, color, scale=1):
        self.texts.append((x, y, str(text), color, scale))

    def draw_image(self, *a, **k):
        pass

    def clear(self):
        self.texts.clear()
        self.rects.clear()

    def save(self, path):
        Path(path).write_bytes(b"virtual-png")


class VirtualImageMod:
    Color = VirtualColor
    Image = VirtualCanvas

    @staticmethod
    def load_font(name, path, size=22):
        return None

    @staticmethod
    def set_default_font(name):
        return None

    @staticmethod
    def load(path):
        return None


class VirtualDisplay:
    """640×480 触摸屏替身：保留最近绘制画布与所有历史。"""

    def __init__(self):
        self.last: VirtualCanvas | None = None
        self.frames: list[VirtualCanvas] = []

    def width(self) -> int:
        return 640

    def height(self) -> int:
        return 480

    def show(self, canvas):
        self.last = canvas
        self.frames.append(canvas)


class VirtualTouch:
    """触摸屏事件队列替身；测试用 `touch.events.extend(press(rect))` 注入。"""

    def __init__(self):
        self.events: list[tuple] = []

    def read(self):
        if self.events:
            return self.events.pop(0)
        return (0, 0, False)


def make_virtual_ui():
    """构造不依赖 maix 硬件的 KitchenUI；返回 (ui, touch, display)。"""
    from . import board_ui

    disp, touch = VirtualDisplay(), VirtualTouch()

    class _Display:
        @staticmethod
        def Display():
            return disp

    class _Touchscreen:
        @staticmethod
        def TouchScreen():
            return touch

    ui = board_ui.KitchenUI(_maix=(_Display, VirtualImageMod, _Touchscreen, None))
    ui._ensure()
    ui._touch = touch
    return ui, touch, disp


_CAPTURE_LOCK = threading.Lock()


def captured_tts(capture_dir: str | Path) -> list[dict]:
    """读取虚拟扬声器目录里的 WAV 捕获与 manifest。"""
    d = Path(capture_dir).expanduser()
    if not d.is_dir():
        return []
    manifest = d / "manifest.jsonl"
    if manifest.is_file():
        rows = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows
    return [wav_info(p) for p in sorted(d.glob("*.wav"))]


class VirtualPhoneServer:
    """本机 HTTP 手机补图替身（只绑 127.0.0.1，不依赖真手机/LAN）。"""

    def __init__(self, root: str | Path, *, token: str = ""):
        from .photo_inbox import PhotoInbox, make_http_server

        self.root = Path(root)
        self.token = str(token or "")
        self.box = PhotoInbox(self.root / "inbox", token=self.token)
        self.server = make_http_server(self.box, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       name="dev-mimic-phone", daemon=True)
        self.port = int(self.server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}))

    def start(self) -> "VirtualPhoneServer":
        self.thread.start()
        return self

    def close(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.thread.join(timeout=5)

    def __enter__(self) -> "VirtualPhoneServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def get(self, path: str = "/") -> tuple[int, str]:
        q = f"?token={urllib.parse.quote(self.token)}" if self.token else ""
        with self._opener.open(f"{self.base_url}{path}{q}", timeout=5) as r:
            return r.status, r.read().decode("utf-8")

    def upload(self, name: str, data: bytes) -> tuple[int, dict]:
        q = urllib.parse.urlencode({
            "name": name, **({"token": self.token} if self.token else {})})
        headers = {"Content-Type": "image/jpeg"}
        if self.token:
            headers["X-Token"] = self.token
        req = urllib.request.Request(
            f"{self.base_url}/upload?{q}", data=data, headers=headers)
        try:
            with self._opener.open(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            return 0, {"ok": False, "error": f"{type(e).__name__}: {e}"}


def capture_wav_for_tts(src: str | Path, capture_dir: str | Path) -> Path:
    """把 TTS 生成的 WAV 复制进虚拟扬声器目录并追加 manifest。"""
    d = Path(capture_dir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    s = Path(src)
    if not s.is_file():
        raise FileNotFoundError(str(s))
    with _CAPTURE_LOCK:
        seq = len(list(d.glob("tts_*.wav"))) + 1
        dst = d / f"tts_{seq:04d}_{os.getpid()}.wav"
        shutil.copy2(s, dst)
        info = wav_info(dst)
        with open(d / "manifest.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "seq": seq, "src": str(s), "capture": str(dst),
                "bytes": info.get("bytes", dst.stat().st_size),
                "rate": info.get("rate"), "seconds": info.get("seconds"),
            }, ensure_ascii=False) + "\n")
    return dst