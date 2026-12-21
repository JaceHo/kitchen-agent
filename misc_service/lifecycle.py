#!/usr/bin/env python3
"""dev 本机模型服务自动启停生命周期（仅 Mac 本地 dev）。

把 `vlm`（MiniCPM-V :8081）、`voice`（SenseVoice+VoxCPM2 :8095）、
`omni`（MiniCPM-o 4.5 :19080）的生命周期封装成「按需拉起 → 使用 → 释放」：

- 只处理当前没有在跑的服务；已在运行的服务（手动启动或别的进程持有）只复用、
  不接管、退出时也不会被停掉。
- 本次自动拉起的服务在退出时自动 stop，释放内存与端口；可用
  `KITCHEN_DEV_KEEP_SERVICES=1` 或 `run --keep` 保留用于排障。

CLI（一般经 `misc_service/dev.sh` 调用）：
  python -m misc_service.lifecycle up [vlm voice omni all] [--keep]
  python -m misc_service.lifecycle down [vlm voice omni all]
  python -m misc_service.lifecycle run [names...] -- <command...>
  python -m misc_service.lifecycle status

代码内使用：
  from misc_service import lifecycle
  with lifecycle.acquire(["vlm", "voice"]) as lease:   # 退出 with 自动释放
      ...
"""
from __future__ import annotations

import atexit
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SERVICES: tuple[str, ...] = ("vlm", "voice", "omni")
DEFAULT_RUN_SERVICES: tuple[str, ...] = ("vlm", "voice")
DEFAULT_UP_SERVICES: tuple[str, ...] = ("vlm", "voice")
_MODULES = {
    "vlm": "misc_service.vlm_ctl",
    "voice": "kitchen.voice_ctl",
    "omni": "misc_service.omni_ctl",
}
_LABELS = {
    "vlm": "MiniCPM-V :8081",
    "voice": "SenseVoice+VoxCPM2 :8095",
    "omni": "MiniCPM-o :19080",
}


class LifecycleError(RuntimeError):
    pass


def _is_dev() -> bool:
    raw = (os.environ.get("KITCHEN_ENV") or "dev").strip().lower()
    return raw in ("", "dev")


def _require_dev() -> None:
    if not _is_dev():
        raise LifecycleError(
            f"dev 本机模型服务仅支持 KITCHEN_ENV=dev（当前={os.environ.get('KITCHEN_ENV')}）；"
            "qa/prod 走板端 / 官方 MAP 链路")


def normalize_services(names: list[str] | tuple[str, ...] | str | None,
                       *, default: tuple[str, ...] = DEFAULT_RUN_SERVICES) -> list[str]:
    if names is None:
        return list(default)
    if isinstance(names, str):
        names = [x for part in names.split(",") for x in part.split()]
    out: list[str] = []
    for raw in names or []:
        name = str(raw).strip().lower()
        if not name:
            continue
        if name == "all":
            for s in SERVICES:
                if s not in out:
                    out.append(s)
            continue
        if name not in _MODULES:
            raise LifecycleError(f"未知 dev 服务：{raw}（可选：{', '.join(SERVICES)} / all）")
        if name not in out:
            out.append(name)
    if not out:
        out = list(default)
    return out


