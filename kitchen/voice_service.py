#!/usr/bin/env python3
"""dev 本机语音模型常驻服务：SenseVoice(ASR) + VoxCPM2(TTS)。

只服务 Mac 本地 dev（KITCHEN_ENV=dev）；qa/prod 走板端 SenseVoice + MAP API，
不会被该服务接管。

HTTP 仅绑定 127.0.0.1：
  GET  /health                    服务 + 两个 worker 状态
  POST /asr/transcribe_wav        {"wav": "/path/a.wav"}
  POST /asr/transcribe_pcm        {"pcm16_b64": "...", "sample_rate": 16000}
  POST /asr/record                {"seconds": 4.0}
  POST /tts/speak                 {"text": "...", "out_wav": "/path/a.wav", "timesteps": 4}
  POST /shutdown                  优雅停止

常驻进程启动后默认预加载两个 worker，避免每次调用重复加载 VoxCPM2（首载约 20–30s）。
dev 全 mimic（KITCHEN_VOICE_TTS_PRELOAD=0）时只预加载 ASR；TTS 在首个 /tts/speak
请求到达时按需加载，避免 24GB Mac 同时驻留 VLM/ASR/TTS/omni 被挤爆。
生命周期由 misc_service/dev.sh voice（或兼容入口 scripts/voice_dev.sh）管理。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import local_voice as lv
from . import settings

SERVICE_NAME = "kitchen-voice-service"
MAX_BODY_BYTES = 32 * 1024 * 1024


class VoiceServiceState:
    """线程安全的服务状态，供 /health 与控制脚本查询。"""

    def __init__(self, cfg: lv.VoiceConfig, *, host: str = "127.0.0.1", port: int = 0):
        self.cfg = cfg
        self.host = host
        self.port = int(port)
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._workers = {
            "asr": {"state": "pending", "ready": False, "pid": None,
                    "error": "", "detail": ""},
            "tts": {"state": "pending", "ready": False, "pid": None,
                    "error": "", "detail": ""},
        }

    def set_worker(self, kind: str, **fields) -> None:
        with self._lock:
            self._workers[kind].update(fields)

    def worker(self, kind: str) -> dict:
        with self._lock:
            return dict(self._workers[kind])

    def health(self) -> dict:
        asr = self.worker("asr")
        tts = self.worker("tts")
        # ok：两个模型都 ready（历史口径）；accepting：ASR 已就绪且无模型报错，
        # 服务可立即对外接单（TTS 仍在后台加载时 TTS 请求会等待 worker 就绪）。
        no_error = (asr.get("state") != "error" and tts.get("state") != "error")
        return {
            "ok": bool(asr.get("ready") and tts.get("ready")),
            "accepting": bool(asr.get("ready") and no_error),
            "service": SERVICE_NAME,
            "pid": os.getpid(),
            "profile": settings.profile(),
            "host": self.host,
            "port": self.port,
            "uptime": round(time.time() - self.started_at, 2),
            "asr": asr,
            "tts": tts,
            "config": {
                "tts_preload": tts_preload_enabled(),
                "python": str(self.cfg.python),
                "sensevoice_dir": str(self.cfg.sensevoice_dir),
                "voxcpm2_dir": str(self.cfg.voxcpm2_dir),
                "timesteps": self.cfg.timesteps,
                "device": self.cfg.device,
            },
        }


def tts_preload_enabled() -> bool:
    """是否在服务启动时预加载 TTS（KITCHEN_VOICE_TTS_PRELOAD=0 时按需懒加载）。"""
    raw = str(os.environ.get("KITCHEN_VOICE_TTS_PRELOAD", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off", "lazy")


def _preload_workers(state: VoiceServiceState, *, include_tts: bool = True) -> None:
    """启动时预加载 worker；状态写入 state 供 health 查询。"""
    kinds = ("asr", "tts") if include_tts else ("asr",)
    if not include_tts:
        state.set_worker("tts", state="lazy", ready=False, error="",
                         detail="KITCHEN_VOICE_TTS_PRELOAD=0：首个 /tts/speak 按需加载")
    for kind in kinds:
        state.set_worker(kind, state="loading", ready=False, error="")
        t0 = time.time()
        print(f"[voice-service] loading {kind} …", flush=True)
        try:
            worker = lv._get_worker(kind, state.cfg)
            worker.start(timeout=300.0 if kind == "tts" else 90.0)
            proc = getattr(worker, "_proc", None)
            pid = getattr(proc, "pid", None)
            detail = str(getattr(worker, "_log_path", lambda: "")())
            state.set_worker(
                kind, state="ready", ready=True, pid=pid, error="",
                detail=detail, load_sec=round(time.time() - t0, 2))
            print(f"[voice-service] {kind} ready in {time.time() - t0:.2f}s"
                  + (f" pid={pid}" if pid else ""), flush=True)
        except Exception as e:  # noqa: BLE001 — 单个模型失败也要让 /health 可读
            state.set_worker(
                kind, state="error", ready=False, error=f"{type(e).__name__}: {e}")
            print(f"[voice-service] {kind} 加载失败：{type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)


class _Handler(BaseHTTPRequestHandler):
    server_version = "KitchenVoice/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> VoiceServiceState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        try:
            print(f"[voice-service] {time.strftime('%H:%M:%S')} {fmt % args}",
                  flush=True)
        except Exception:  # noqa: BLE001
            pass

    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as e:
            raise ValueError("invalid Content-Length") from e
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"invalid JSON: {e}") from e
        if not isinstance(obj, dict):
            raise ValueError("JSON body must be an object")
        return obj

    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/healthz"):
            self._send_json(200, self.state.health())
            return
        if path == "/":
            self._send_json(200, {
                "service": SERVICE_NAME,
                "ok": True,
                "endpoints": ["/health", "/asr/transcribe_wav",
                              "/asr/transcribe_pcm", "/asr/record",
                              "/tts/speak", "/shutdown"],
            })
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_json()
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
            return
        cfg = self.state.cfg
        try:
            if path == "/asr/transcribe_wav":
                wav = str(body.get("wav") or "").strip()
                if not wav:
                    raise ValueError("wav required")
                text = lv.asr_transcribe_wav(
                    wav, cfg=cfg, timeout=float(body.get("timeout") or 60.0))
                self._send_json(200, {"ok": True, "text": text})
            elif path == "/asr/transcribe_pcm":
                pcm = base64.b64decode(str(body.get("pcm16_b64") or ""))
                sr = int(body.get("sample_rate") or 16000)
                text = lv.asr_transcribe_pcm(
                    pcm, cfg=cfg, sample_rate=sr,
                    timeout=float(body.get("timeout") or 60.0))
                self._send_json(200, {"ok": True, "text": text})
            elif path == "/asr/record":
                seconds = float(body.get("seconds") or 4.0)
                rec_kwargs = {"cfg": cfg, "timeout": body.get("timeout")}
                device = body.get("device")
                if device not in (None, ""):
                    rec_kwargs["device"] = device
                pcm = lv.asr_record_pcm(seconds, **rec_kwargs)
                self._send_json(200, {
                    "ok": True,
                    "pcm16_b64": base64.b64encode(pcm).decode("ascii"),
                    "sample_rate": 16000,
                })
            elif path == "/tts/speak":
                text = str(body.get("text") or "").strip()
                out = str(body.get("out_wav") or "").strip()
                if not text or not out:
                    raise ValueError("text and out_wav required")
                timesteps = body.get("timesteps")
                wav = lv.synthesize_speech_local(
                    text, out, timesteps=int(timesteps) if timesteps else None,
                    timeout=body.get("timeout"), cfg=cfg)
                self._send_json(200, {
                    "ok": True, "wav": wav,
                    "bytes": os.path.getsize(wav) if os.path.exists(wav) else 0,
                })
            elif path == "/shutdown":
                self._send_json(200, {"ok": True, "stopping": True})
                threading.Thread(target=self.server.shutdown,
                                 name="voice-shutdown", daemon=True).start()
            else:
                self._send_json(404, {"ok": False, "error": "not found"})
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001 — 错误返回 JSON，不崩服务
            traceback.print_exc()
            self._send_json(500, {
                "ok": False, "error": f"{type(e).__name__}: {e}"})


class VoiceHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, state: VoiceServiceState):
        super().__init__(addr, handler)
        self.state = state


def create_server(host: str = "127.0.0.1", port: int = 8095, *,
                  cfg: lv.VoiceConfig | None = None) -> VoiceHTTPServer:
    cfg = cfg or lv.voice_config()
    state = VoiceServiceState(cfg, host=host, port=port)
    httpd = VoiceHTTPServer((host, port), _Handler, state)
    state.port = int(httpd.server_address[1])
    return httpd


def serve(host: str = "127.0.0.1", port: int = 8095, *, preload: bool = True) -> int:
    if settings.profile() != "dev":
        print(f"[voice-service] 拒绝启动：本机语音服务只服务 dev（当前 profile={settings.profile()}）；"
              "qa/prod 走板端 SenseVoice + MAP API", file=sys.stderr)
        return 2
    os.environ["KITCHEN_VOICE_IN_SERVICE"] = "1"
    cfg = lv.voice_config()
    asr_ok, asr_detail = lv.sensevoice_status(cfg)
    tts_ok, tts_detail = lv.voxcpm2_status(cfg)
    if not (asr_ok and tts_ok):
        print(f"[voice-service] 模型未就绪：ASR={asr_detail}；TTS={tts_detail}", file=sys.stderr)
        return 1
    httpd = create_server(host, port, cfg=cfg)
    state: VoiceServiceState = httpd.state  # type: ignore[assignment]
    print(f"[voice-service] listening http://{host}:{state.port} pid={os.getpid()} "
          f"timesteps={cfg.timesteps} device={cfg.device}", flush=True)
    if preload:
        threading.Thread(target=_preload_workers, args=(state,),
                         kwargs={"include_tts": tts_preload_enabled()},
                         name="voice-preload", daemon=True).start()

    stopping = threading.Event()

    def _handle_stop(signum, _frame) -> None:
        if stopping.is_set():
            return
        stopping.set()
        print(f"[voice-service] signal {signum} received, stopping …", flush=True)
        threading.Thread(target=httpd.shutdown, name="voice-stop", daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        httpd.server_close()
        lv.close_local_voice()
        print("[voice-service] stopped", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dev 本机语音模型常驻服务（SenseVoice + VoxCPM2）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve", help="前台运行（由 scripts/voice_dev.sh start 后台拉起）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(os.environ.get("KITCHEN_VOICE_PORT", "8095")))
    p.add_argument("--no-preload", action="store_true",
                   help="不预加载模型（仅调试；默认启动即加载 ASR/TTS）")
    args = ap.parse_args(argv)
    if args.cmd == "serve":
        return serve(args.host, args.port, preload=not args.no_preload)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())