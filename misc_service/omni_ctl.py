#!/usr/bin/env python3
"""dev 本机 MiniCPM-o 4.5 全模态模型生命周期控制（llama.cpp-omni）。

只服务 Mac 本地 dev（KITCHEN_ENV=dev）；qa/prod 走板端 / 官方 MAP 实时链路，
本脚本拒绝在 qa/prod 下启动或输出环境。

目录（默认）：
  ~/code/ai/minicpm-o-4.5/      # MiniCPM-o 4.5 GGUF 全套权重
  ~/code/ai/llama.cpp-omni/     # llama.cpp-omni 引擎（build/bin/llama-omni-server）
  ~/code/ai/omni-logs/          # server.log + output/
  ~/code/ai/run/omni-service.json / omni-service.pid

子命令：
  prepare   检查/补齐 GGUF 权重与 llama-omni-server 引擎（--check 只检查不下载/编译）
  start     后台启动 llama-omni-server（127.0.0.1，默认 :19080）并等待 /health
  stop      停止服务与进程组
  restart   stop + start
  status    查看运行状态（JSON）
  env       输出 dev 本机 omni 环境变量（--shell 可 eval / --json）
  smoke     调用 /v1/stream/omni_init 验证整套权重可加载（会占用模型内存）
  logs      查看 server.log 尾部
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

DEFAULT_PORT = 19080
HOST = "127.0.0.1"
REPO_ID = "OpenBMB/MiniCPM-o-4_5-gguf"
MODELSCOPE_BASE = "https://modelscope.cn/models"
LLAMA_OMNI_REPO = "https://github.com/tc-mb/llama.cpp-omni.git"
# (相对路径, 最小字节数)：防止把半截下载当成模型就绪。
MODEL_FILES: tuple[tuple[str, int], ...] = (
    ("MiniCPM-o-4_5-Q4_K_M.gguf", 4_000_000_000),
    ("audio/MiniCPM-o-4_5-audio-F16.gguf", 500_000_000),
    ("vision/MiniCPM-o-4_5-vision-F16.gguf", 900_000_000),
    ("tts/MiniCPM-o-4_5-tts-F16.gguf", 900_000_000),
    ("tts/MiniCPM-o-4_5-projector-F16.gguf", 5_000_000),
    ("token2wav-gguf/encoder.gguf", 100_000_000),
    ("token2wav-gguf/flow_extra.gguf", 5_000_000),
    ("token2wav-gguf/flow_matching.gguf", 350_000_000),
    ("token2wav-gguf/hifigan2.gguf", 50_000_000),
    ("token2wav-gguf/prompt_cache.gguf", 150_000_000),
)
_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ai_dir() -> Path:
    return Path(os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()


def _omni_dir() -> Path:
    return Path(os.environ.get("KITCHEN_OMNI_DIR") or (_ai_dir() / "minicpm-o-4.5")).expanduser()


def _llama_root() -> Path:
    return Path(os.environ.get("KITCHEN_LLAMA_OMNI_DIR") or (_ai_dir() / "llama.cpp-omni")).expanduser()


def _server_bin() -> Path:
    override = os.environ.get("KITCHEN_OMNI_SERVER_BIN")
    if override:
        return Path(override).expanduser()
    return _llama_root() / "build" / "bin" / "llama-omni-server"


def _model_path() -> Path:
    return _omni_dir() / "MiniCPM-o-4_5-Q4_K_M.gguf"


def _run_dir() -> Path:
    return _ai_dir() / "run"


def _state_file() -> Path:
    return _run_dir() / "omni-service.json"


def _pid_file() -> Path:
    return _run_dir() / "omni-service.pid"


def _log_dir() -> Path:
    return Path(os.environ.get("KITCHEN_OMNI_LOG_DIR") or (_ai_dir() / "omni-logs")).expanduser()


def _service_log() -> Path:
    return _log_dir() / "server.log"


def _output_dir() -> Path:
    return _log_dir() / "output"


def _port() -> int:
    try:
        return max(1, int(os.environ.get("KITCHEN_OMNI_PORT") or DEFAULT_PORT))
    except (TypeError, ValueError):
        return DEFAULT_PORT


def _ensure_dev_env() -> bool:
    raw = (os.environ.get("KITCHEN_ENV") or "dev").strip().lower()
    if raw not in ("", "dev"):
        print(f"misc_service/dev.sh omni 仅支持 dev 模式（当前 KITCHEN_ENV={raw}）；"
              "qa/prod 走板端 / 官方 MAP 实时链路，不启动 Mac 本机 MiniCPM-o",
              file=sys.stderr)
        return False
    os.environ["KITCHEN_ENV"] = "dev"
    return True


def _tail(path: Path, chars: int = 1800) -> str:
    try:
        return path.read_bytes()[-chars:].decode("utf-8", "ignore").strip()
    except OSError:
        return ""


def _http_json(url: str, payload: dict | None = None, timeout: float = 2.0) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=data, headers=headers,
        method="GET" if payload is None else "POST")
    with _HTTP_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise RuntimeError("service returned non-object JSON")
    return obj


def _normalize_health(obj: dict) -> dict:
    out = dict(obj)
    if "ok" not in out:
        out["ok"] = out.get("status") in ("ok", "healthy")
    return out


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
def _missing_models(omni_dir: Path) -> list[str]:
    missing: list[str] = []
    for rel, min_bytes in MODEL_FILES:
        p = omni_dir / rel
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        if size < min_bytes:
            missing.append(rel)
    return missing


def _download_models(omni_dir: Path, missing: list[str]) -> None:
    curl = shutil.which("curl")
    if not curl:
        raise RuntimeError("缺少 curl，无法下载 MiniCPM-o 权重")
    base = os.environ.get(
        "KITCHEN_OMNI_DOWNLOAD_BASE",
        f"{MODELSCOPE_BASE}/{REPO_ID}/resolve/master")
    for rel in missing:
        dest = omni_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"{base.rstrip('/')}/{rel}"
        print(f"[prepare] 下载 {rel} → {dest}", flush=True)
        r = subprocess.run([curl, "-fL", "--retry", "3", "-C", "-", "-o", str(dest), url])
        if r.returncode != 0:
            raise RuntimeError(f"下载 {rel} 失败 rc={r.returncode}")


def _patch_llamacpp_omni(llama_root: Path) -> None:
    """master 在 macOS/ENABLE_COREML=OFF 下有两处未条件编译的 CoreML 引用。

    只修改本机 ~/code/ai/llama.cpp-omni 副本；带幂等判断，已修补则跳过。
    """
    ios = llama_root / "tools" / "omni" / "omni-ios.cpp"
    if ios.exists():
        s = ios.read_text(encoding="utf-8")
        a = "int32_t omni_ios_probe_dit(const char * modelc_path, int32_t iters) {"
        b = "int32_t omni_ios_probe_read_bw(const char * path, int32_t threads, int32_t budget_mb) {"
        guard = "#if defined(__APPLE__) && defined(ENABLE_COREML)\n" + a
        if guard not in s and a in s and b in s:
            s = s.replace(a, guard, 1)
            stub = (
                "#else\n"
                "int32_t omni_ios_probe_dit(const char *, int32_t) { return -1; }\n"
                "int32_t omni_ios_probe_encoder(const char *) { return -1; }\n"
                "#endif\n\n"
            )
            s = s.replace(b, stub + b, 1)
            ios.write_text(s, encoding="utf-8")
            print("[prepare] 已修补 omni-ios.cpp（关闭 CoreML 构建）", flush=True)
    t2w = llama_root / "tools" / "omni" / "token2wav" / "token2wav-impl.cpp"
    if t2w.exists():
        s = t2w.read_text(encoding="utf-8")
        anchor = "#endif  // OMNI_HAVE_T2W_DIT_COREML"
        marker = "bool fmCausalConditionalCFM::run_o5_chunk_coreml(const float *, int64_t"
        if marker not in s and anchor in s:
            stub = (
                "#else\n"
                "bool fmCausalConditionalCFM::run_o5_chunk_coreml(const float *, int64_t, const float *, int, float,\n"
                "                                                 int64_t, int64_t, ggml_tensor *, ggml_tensor *,\n"
                "                                                 const float *, std::vector<float> &, bool) const {\n"
                "    return false;\n"
                "}\n"
            )
            s = s.replace(anchor, stub + anchor, 1)
            t2w.write_text(s, encoding="utf-8")
            print("[prepare] 已修补 token2wav-impl.cpp（关闭 CoreML 构建）", flush=True)


def _ensure_engine(llama_root: Path, server_bin: Path) -> None:
    if server_bin.exists() and os.access(server_bin, os.X_OK):
        return
    cmake = shutil.which("cmake")
    if not cmake:
        raise RuntimeError("缺少 cmake，无法编译 llama.cpp-omni")
    if not (llama_root / "CMakeLists.txt").exists():
        print(f"[prepare] 克隆 llama.cpp-omni → {llama_root}", flush=True)
        llama_root.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "clone", "--depth", "1", LLAMA_OMNI_REPO, str(llama_root)])
        if r.returncode != 0:
            raise RuntimeError("克隆 llama.cpp-omni 失败")
    _patch_llamacpp_omni(llama_root)
    print("[prepare] 编译 llama-omni-server / llama-omni-cli（Metal，关闭 CoreML）…", flush=True)
    cfg = [cmake, "-B", "build", "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_COREML=OFF"]
    r = subprocess.run(cfg, cwd=str(llama_root))
    if r.returncode != 0:
        raise RuntimeError(f"cmake 配置失败 rc={r.returncode}")
    jobs = str(max(1, min(8, os.cpu_count() or 4)))
    r = subprocess.run(
        [cmake, "--build", "build", "--target", "llama-omni-server",
         "--target", "llama-omni-cli", "-j", jobs],
        cwd=str(llama_root))
    if r.returncode != 0:
        raise RuntimeError(f"llama.cpp-omni 编译失败 rc={r.returncode}")
    if not (server_bin.exists() and os.access(server_bin, os.X_OK)):
        raise RuntimeError(f"编译后仍找不到可执行文件：{server_bin}")


def cmd_prepare(args) -> int:
    omni_dir = _omni_dir()
    llama_root = _llama_root()
    server_bin = _server_bin()
    print(f"[prepare] KITCHEN_ENV=dev  models={_ai_dir()}  omni={omni_dir}", flush=True)
    try:
        missing = _missing_models(omni_dir)
        if missing and args.check:
            raise RuntimeError("缺少/不完整模型文件：" + ", ".join(missing))
        if missing:
            _download_models(omni_dir, missing)
            missing = _missing_models(omni_dir)
            if missing:
                raise RuntimeError("下载后仍缺少模型文件：" + ", ".join(missing))
        if args.check:
            if not (server_bin.exists() and os.access(server_bin, os.X_OK)):
                raise RuntimeError(f"找不到 llama-omni-server：{server_bin}")
        else:
            _ensure_engine(llama_root, server_bin)
    except Exception as e:  # noqa: BLE001
        print(f"[prepare] 失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(f"[prepare] MiniCPM-o 4.5 GGUF OK：{omni_dir}", flush=True)
    print(f"[prepare] llama-omni-server OK：{server_bin}", flush=True)
    print("[prepare] READY", flush=True)
    return 0


# ---------------------------------------------------------------- lifecycle
def _wait_health(url: str, proc: subprocess.Popen | None,
                 timeout: float) -> tuple[bool, dict, str]:
    deadline = time.monotonic() + max(3.0, float(timeout))
    last_health: dict = {}
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, last_health, f"服务进程提前退出 rc={proc.returncode}"
        try:
            health = _normalize_health(_http_json(f"{url}/health", timeout=1.0))
            last_health = health
            if health.get("ok"):
                return True, health, ""
        except Exception:  # noqa: BLE001 — 端口尚未监听/启动中
            pass
        time.sleep(0.3)
    return False, last_health, f"等待 llama-omni-server 就绪超时（{timeout:.0f}s）"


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
        if pgid and pgid > 0 and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if _wait_dead(pid, 3.0):
        return
    try:
        if pgid and pgid > 0 and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    _wait_dead(pid, 2.0)


def cmd_start(_args) -> int:
    omni_dir = _omni_dir()
    llama_root = _llama_root()
    server_bin = _server_bin()
    model = _model_path()
    missing = _missing_models(omni_dir)
    if missing:
        print(f"[start] 模型未就绪（缺 {', '.join(missing)}）\n"
              "  请先运行：misc_service/dev.sh omni prepare", file=sys.stderr)
        return 1
    if not (server_bin.exists() and os.access(server_bin, os.X_OK)):
        print(f"[start] 找不到 llama-omni-server：{server_bin}\n"
              "  请先运行：misc_service/dev.sh omni prepare", file=sys.stderr)
        return 1

    state = _read_state()
    old_pid = _state_pid()
    if old_pid and _pid_alive(old_pid):
        url = _state_url(state)
        try:
            health = _normalize_health(_http_json(f"{url}/health", timeout=2.0))
            if health.get("ok"):
                print(f"[start] 已在运行 pid={old_pid} url={url}", flush=True)
                return 0
        except Exception:  # noqa: BLE001
            pass
        ok, _, note = _wait_health(url, None, 10.0)
        if ok:
            print(f"[start] 已在运行 pid={old_pid} url={url}", flush=True)
            return 0
        print(f"[start] 已有进程未就绪：{note}；可先运行 misc_service/dev.sh omni restart",
              file=sys.stderr)
        return 1
    if old_pid or state:
        _clear_state()

    port = _port()
    url = f"http://{HOST}:{port}"
    _run_dir().mkdir(parents=True, exist_ok=True)
    _log_dir().mkdir(parents=True, exist_ok=True)
    _output_dir().mkdir(parents=True, exist_ok=True)
    log_path = _service_log()
    env = os.environ.copy()
    env["KITCHEN_ENV"] = "dev"
    env["PYTHONUNBUFFERED"] = "1"
    ngl = os.environ.get("KITCHEN_OMNI_NGL", "99")
    ctx_size = os.environ.get("KITCHEN_OMNI_CTX_SIZE", "8192")
    cmd = [
        str(server_bin),
        "--host", HOST,
        "--port", str(port),
        "--model", str(model),
        "-ngl", str(ngl),
        "--ctx-size", str(ctx_size),
        "--repeat-penalty", "1.05",
        "--temp", "0.7",
    ]
    timeout = float(os.environ.get("KITCHEN_OMNI_START_TIMEOUT", "60"))
    try:
        log_fh = open(log_path, "ab")
        proc = subprocess.Popen(
            cmd, cwd=str(llama_root), env=env, stdin=subprocess.DEVNULL,
            stdout=log_fh, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
        log_fh.close()
    except Exception as e:  # noqa: BLE001
        print(f"[start] 启动失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    state = {
        "pid": proc.pid,
        "pgid": proc.pid,
        "host": HOST,
        "port": port,
        "url": url,
        "model": str(model),
        "bin": str(server_bin),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cwd": str(llama_root),
        "log": str(log_path),
    }
    _write_state(state)
    ok, health, note = _wait_health(url, proc, timeout)
    if not ok:
        print(f"[start] 失败：{note}", file=sys.stderr)
        tail = _tail(log_path)
        if tail:
            print(f"[start] server.log 尾部：\n{tail}", file=sys.stderr)
        _signal_stop(proc.pid, proc.pid, wait=3.0)
        _clear_state()
        return 1
    print(f"[start] 就绪 pid={proc.pid} url={url} model={model.name} "
          f"health={health.get('status', 'ok')}", flush=True)
    return 0


def cmd_stop(_args) -> int:
    state = _read_state()
    pid = _state_pid()
    pgid = state.get("pgid") if isinstance(state.get("pgid"), int) else pid
    if not pid or not _pid_alive(pid):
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
    _signal_stop(pid, pgid, wait=8.0)
    if pgid and pgid > 0 and pgid != os.getpgrp():
        try:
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
            "service": "minicpm-o-dev",
            "running": False,
            "url": _state_url(state),
            "state_file": str(_state_file()),
            "service_log": str(_service_log()),
        }, ensure_ascii=False, indent=2))
        return 1
    url = _state_url(state)
    try:
        health = _normalize_health(_http_json(f"{url}/health", timeout=2.0))
        out = {"service": "minicpm-o-dev", "running": True, "pid": pid,
               "url": url, "health": health}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if health.get("ok") else 1
    except Exception as e:  # noqa: BLE001
        print(json.dumps({
            "service": "minicpm-o-dev", "running": True, "pid": pid,
            "url": url, "error": f"{type(e).__name__}: {e}",
        }, ensure_ascii=False, indent=2))
        return 1


def cmd_env(args) -> int:
    state = _read_state()
    url = _state_url(state)
    env_map = {
        "KITCHEN_ENV": "dev",
        "KITCHEN_AI_DIR": str(_ai_dir()),
        "KITCHEN_OMNI_DIR": str(_omni_dir()),
        "KITCHEN_LLAMA_OMNI_DIR": str(_llama_root()),
        "KITCHEN_OMNI_SERVER_BIN": str(_server_bin()),
        "KITCHEN_OMNI_MODEL": str(_model_path()),
        "KITCHEN_OMNI_PORT": str(_port()),
        "KITCHEN_OMNI_SERVICE_URL": url,
        "KITCHEN_OMNI_LOG_DIR": str(_log_dir()),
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


def cmd_smoke(args) -> int:
    state = _read_state()
    pid = _state_pid()
    if not pid or not _pid_alive(pid):
        print("[smoke] 服务未运行，请先 misc_service/dev.sh omni start", file=sys.stderr)
        return 1
    url = _state_url(state)
    out_dir = _output_dir() / "smoke"
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "media_type": 2,
        "use_tts": True,
        "duplex_mode": True,
        "output_dir": str(out_dir),
        "tts_gpu_layers": 100,
        "token2wav_device": "gpu:0",
    }
    t0 = time.time()
    print("[smoke] POST /v1/stream/omni_init（加载全套 GGUF，首次可能 30–120s）…",
          flush=True)
    try:
        r = _http_json(f"{url}/v1/stream/omni_init", payload, timeout=float(args.timeout))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:800]
        except Exception:  # noqa: BLE001
            pass
        print(f"[smoke] 失败 HTTP {e.code}: {detail}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"[smoke] 失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    ok = bool(r.get("success"))
    print(json.dumps({
        "ok": ok, "elapsed_sec": round(time.time() - t0, 2),
        "response": r, "output_dir": str(out_dir),
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 1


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
    ap = argparse.ArgumentParser(
        description="dev 本机 MiniCPM-o 4.5 生命周期（llama.cpp-omni，仅 dev）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="检查/补齐 GGUF 与 llama-omni-server")
    p.add_argument("--check", action="store_true",
                   help="只检查模型与二进制，不下载/编译")
    p.set_defaults(func=cmd_prepare)
    p = sub.add_parser("start", help="后台启动 llama-omni-server 并等待 /health")
    p.set_defaults(func=cmd_start)
    p = sub.add_parser("stop", help="停止 llama-omni-server")
    p.set_defaults(func=cmd_stop)
    p = sub.add_parser("restart", help="重启服务")
    p.set_defaults(func=cmd_restart)
    p = sub.add_parser("status", help="查看运行状态（JSON）")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("env", help="输出 dev 本机 omni 环境变量")
    p.add_argument("--shell", action="store_true", help="输出 export 语句，可 eval")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_env)
    p = sub.add_parser("smoke", help="调用 omni_init 验证全套权重可加载")
    p.add_argument("--timeout", type=float, default=300.0)
    p.set_defaults(func=cmd_smoke)
    p = sub.add_parser("logs", help="查看 server.log")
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