def _ctl(name: str, action: str, *extra: str, capture: bool = False,
         timeout: float | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["KITCHEN_ENV"] = "dev"
    env.setdefault("PYTHONUNBUFFERED", "1")
    cmd = [sys.executable, "-m", _MODULES[name], action, *extra]
    return subprocess.run(
        cmd, cwd=str(ROOT), env=env,
        capture_output=capture, text=True,
        timeout=timeout)


def service_running(name: str) -> bool:
    """通过控制器 status 判断服务是否已健康运行（含外部启动的 VLM）。"""
    try:
        r = _ctl(name, "status", capture=True, timeout=10)
    except Exception:  # noqa: BLE001
        return False
    return r.returncode == 0


def start_service(name: str) -> bool:
    if service_running(name):
        print(f"[dev-auto] 复用已在运行的 {name}（{_LABELS.get(name, name)}）", flush=True)
        return False
    print(f"[dev-auto] 自动拉起 {name}（{_LABELS.get(name, name)}）…", flush=True)
    try:
        r = _ctl(name, "start")
    except Exception as e:  # noqa: BLE001
        print(f"[dev-auto][FAIL] {name} 启动异常：{type(e).__name__}: {e}", file=sys.stderr)
        return False
    if r.returncode != 0:
        print(f"[dev-auto][FAIL] {name} 启动失败（rc={r.returncode}）", file=sys.stderr)
        return False
    if not service_running(name):
        print(f"[dev-auto][FAIL] {name} 启动后 status 仍不可用", file=sys.stderr)
        return False
    return True


def stop_service(name: str) -> bool:
    try:
        r = _ctl(name, "stop")
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        print(f"[dev-auto][WARN] {name} 停止异常：{type(e).__name__}: {e}", file=sys.stderr)
        return False


class Lease:
    """一次 dev 服务租约：记录自己拉起的服务，close() 时只停这些服务。"""

    def __init__(self, started: list[str] | None = None, *, keep: bool = False,
                 source: str = ""):
        self.started: list[str] = list(started or [])
        self.keep = bool(keep)
        self.source = source
        self._closed = False
        self._lock = threading.Lock()
        self._registered = False

    def __enter__(self) -> "Lease":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            started, self.started = self.started, []
        if not started:
            return
        if self.keep or os.environ.get("KITCHEN_DEV_KEEP_SERVICES") == "1":
            print(f"[dev-auto] 保留自动拉起的服务（keep）：{', '.join(started)}", flush=True)
            return
        print(f"[dev-auto] 使用结束，自动释放：{', '.join(started)}", flush=True)
        for name in reversed(started):
            stop_service(name)
        print("[dev-auto] 已释放自动拉起的服务", flush=True)

    def release_on_exit(self) -> "Lease":
        if not self._registered:
            atexit.register(self.close)
            self._registered = True
        return self

    def detach(self) -> "Lease":
        """用于 `up`：保留服务运行，不注册退出清理。"""
        self.started = []
        self._closed = True
        return self


def acquire(names: list[str] | tuple[str, ...] | str | None = None, *,
            default: tuple[str, ...] = DEFAULT_RUN_SERVICES,
            best_effort: bool = False, keep: bool = False,
            source: str = "", release_on_exit: bool = True) -> Lease:
    """确保指定服务在运行；返回只包含「本次新拉起」的 Lease。

    - qa/prod：默认抛 LifecycleError；best_effort=True 时直接返回空租约。
    - best_effort=True：某个服务起不来只警告，不抛错（测试/可选增强用）。
    """
    lease = Lease(keep=keep, source=source)
    if not _is_dev():
        if best_effort:
            print(f"[dev-auto] 非 dev（KITCHEN_ENV={os.environ.get('KITCHEN_ENV')}），"
                  "跳过本机模型服务自动启停", file=sys.stderr)
            lease._closed = True
            return lease
        _require_dev()
    try:
        wanted = normalize_services(names, default=default)
    except LifecycleError:
        if best_effort:
            print("[dev-auto] 服务名无效，跳过自动启停", file=sys.stderr)
            lease._closed = True
            return lease
        raise
    for name in wanted:
        if service_running(name):
            print(f"[dev-auto] 复用已在运行的 {name}（{_LABELS.get(name, name)}）", flush=True)
            continue
        if start_service(name):
            lease.started.append(name)
        elif not best_effort:
            lease.close()
            raise LifecycleError(f"{name} 启动失败（先跑 misc_service/dev.sh {name} prepare）")
    if lease.started:
        print(f"[dev-auto] 已自动拉起：{', '.join(lease.started)}（退出时自动释放）", flush=True)
        if release_on_exit:
            lease.release_on_exit()
    else:
        lease._closed = True
    return lease


def _signal_forward(signum: int, frame) -> None:  # noqa: ARG001
    raise KeyboardInterrupt


def run_command(names: list[str] | tuple[str, ...] | str | None,
                cmd: list[str], *, keep: bool = False) -> int:
    if not cmd:
        print("lifecycle run: 缺少要执行的命令（用法：run [services] -- command ...）",
              file=sys.stderr)
        return 2
    try:
        lease = acquire(names, keep=keep, source="run")
    except LifecycleError as e:
        print(f"[dev-auto][FAIL] {e}", file=sys.stderr)
        return 1
    old_term = None
    try:
        try:
            old_term = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _signal_forward)
        except Exception:  # noqa: BLE001
            old_term = None
        env = os.environ.copy()
        env["KITCHEN_ENV"] = "dev"
        env["KITCHEN_DEV_LEASE_ACTIVE"] = "1"
        try:
            r = subprocess.run(cmd, cwd=str(ROOT), env=env)
            rc = r.returncode
        except KeyboardInterrupt:
            rc = 130
        except FileNotFoundError:
            print(f"[dev-auto][FAIL] 命令不存在：{cmd[0]}", file=sys.stderr)
            rc = 127
        return 128 + (-rc) if rc < 0 else rc
    finally:
        if old_term is not None:
            try:
                signal.signal(signal.SIGTERM, old_term)
            except Exception:  # noqa: BLE001
                pass
        lease.close()


