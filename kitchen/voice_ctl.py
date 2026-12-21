#!/usr/bin/env python3
"""dev 本机语音模型生命周期控制（SenseVoice ASR + VoxCPM2 TTS）。

只服务 Mac 本地 dev（KITCHEN_ENV=dev）；qa/prod 走板端 SenseVoice + MAP API。

子命令：
  prepare   检查/安装 venv 依赖、下载缺失模型、检查麦克风权限
  start     后台启动两个模型常驻服务并等待 ASR/TTS 均就绪
  stop      优雅停止服务与两个模型 worker
  restart   stop + start
  status    查看服务健康状态（JSON）
  env       输出 dev 本机语音环境变量（--shell 可 eval）
  mic       试录麦克风并输出 RMS（无权限时提示打开系统设置）
  logs      查看 service.log 尾部
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import local_voice as lv  # noqa: E402

DEFAULT_PORT = 8095
HOST = "127.0.0.1"
_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
VENV_PACKAGES = [
    "sherpa-onnx==2.0.4",
    "numpy",
    "scipy",
    "soundfile",
    "sounddevice==0.5.6",
    "huggingface_hub",
    "voxcpm==2.0.3",
    "torch==2.9.1",
    "torchaudio==2.9.1",
]
SENSEVOICE_REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
VOXCPM2_REPO = "openbmb/VoxCPM2"
IMPORT_CHECK = (
    "import numpy, scipy, soundfile, sounddevice, sherpa_onnx, "
    "huggingface_hub, torch, torchaudio, voxcpm"
)
MIC_HINT = (
    "打开 系统设置 → 隐私与安全性 → 麦克风，授权运行本脚本的终端/Python；"
    "临时无权限时可设置 KITCHEN_VOICE_WAV=/path/a.wav 用 WAV 测试"
)


def _ai_dir() -> Path:
    return Path(os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()


def _run_dir() -> Path:
    return _ai_dir() / "run"


def _state_file() -> Path:
    return _run_dir() / "voice-service.json"


def _pid_file() -> Path:
    return _run_dir() / "voice-service.pid"


def _log_dir() -> Path:
    return Path(os.environ.get("KITCHEN_VOICE_LOG_DIR") or (_ai_dir() / "voice-logs")).expanduser()


def _service_log() -> Path:
    return _log_dir() / "service.log"


def _port() -> int:
    try:
        return max(1, int(os.environ.get("KITCHEN_VOICE_PORT") or DEFAULT_PORT))
    except (TypeError, ValueError):
        return DEFAULT_PORT


def _ensure_dev_env() -> bool:
    raw = (os.environ.get("KITCHEN_ENV") or "dev").strip().lower()
    if raw not in ("", "dev"):
        print(f"misc_service/dev.sh voice 仅支持 dev 模式（当前 KITCHEN_ENV={raw}）；"
              "qa/prod 走板端 SenseVoice + MAP API，不启动 Mac 本机模型",
              file=sys.stderr)
        return False
    os.environ["KITCHEN_ENV"] = "dev"
    return True


def _tail(path: Path, chars: int = 1800) -> str:
    try:
        data = path.read_bytes()[-chars:]
        return data.decode("utf-8", "ignore").strip()
    except OSError:
        return ""


def _http_json(url: str, payload: dict | None = None, timeout: float = 2.0) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="GET" if payload is None else "POST")
    with _HTTP_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise RuntimeError("service returned non-object JSON")
    return obj


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # 已退出但尚未被父进程回收的 zombie 不算 alive（否则 stop 会误报失败）
    try:
        stat = subprocess.check_output(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stderr=subprocess.DEVNULL, text=True, timeout=2).strip()
        if stat.startswith("Z"):
            return False
    except Exception:  # noqa: BLE001
        pass
    return True


def _read_state() -> dict:
    try:
        obj = json.loads(_state_file().read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_state(state: dict) -> None:
    _run_dir().mkdir(parents=True, exist_ok=True)
    tmp = _state_file().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _state_file())
    _pid_file().write_text(str(state.get("pid", "")), encoding="utf-8")


def _clear_state() -> None:
    for p in (_state_file(), _pid_file()):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _state_pid() -> int:
    state = _read_state()
    pid = state.get("pid")
    if isinstance(pid, int) and pid > 0:
        return pid
    try:
        return int(_pid_file().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _state_url(state: dict | None = None) -> str:
    state = state if state is not None else _read_state()
    url = str(state.get("url") or "").strip().rstrip("/")
    if url:
        return url
    return f"http://{HOST}:{_port()}"


# ---------------------------------------------------------------- prepare
def _run_import_check(cfg: lv.VoiceConfig) -> tuple[bool, str]:
    if not cfg.python.exists():
        return False, f"python 不存在：{cfg.python}"
    r = subprocess.run([str(cfg.python), "-c", IMPORT_CHECK],
                       capture_output=True, text=True, timeout=120)
    if r.returncode == 0:
        return True, "ok"
    err = (r.stderr or r.stdout or "").strip().splitlines()
    return False, err[-1] if err else f"rc={r.returncode}"


def _install_packages(cfg: lv.VoiceConfig) -> None:
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", str(cfg.python), *VENV_PACKAGES]
    else:
        cmd = [str(cfg.python), "-m", "pip", "install", "--upgrade", *VENV_PACKAGES]
    print("[prepare] 安装语音依赖：" + " ".join(cmd), flush=True)
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"依赖安装失败 rc={r.returncode}")


def _ensure_venv(cfg: lv.VoiceConfig) -> None:
    venv_dir = cfg.python.parent.parent
    if not cfg.python.exists():
        print(f"[prepare] 创建 Python 3.12 venv：{venv_dir}", flush=True)
        venv_dir.mkdir(parents=True, exist_ok=True)
        uv = shutil.which("uv")
        if uv:
            subprocess.run([uv, "venv", "--python", "3.12", str(venv_dir)], check=True)
        else:
            py = shutil.which("python3.12") or shutil.which("python3")
            if not py:
                raise RuntimeError("找不到 python3.12，且未安装 uv")
            subprocess.run([py, "-m", "venv", str(venv_dir)], check=True)
    ok, detail = _run_import_check(cfg)
    if not ok:
        print(f"[prepare] 依赖不完整（{detail}），开始安装 …", flush=True)
        _install_packages(cfg)
        ok, detail = _run_import_check(cfg)
        if not ok:
            raise RuntimeError(f"依赖安装后仍无法导入：{detail}")
    print(f"[prepare] venv 依赖 OK：{cfg.python}", flush=True)


def _snapshot_download(cfg: lv.VoiceConfig, repo_id: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    code = (
        "from huggingface_hub import snapshot_download\n"
        f"snapshot_download(repo_id={repo_id!r}, local_dir={str(dest)!r})\n"
    )
    print(f"[prepare] 下载 {repo_id} → {dest}（已有文件会复用）", flush=True)
    r = subprocess.run([str(cfg.python), "-c", code])
    if r.returncode != 0:
        raise RuntimeError(f"下载 {repo_id} 失败 rc={r.returncode}")


def _ensure_models(cfg: lv.VoiceConfig) -> None:
    cfg.sensevoice_dir.mkdir(parents=True, exist_ok=True)
    cfg.voxcpm2_dir.mkdir(parents=True, exist_ok=True)
    need_sv = not ((cfg.sensevoice_dir / "model.int8.onnx").exists()
                   or (cfg.sensevoice_dir / "model.onnx").exists())
    if need_sv or not (cfg.sensevoice_dir / "tokens.txt").exists():
        _snapshot_download(cfg, SENSEVOICE_REPO, cfg.sensevoice_dir)
    need_vx = any(not (cfg.voxcpm2_dir / name).exists() for name in
                  ("model.safetensors", "audiovae.pth", "tokenizer.json"))
    if need_vx:
        _snapshot_download(cfg, VOXCPM2_REPO, cfg.voxcpm2_dir)
    asr_ok, asr_detail = lv.sensevoice_status(cfg)
    tts_ok, tts_detail = lv.voxcpm2_status(cfg)
    if not asr_ok:
        raise RuntimeError(f"SenseVoice 未就绪：{asr_detail}")
    if not tts_ok:
        raise RuntimeError(f"VoxCPM2 未就绪：{tts_detail}")
    print(f"[prepare] SenseVoice OK：{cfg.sensevoice_dir}", flush=True)
    print(f"[prepare] VoxCPM2 OK：{cfg.voxcpm2_dir}", flush=True)


def _probe_microphone(cfg: lv.VoiceConfig, seconds: float = 0.3) -> tuple[bool, str]:
    code = (
        "import numpy as np, sounddevice as sd\n"
        f"a = sd.rec(int({float(seconds)!r}*16000), samplerate=16000, channels=1, dtype='int16')\n"
        "sd.wait()\n"
        "x = np.asarray(a, dtype=np.float64)\n"
        "print(f'{float(np.sqrt(np.mean(x*x))):.4f}')\n"
    )
    try:
        r = subprocess.run([str(cfg.python), "-c", code],
                           capture_output=True, text=True, timeout=20)
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
    if r.returncode == 0:
        line = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else "0"
        return True, line
    err = (r.stderr or r.stdout or "").strip().splitlines()
    return False, err[-1] if err else f"rc={r.returncode}"


def _open_mic_settings() -> None:
    try:
        subprocess.run(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"],
            timeout=10)
        print("[mic] 已打开：系统设置 → 隐私与安全性 → 麦克风（请授权终端/Python）", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[mic] 无法打开系统设置：{type(e).__name__}: {e}", file=sys.stderr)


def cmd_prepare(args) -> int:
    cfg = lv.voice_config()
    print(f"[prepare] KITCHEN_ENV=dev  models={_ai_dir()}", flush=True)
    try:
        _ensure_venv(cfg)
        _ensure_models(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"[prepare] 失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    ok, detail = _probe_microphone(cfg)
    if ok:
        print(f"[prepare] 麦克风 OK（rms={detail}）", flush=True)
    else:
        print(f"[prepare] 麦克风不可用：{detail}\n  {MIC_HINT}", file=sys.stderr)
        if args.open_mic_settings:
            _open_mic_settings()
    print("[prepare] READY", flush=True)
    return 0


# ---------------------------------------------------------------- lifecycle
def _wait_health(url: str, proc: subprocess.Popen | None,
                 timeout: float) -> tuple[bool, dict, str]:
    """等待 /health ok=True；返回 (ok, health, progress_note)。"""
    deadline = time.monotonic() + max(5.0, float(timeout))
    last_sig = None
    last_health: dict = {}
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, last_health, f"服务进程提前退出 rc={proc.returncode}"
        try:
            health = _http_json(f"{url}/health", timeout=1.0)
            last_health = health
            if health.get("ok"):
                return True, health, ""
            if health.get("accepting"):
                # ASR 已就绪、TTS 还在后台加载：服务可立即使用，start 不再干等 TTS
                return True, health, ""
            for kind in ("asr", "tts"):
                info = health.get(kind) or {}
                if info.get("state") == "error":
                    return False, health, f"{kind} 加载失败：{info.get('error')}"
            sig = (health.get("asr", {}).get("state"), health.get("tts", {}).get("state"))
            if sig != last_sig:
                print(f"[start] 加载中 asr={sig[0]} tts={sig[1]}", flush=True)
                last_sig = sig
        except Exception as e:  # noqa: BLE001 — 端口尚未监听/服务启动中
            last_note = f"{type(e).__name__}: {e}"
            _ = last_note
        time.sleep(0.5)
    return False, last_health, f"等待模型就绪超时（{timeout:.0f}s）"


def _wait_dead(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, float(seconds))
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not _pid_alive(pid)


def _signal_stop(pid: int, pgid: int | None = None, *, wait: float = 8.0) -> None:
    if not _pid_alive(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    if _wait_dead(pid, wait):
        return
    try:
        if pgid and pgid > 0:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if _wait_dead(pid, 3.0):
        return
    try:
        if pgid and pgid > 0:
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    _wait_dead(pid, 2.0)


def cmd_start(_args) -> int:
    cfg = lv.voice_config()
    asr_ok, asr_detail = lv.sensevoice_status(cfg)
    tts_ok, tts_detail = lv.voxcpm2_status(cfg)
    if not (asr_ok and tts_ok):
        print(f"[start] 模型未就绪：ASR={asr_detail}；TTS={tts_detail}\n"
              "  请先运行：misc_service/dev.sh voice prepare", file=sys.stderr)
        return 1

    state = _read_state()
    old_pid = _state_pid()
    if old_pid and _pid_alive(old_pid):
        url = _state_url(state)
        try:
            health = _http_json(f"{url}/health", timeout=2.0)
            if health.get("ok") or health.get("accepting"):
                print(f"[start] 已在运行 pid={old_pid} url={url}", flush=True)
                return 0
            print(f"[start] 进程已存在 pid={old_pid}，等待就绪 …", flush=True)
        except Exception:
            # 有 pid 但 health 不通：可能是启动中，先短等；仍不通则要求 restart
            print(f"[start] 进程已存在 pid={old_pid}，但 /health 暂不可达，等待 …", flush=True)
        ok, health, note = _wait_health(url, None, 30.0)
        if ok:
            print(f"[start] 已在运行 pid={old_pid} url={url}", flush=True)
            return 0
        print(f"[start] 已有进程未就绪：{note}；可先运行 misc_service/dev.sh voice restart",
              file=sys.stderr)
        return 1
    if old_pid or state:
        _clear_state()

    port = _port()
    url = f"http://{HOST}:{port}"
    _run_dir().mkdir(parents=True, exist_ok=True)
    _log_dir().mkdir(parents=True, exist_ok=True)
    log_path = _service_log()
    env = os.environ.copy()
    env["KITCHEN_ENV"] = "dev"
    env["KITCHEN_VOICE_PORT"] = str(port)
    env["KITCHEN_VOICE_LOG_DIR"] = str(_log_dir())
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [sys.executable, "-u", "-m", "kitchen.voice_service",
           "serve", "--host", HOST, "--port", str(port)]
    timeout = float(os.environ.get("KITCHEN_VOICE_START_TIMEOUT", "300"))
    try:
        log_fh = open(log_path, "ab")
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
            stdout=log_fh, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
        log_fh.close()
    except Exception as e:  # noqa: BLE001
        print(f"[start] 启动服务失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    state = {
        "pid": proc.pid,
        "pgid": proc.pid,
        "host": HOST,
        "port": port,
        "url": url,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cwd": str(ROOT),
        "log": str(log_path),
    }
    _write_state(state)
    ok, health, note = _wait_health(url, proc, timeout)
    if not ok:
        print(f"[start] 失败：{note}", file=sys.stderr)
        tail = _tail(log_path)
        if tail:
            print(f"[start] service.log 尾部：\n{tail}", file=sys.stderr)
        _signal_stop(proc.pid, proc.pid, wait=3.0)
        _clear_state()
        return 1
    asr = health.get("asr", {})
    tts = health.get("tts", {})
    if health.get("ok"):
        print(f"[start] 就绪 pid={proc.pid} url={url} "
              f"(ASR load={asr.get('load_sec')}s pid={asr.get('pid')}; "
              f"TTS load={tts.get('load_sec')}s pid={tts.get('pid')})", flush=True)
    else:
        print(f"[start] 就绪 pid={proc.pid} url={url} "
              f"(ASR load={asr.get('load_sec')}s pid={asr.get('pid')}; "
              f"TTS {tts.get('state', 'loading')} 后台加载中)", flush=True)
    return 0


def cmd_stop(_args) -> int:
    state = _read_state()
    pid = _state_pid()
    pgid = state.get("pgid") if isinstance(state.get("pgid"), int) else pid
    if not pid or not _pid_alive(pid):
        # 服务主进程可能已退出但同组 worker 仍在：按 state 里的 pgid 清理
        if pgid and pgid > 0 and pgid != os.getpgrp():
            try:
                os.killpg(pgid, signal.SIGTERM)
                time.sleep(0.2)
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        _clear_state()
        print("[stop] 未运行", flush=True)
        return 0
    print(f"[stop] 停止 pid={pid} …", flush=True)
    # 先发 HTTP /shutdown 优雅退出（不依赖 SIGTERM；某些运行环境会屏蔽 SIGTERM）
    try:
        _http_json(f"{_state_url(state)}/shutdown", {}, timeout=2.0)
        _wait_dead(pid, 8.0)
    except Exception:
        pass
    if _pid_alive(pid):
        _signal_stop(pid, pgid, wait=3.0)
    # 清理可能残留的同组 worker（服务自己会 close_local_voice；这里兜底）
    if pgid and pgid > 0 and pgid != os.getpgrp():
        try:
            os.killpg(pgid, 0)
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    _clear_state()
    if not _wait_dead(pid, 2.0):
        print(f"[stop] 无法停止 pid={pid}", file=sys.stderr)
        return 1
    print("[stop] 已停止", flush=True)
    return 0


def cmd_restart(args) -> int:
    cmd_stop(args)
    return cmd_start(args)


def cmd_status(_args) -> int:
    state = _read_state()
    pid = _state_pid()
    if not pid or not _pid_alive(pid):
        if state:
            _clear_state()
        print(json.dumps({
            "running": False,
            "url": _state_url(state),
            "state_file": str(_state_file()),
            "service_log": str(_service_log()),
        }, ensure_ascii=False, indent=2))
        return 1
    url = _state_url(state)
    try:
        health = _http_json(f"{url}/health", timeout=2.0)
        out = {"running": True, "pid": pid, "url": url, "health": health}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if (health.get("ok") or health.get("accepting")) else 1
    except Exception as e:  # noqa: BLE001
        print(json.dumps({
            "running": True, "pid": pid, "url": url,
            "error": f"{type(e).__name__}: {e}",
        }, ensure_ascii=False, indent=2))
        return 1


def cmd_env(args) -> int:
    cfg = lv.voice_config()
    state = _read_state()
    url = _state_url(state)
    env_map = {
        "KITCHEN_ENV": "dev",
        "KITCHEN_VOICE_PYTHON": str(cfg.python),
        "KITCHEN_SENSEVOICE_DIR": str(cfg.sensevoice_dir),
        "KITCHEN_VOXCPM2_DIR": str(cfg.voxcpm2_dir),
        "KITCHEN_VOXCPM_TIMESTEPS": str(cfg.timesteps),
        "KITCHEN_VOXCPM_DEVICE": cfg.device,
        "KITCHEN_VOXCPM_TIMEOUT": os.environ.get("KITCHEN_VOXCPM_TIMEOUT", "300"),
        "KITCHEN_VOICE_LOG_DIR": str(_log_dir()),
        "KITCHEN_VOICE_PORT": str(_port()),
        "KITCHEN_VOICE_SERVICE_URL": url,
    }
    if args.json:
        print(json.dumps({
            "env": env_map,
            "running": bool(_state_pid() and _pid_alive(_state_pid())),
            "pid": _state_pid(),
            "state_file": str(_state_file()),
        }, ensure_ascii=False, indent=2))
        return 0
    for k, v in env_map.items():
        if args.shell:
            print(f"export {k}={shlex.quote(v)}")
        else:
            print(f"{k}={v}")
    return 0


def cmd_mic(args) -> int:
    cfg = lv.voice_config()
    ok, detail = _probe_microphone(cfg, seconds=args.seconds)
    if ok:
        print(f"麦克风 OK：{detail}（rms）", flush=True)
        return 0
    print(f"麦克风不可用：{detail}\n{MIC_HINT}", file=sys.stderr)
    if args.open_settings:
        _open_mic_settings()
    return 1


def cmd_logs(args) -> int:
    path = _service_log()
    try:
        data = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        print(f"无日志：{path}", file=sys.stderr)
        return 1
    lines = data[-max(1, int(args.lines)):]
    print(f"== {path} (tail {len(lines)}) ==")
    print("\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="dev 本机语音模型生命周期（SenseVoice + VoxCPM2）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="准备 venv/模型/检查麦克风")
    p.add_argument("--open-mic-settings", action="store_true",
                   help="麦克风不可用时打开系统设置麦克风权限页")
    p.set_defaults(func=cmd_prepare)
    p = sub.add_parser("start", help="后台启动并预加载两个模型")
    p.set_defaults(func=cmd_start)
    p = sub.add_parser("stop", help="停止常驻服务与两个模型")
    p.set_defaults(func=cmd_stop)
    p = sub.add_parser("restart", help="重启常驻服务")
    p.set_defaults(func=cmd_restart)
    p = sub.add_parser("status", help="查看服务健康状态（JSON）")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("env", help="输出 dev 本机语音环境变量")
    p.add_argument("--shell", action="store_true", help="输出 export 语句，可 eval")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_env)
    p = sub.add_parser("mic", help="试录麦克风")
    p.add_argument("--seconds", type=float, default=0.3)
    p.add_argument("--open-settings", action="store_true")
    p.set_defaults(func=cmd_mic)
    p = sub.add_parser("logs", help="查看 service.log")
    p.add_argument("-n", "--lines", type=int, default=80)
    p.set_defaults(func=cmd_logs)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not _ensure_dev_env():
        return 2
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())