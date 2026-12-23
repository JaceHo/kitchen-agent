#!/usr/bin/env python3
"""dev 本机 MiniCPM-V 4.7-1B 视觉模型生命周期控制（llama-server）。

只服务 Mac 本地 dev（KITCHEN_ENV=dev）；qa/prod 走板端 / 官方 MAP，不启动本机 VLM。

目录（默认）：
  ~/code/ai/minicpm-v-4.7/models/    # MiniCPM-V-4.7-1B GGUF + mmproj
  ~/code/ai/minicpm-v-4.7/logs/      # server.log
  ~/code/ai/run/vlm-service.json / vlm-service.pid

子命令：
  prepare [--check]  检查 llama-server 与模型文件（不自动下载大权重）
  start              后台启动 llama-server（127.0.0.1:8081）并等待 /v1/models
  stop               停止本脚本启动的进程；也支持清理同模型的遗留进程
  restart            stop + start
  status             查看运行状态（JSON；外部同端口健康进程也如实报告）
  env                输出 dev 本机 VLM 环境变量（--shell 可 eval / --json）
  logs               查看 server.log 尾部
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

DEFAULT_PORT = 8081
HOST = "127.0.0.1"
DEFAULT_MODEL = "MiniCPM-V-4_7-1B-Q4_K_M.gguf"
DEFAULT_MMPROJ = "mmproj-model-f16.gguf"
_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ai_dir() -> Path:
    return Path(os.environ.get("KITCHEN_AI_DIR") or "~/code/ai").expanduser()


def _vlm_dir() -> Path:
    return Path(os.environ.get("KITCHEN_VLM_DIR") or (_ai_dir() / "minicpm-v-4.7")).expanduser()


def _model_path() -> Path:
    override = os.environ.get("KITCHEN_VLM_MODEL")
    if override:
        return Path(override).expanduser()
    return _vlm_dir() / "models" / DEFAULT_MODEL


def _mmproj_path() -> Path:
    override = os.environ.get("KITCHEN_VLM_MMPROJ")
    if override:
        return Path(override).expanduser()
    return _vlm_dir() / "models" / DEFAULT_MMPROJ


def _server_bin() -> Path:
    override = os.environ.get("KITCHEN_VLM_SERVER_BIN") or os.environ.get("LLAMA_SERVER_BIN")
    if override:
        return Path(override).expanduser()
    return Path("/opt/homebrew/opt/llama.cpp/bin/llama-server")


def _run_dir() -> Path:
    return _ai_dir() / "run"


def _state_file() -> Path:
    return _run_dir() / "vlm-service.json"


def _pid_file() -> Path:
    return _run_dir() / "vlm-service.pid"


def _log_dir() -> Path:
    return Path(os.environ.get("KITCHEN_VLM_LOG_DIR")
                or (_vlm_dir() / "logs")).expanduser()


def _service_log() -> Path:
    return _log_dir() / "server.log"


def _port() -> int:
    try:
        return max(1, int(os.environ.get("KITCHEN_VLM_PORT") or DEFAULT_PORT))
    except (TypeError, ValueError):
        return DEFAULT_PORT


def _ensure_dev_env() -> bool:
    raw = (os.environ.get("KITCHEN_ENV") or "dev").strip().lower()
    if raw not in ("", "dev"):
        print(f"misc_service/dev.sh vlm 仅支持 dev 模式（当前 KITCHEN_ENV={raw}）；"
              "qa/prod 走板端 / 官方 MAP，不启动 Mac 本机 MiniCPM-V",
              file=sys.stderr)
        return False
    os.environ["KITCHEN_ENV"] = "dev"
    return True


def _tail(path: Path, chars: int = 1800) -> str:
    try:
        return path.read_bytes()[-chars:].decode("utf-8", "ignore").strip()
    except OSError:
        return ""


def _http_json(url: str, timeout: float = 2.0) -> dict:
    req = urllib.request.Request(url, method="GET")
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
    except Exception:  # noqa: BLE001
        return {}


def _write_state(state: dict) -> None:
    _run_dir().mkdir(parents=True, exist_ok=True)
    _state_file().write_text(json.dumps(state, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    try:
        _pid_file().write_text(str(state.get("pid") or ""), encoding="utf-8")
    except OSError:
        pass


def _clear_state() -> None:
    for p in (_state_file(), _pid_file()):
        try:
            p.unlink()
        except OSError:
            pass


def _state_pid() -> int:
    pid = _read_state().get("pid")
    try:
        return int(pid or 0)
    except (TypeError, ValueError):
        return 0


def _state_url(state: dict | None = None) -> str:
    state = state if state is not None else _read_state()
    url = str(state.get("url") or "").strip().rstrip("/")
    return url or f"http://{HOST}:{_port()}"


def _expected_model_id() -> str:
    return _model_path().name


def _probe_health(port: int | None = None, timeout: float = 2.0) -> tuple[bool, dict]:
    """探测端口上的 /v1/models；返回 (ok, 摘要)。"""
    url = f"http://{HOST}:{int(port or _port())}"
    try:
        obj = _http_json(f"{url}/v1/models", timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return False, {"error": f"{type(e).__name__}: {e}"}
    ids = [str(m.get("id") or "") for m in (obj.get("data") or [])
           if isinstance(m, dict)]
    want = _expected_model_id()
    # llama-server 的 id 可能是文件 basename/path 或 alias；不强求完全相等，但如实报告
    ok = any(want in x or x in want for x in ids) if ids else False
    return ok, {"url": url, "models": ids, "expected": want}


def _missing_models() -> list[str]:
    need = [_model_path(), _mmproj_path()]
    return [str(p) for p in need if not p.exists() or p.stat().st_size < 1024]


def _missing_bin() -> str:
    b = _server_bin()
    if b.exists() and os.access(b, os.X_OK):
        return ""
    found = shutil.which("llama-server")
    if found:
        return ""
    return str(b)


def _resolved_bin() -> Path:
    b = _server_bin()
    if b.exists() and os.access(b, os.X_OK):
        return b
    found = shutil.which("llama-server")
    return Path(found) if found else b


def _external_pids(port: int | None = None) -> list[int]:
    """找命令行里**真正以 llama-server 可执行文件运行**、使用同一模型文件的进程。

    - 只认 argv[0] basename == llama-server，避免把命令行里带相关字样的
      shell / python / grep 进程误当成 llama-server 杀掉；
    - port 不为 None 时只匹配同一 --port（默认用当前 _port()），防止在备用端口
      启动测试实例时误杀别的端口上的 VLM。
    """
    want = str(_model_path())
    want_port = int(port if port is not None else _port())
    out: list[int] = []
    try:
        text = subprocess.check_output(
            ["ps", "-axo", "pid=,command="], stderr=subprocess.DEVNULL,
            text=True, timeout=3)
    except Exception:  # noqa: BLE001
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        cmd = parts[1]
        argv = cmd.split()
        if not argv or Path(argv[0]).name != "llama-server":
            continue
        if pid == os.getpid():
            continue
        if f"-m {want}" not in cmd:
            continue
        # --port 匹配（llama-server 命令行里都由本脚本/旧 dev_setup 显式带 --port）
        try:
            pi = argv.index("--port")
            if pi + 1 >= len(argv) or int(argv[pi + 1]) != want_port:
                continue
        except (ValueError, TypeError):
            # 没带 --port 的极小概率：仅默认端口时兜底认领
            if want_port != DEFAULT_PORT:
                continue
        out.append(pid)
    return out


def _wait_health(url: str, proc: subprocess.Popen | None,
                 timeout: float) -> tuple[bool, dict, str]:
    deadline = time.monotonic() + max(0.5, float(timeout))
    last = ""
    port = _port()
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, {}, f"进程提前退出 rc={proc.returncode}"
        ok, info = _probe_health(port, timeout=1.5)
        if ok:
            return True, info, ""
        last = str(info.get("error") or info)
        time.sleep(0.5)
    return False, {}, f"{timeout:.0f}s 内未就绪（{last}）"


def _wait_dead(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + max(0.1, float(seconds))
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _signal_stop(pid: int, pgid: int | None = None, *, wait: float = 8.0) -> None:
    try:
        if pgid and pgid > 0:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if _wait_dead(pid, wait):
        return
    try:
        if pgid and pgid > 0:
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    _wait_dead(pid, 2.0)


def cmd_prepare(args) -> int:
    missing_models = _missing_models()
    missing_bin = _missing_bin()
    if missing_models or missing_bin:
        if missing_models:
            print("[prepare] 缺少模型文件：" + " / ".join(missing_models), file=sys.stderr)
            print("  把 MiniCPM-V 4.7-1B GGUF 放到 "
                  f"{_vlm_dir() / 'models'}（或设置 KITCHEN_VLM_MODEL/MMPROJ）",
                  file=sys.stderr)
        if missing_bin:
            print(f"[prepare] 找不到 llama-server：{missing_bin}（brew install llama.cpp）",
                  file=sys.stderr)
        return 1
    print(f"[prepare] 就绪 model={_model_path()} mmproj={_mmproj_path()} bin={_resolved_bin()}")
    return 0


def cmd_start(_args) -> int:
    missing_models = _missing_models()
    missing_bin = _missing_bin()
    if missing_models or missing_bin:
        print("[start] MiniCPM-V 未就绪："
              + ("缺模型 " + ", ".join(missing_models) if missing_models else "")
              + (" " if missing_models and missing_bin else "")
              + (f"找不到 llama-server {missing_bin}" if missing_bin else "")
              + "\n  请先运行：misc_service/dev.sh vlm prepare", file=sys.stderr)
        return 1

    state = _read_state()
    old_pid = _state_pid()
    if old_pid and _pid_alive(old_pid):
        ok, info, _ = _wait_health(_state_url(state), None, 10.0)
        if ok:
            print(f"[start] 已在运行 pid={old_pid} url={_state_url(state)}", flush=True)
            return 0
        print(f"[start] 已有进程 pid={old_pid} 未就绪；可先运行 misc_service/dev.sh vlm restart",
              file=sys.stderr)
        return 1
    if old_pid or state:
        _clear_state()

    # 端口上已有健康的同模型 llama-server（例如旧 dev_setup 遗留下来的）：复用而非重复起
    ok, info = _probe_health(_port())
    if ok:
        print(f"[start] 端口 {_port()} 已有健康 llama-server（外部启动，未纳入状态文件）："
              f"models={info.get('models')}", flush=True)
        return 0
    for pid in _external_pids():
        # 有同模型遗留进程但端口不健康：清掉再起，避免抢端口
        print(f"[start] 清理未就绪的同模型遗留进程 pid={pid}", flush=True)
        _signal_stop(pid, None, wait=3.0)

    port = _port()
    url = f"http://{HOST}:{port}"
    _run_dir().mkdir(parents=True, exist_ok=True)
    _log_dir().mkdir(parents=True, exist_ok=True)
    log_path = _service_log()
    model = _model_path()
    mmproj = _mmproj_path()
    bin_path = _resolved_bin()
    env = os.environ.copy()
    env["KITCHEN_ENV"] = "dev"
    env["PYTHONUNBUFFERED"] = "1"
    ngl = os.environ.get("KITCHEN_VLM_NGL", "99")
    ctx_size = os.environ.get("KITCHEN_VLM_CTX_SIZE", "4096")
    cmd = [
        str(bin_path),
        "-m", str(model),
        "--mmproj", str(mmproj),
        "--host", HOST,
        "--port", str(port),
        "--ctx-size", str(ctx_size),
        "--temp", "0.7",
        "--top-p", "0.9",
        "--repeat-penalty", "1.1",
        "--n-gpu-layers", str(ngl),
        "--flash-attn", "on",
        "--cache-ram", "512",
        "--log-file", str(log_path),
    ]
    timeout = float(os.environ.get("KITCHEN_VLM_START_TIMEOUT", "90"))
    try:
        log_fh = open(log_path, "ab")
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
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
        "mmproj": str(mmproj),
        "bin": str(bin_path),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cwd": str(ROOT),
        "log": str(log_path),
    }
    _write_state(state)
    ok, info, note = _wait_health(url, proc, timeout)
    if not ok:
        print(f"[start] 失败：{note}", file=sys.stderr)
        tail = _tail(log_path)
        if tail:
            print(f"[start] server.log 尾部：\n{tail}", file=sys.stderr)
        _signal_stop(proc.pid, proc.pid, wait=3.0)
        _clear_state()
        return 1
    print(f"[start] 就绪 pid={proc.pid} url={url} model={model.name}", flush=True)
    return 0


def cmd_stop(_args) -> int:
    state = _read_state()
    pid = _state_pid()
    pgid = state.get("pgid") if isinstance(state.get("pgid"), int) else pid
    stopped = False
    if pid and _pid_alive(pid):
        print(f"[stop] 停止 pid={pid} …", flush=True)
        _signal_stop(pid, pgid, wait=8.0)
        if not _wait_dead(pid, 2.0):
            print(f"[stop] 无法停止 pid={pid}", file=sys.stderr)
            return 1
        stopped = True
    elif pgid and pgid > 0 and pgid != os.getpgrp():
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    _clear_state()
    # 清理旧 dev_setup 遗留的外部同模型进程（只匹配完全相同的模型路径）
    for epid in _external_pids():
        if epid == pid:
            continue
        print(f"[stop] 清理遗留 llama-server pid={epid} …", flush=True)
        _signal_stop(epid, None, wait=4.0)
        stopped = True
    if not stopped:
        print("[stop] 未运行", flush=True)
    else:
        print("[stop] 已停止", flush=True)
    return 0


def cmd_restart(args) -> int:
    cmd_stop(args)
    return cmd_start(args)


def cmd_status(_args) -> int:
    state = _read_state()
    pid = _state_pid()
    if pid and _pid_alive(pid):
        url = _state_url(state)
        ok, info = _probe_health(_port(), timeout=2.0)
        out = {"service": "minicpm-v-dev", "running": True, "managed": True,
               "pid": pid, "url": url, "health": info}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    if state:
        _clear_state()
    # 非本脚本启动但端口上有健康同模型服务：如实报告 running（managed=false）
    ok, info = _probe_health(_port(), timeout=1.5)
    if ok:
        pids = _external_pids()
        out = {"service": "minicpm-v-dev", "running": True, "managed": False,
               "pid": pids[0] if pids else None,
               "url": f"http://{HOST}:{_port()}", "health": info}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps({
        "service": "minicpm-v-dev",
        "running": False,
        "url": _state_url(state),
        "state_file": str(_state_file()),
        "service_log": str(_service_log()),
    }, ensure_ascii=False, indent=2))
    return 1


def cmd_env(args) -> int:
    state = _read_state()
    url = _state_url(state)
    env_map = {
        "KITCHEN_ENV": "dev",
        "KITCHEN_AI_DIR": str(_ai_dir()),
        "KITCHEN_VLM_DIR": str(_vlm_dir()),
        "KITCHEN_VLM_MODEL": str(_model_path()),
        "KITCHEN_VLM_MMPROJ": str(_mmproj_path()),
        "KITCHEN_VLM_SERVER_BIN": str(_server_bin()),
        "KITCHEN_VLM_PORT": str(_port()),
        "KITCHEN_VLM_SERVICE_URL": url,
        "KITCHEN_VLM_LOG_DIR": str(_log_dir()),
    }
    if args.json:
        pid = _state_pid()
        print(json.dumps({
            "env": env_map,
            "running": bool(pid and _pid_alive(pid)),
            "pid": pid,
            "state_file": str(_state_file()),
        }, ensure_ascii=False, indent=2))
        return 0
    for k, v in env_map.items():
        if args.shell:
            print(f"export {k}={shlex.quote(v)}")
        else:
            print(f"{k}={v}")
    return 0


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
    ap = argparse.ArgumentParser(description="dev 本机 VLM 生命周期（MiniCPM-V 4.7-1B + llama.cpp）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="检查 llama-server 与 GGUF 模型是否就绪")
    p.add_argument("--check", action="store_true", help="只检查（当前实现即为只检查）")
    p.set_defaults(func=cmd_prepare)
    p = sub.add_parser("start", help="后台启动 llama-server 并等待 /v1/models")
    p.set_defaults(func=cmd_start)
    p = sub.add_parser("stop", help="停止本脚本启动或同模型遗留的 llama-server")
    p.set_defaults(func=cmd_stop)
    p = sub.add_parser("restart", help="重启服务")
    p.set_defaults(func=cmd_restart)
    p = sub.add_parser("status", help="查看运行状态（JSON）")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("env", help="输出 dev 本机 VLM 环境变量")
    p.add_argument("--shell", action="store_true", help="输出 export 语句，可 eval")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_env)
    p = sub.add_parser("logs", help="查看 server.log 尾部")
    p.add_argument("-n", "--lines", type=int, default=40)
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