def cmd_up(argv: list[str]) -> int:
    keep = False
    names: list[str] = []
    for a in argv:
        if a == "--keep":
            keep = True
        elif a in ("-h", "--help"):
            print("用法：misc_service/dev.sh up [vlm|voice|omni|all ...] [--keep]")
            return 0
        else:
            names.append(a)
    try:
        lease = acquire(names, default=DEFAULT_UP_SERVICES, keep=keep,
                        source="up", release_on_exit=False)
    except LifecycleError as e:
        print(f"[dev-auto][FAIL] {e}", file=sys.stderr)
        return 2 if "仅支持" in str(e) else 1
    lease.detach()
    return 0


def cmd_down(argv: list[str]) -> int:
    names = argv or ["all"]
    try:
        wanted = normalize_services(names, default=tuple(SERVICES))
    except LifecycleError as e:
        print(f"[dev-auto][FAIL] {e}", file=sys.stderr)
        return 2
    if not _is_dev():
        try:
            _require_dev()
        except LifecycleError as e:
            print(f"[dev-auto][FAIL] {e}", file=sys.stderr)
            return 2
    rc = 0
    for name in reversed(wanted):
        if not stop_service(name):
            rc = 1
    return rc


def cmd_status(_argv: list[str]) -> int:
    out = {}
    any_running = False
    for name in SERVICES:
        running = service_running(name)
        any_running = any_running or running
        out[name] = {"running": running, "label": _LABELS.get(name, name)}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if any_running else 1


def cmd_run(argv: list[str]) -> int:
    keep = False
    rest = list(argv)
    while rest and rest[0].startswith("--") and rest[0] != "--":
        if rest[0] == "--keep":
            keep = True
            rest.pop(0)
        elif rest[0] in ("-h", "--help"):
            print("用法：misc_service/dev.sh run [--keep] [vlm|voice|omni ...] -- <command...>")
            return 0
        else:
            break
    if "--" in rest:
        i = rest.index("--")
        names, cmd = rest[:i], rest[i + 1:]
    else:
        print("lifecycle run: 需要 `-- <command...>`（例：dev.sh run vlm voice -- pytest tests/ -q）",
              file=sys.stderr)
        return 2
    names = [n for n in names if n]
    if not names:
        names = list(DEFAULT_RUN_SERVICES)
    return run_command(names, cmd, keep=keep)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print("用法：python -m misc_service.lifecycle {up|down|run|status} ...\n"
              f"  dev 服务：{', '.join(SERVICES)}（all = 全部）\n"
              "  仅支持 KITCHEN_ENV=dev；qa/prod 拒绝。")
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "up":
        return cmd_up(rest)
    if cmd == "down":
        return cmd_down(rest)
    if cmd == "run":
        return cmd_run(rest)
    if cmd == "status":
        return cmd_status(rest)
    print(f"lifecycle: 未知子命令 {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())