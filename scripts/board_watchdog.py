#!/usr/bin/env python3
"""灶灵 ZaoLing · 板端 App 看门狗（W6 崩溃自恢复 / 退避 / 清理陈旧 busy 锁）。

背景：
- 板端 `launcher.service` 的 `Restart=no`，`kitchen_agent` App 进程退出后不会自动拉起；
- App 单实例依赖 `/maixapp/modelbest/run/busy` 锁，若进程被 kill -9，锁文件可能残留；
- 本看门狗作为独立 systemd 服务运行，周期检查 App 进程：
  1. 进程存活 → 重置失败计数；
  2. `launcher.service` 非 active → 跳过（尊重 power_bench/维护态，避免抢屏抢相机）；
  3. 连续 `--dead-threshold` 次发现 App 不在 → 先清理 PID 已死的陈旧 busy 锁，
     写 `/tmp/run_app.txt`（launcher 启动时据此立即拉起 kitchen_agent），再重启
     `launcher.service`；若仍无进程再 `maix.app.switch_app('kitchen_agent')` 兜底；
  4. 连续失败按 `--backoff-base` 指数退避，上限 `--backoff-max`；成功后清零；
  5. 状态写入 JSON，事件写 JSONL，便于 soak/评审复算。

用法（板端 systemd）：
  python3 scripts/board_watchdog.py --loop --interval 15 \
      --out /maixapp/zaoling/data/board_watchdog.json \
      --event-log /maixapp/zaoling/data/board_watchdog.jsonl
一次检查（部署验收）：
  python3 scripts/board_watchdog.py --once
注意：默认用 `systemctl is-active launcher.service` 识别维护态；本脚本不操作相机/音频/UI。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUSY_LOCK = "/maixapp/modelbest/run/busy"
DEFAULT_APP_ID = "kitchen_agent"
DEFAULT_APP_ENTRY = "/maixapp/apps/kitchen_agent/main.py"
DEFAULT_RUN_APP_FILE = "/tmp/run_app.txt"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def find_pids(proc_root: Path, pattern: str) -> list[int]:
    out: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except Exception:  # noqa: BLE001
        return out
    for ent in entries:
        if not ent.name.isdigit():
            continue
        try:
            cmd = (ent / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            continue
        if pattern in cmd:
            out.append(int(ent.name))
    return sorted(out)


def clean_stale_busy_lock(lock_path: Path, proc_root: Path = Path("/proc")) -> dict:
    """仅当锁文件里 PID 明确且进程不存在时删除；解析不了/不明确不删（安全保守）。"""
    if not lock_path.exists():
        return {"stale": False, "removed": False, "pid": None}
    raw = _read(lock_path).strip()
    digits = "".join(ch if ch.isdigit() else " " for ch in raw).split()
    pid = int(digits[0]) if digits else None
    if pid is None or pid <= 1:
        return {"stale": False, "removed": False, "pid": pid, "reason": "unparsable_pid"}
    if (proc_root / str(pid)).exists():
        return {"stale": False, "removed": False, "pid": pid, "reason": "pid_alive"}
    try:
        lock_path.unlink()
        return {"stale": True, "removed": True, "pid": pid, "reason": "pid_dead"}
    except Exception as e:  # noqa: BLE001
        return {"stale": True, "removed": False, "pid": pid,
                "reason": f"unlink_failed:{type(e).__name__}"}


def _systemctl_active(service: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", service],
                           timeout=5)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        # 非 systemd 环境：不阻止检查
        return True


BOARD_LD_LIBRARY_PATH = "/usr/local/lib:/usr/lib:/opt/lib:/opt/usr/lib:/soc/lib"


def _board_env() -> dict:
    """systemd 服务默认没有登录 shell 的 LD_LIBRARY_PATH；maix 包依赖
    /usr/local/lib/libonnxruntime.so.1。缺它时 `from maix import app` 会 ImportError。"""
    env = os.environ.copy()
    cur = env.get("LD_LIBRARY_PATH", "")
    parts = [x for x in cur.split(":") if x]
    for x in BOARD_LD_LIBRARY_PATH.split(":"):
        if x not in parts:
            parts.insert(0, x)
    env["LD_LIBRARY_PATH"] = ":".join(parts)
    path = env.get("PATH", "")
    for x in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        if x not in path.split(":"):
            path = (path + ":" + x) if path else x
    env["PATH"] = path
    return env


def write_run_app(path: Path = Path(DEFAULT_RUN_APP_FILE),
                  app_id: str = DEFAULT_APP_ID,
                  entry: str = DEFAULT_APP_ENTRY) -> dict:
    """写 launcher 的 `/tmp/run_app.txt`（三行：入口路径 / app_id / start_param）。
    launcher 启动时读取它并立即拉起 App；实测配合 restart launcher 约 0.7s 恢复。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(f"{entry}\n{app_id}\n\n", encoding="utf-8")
        tmp.replace(path)
        return {"written": True, "path": str(path), "app_id": app_id}
    except Exception as e:  # noqa: BLE001
        return {"written": False, "path": str(path),
                "error": f"{type(e).__name__}: {e}"[:200]}


def _switch_app(app_id: str = DEFAULT_APP_ID) -> dict:
    cmd = [sys.executable, "-c",
           f"from maix import app; app.switch_app({app_id!r})"]
    try:
        r = subprocess.run(cmd, timeout=15, capture_output=True, text=True,
                           env=_board_env())
        return {"rc": r.returncode, "out": (r.stdout or "")[-200:],
                "err": (r.stderr or "")[-200:]}
    except Exception as e:  # noqa: BLE001
        return {"rc": -1, "err": f"{type(e).__name__}: {e}"[:200]}


def _restart_launcher(service: str) -> dict:
    try:
        r = subprocess.run(["systemctl", "restart", service],
                           timeout=20, capture_output=True, text=True)
        return {"rc": r.returncode, "err": (r.stderr or "")[-200:]}
    except Exception as e:  # noqa: BLE001
        return {"rc": -1, "err": f"{type(e).__name__}: {e}"[:200]}


def _wait_app(proc_root: Path, pattern: str, timeout: float, sleep_fn) -> list[int]:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        pids = find_pids(proc_root, pattern)
        if pids or time.monotonic() >= deadline:
            return pids
        sleep_fn(0.5)


def default_restart_fn(*, proc_root: Path = Path("/proc"),
                       app_pattern: str = "kitchen_agent/main.py",
                       launcher_service: str = "launcher.service",
                       sleep_fn=time.sleep,
                       run_app_path: Path = Path(DEFAULT_RUN_APP_FILE),
                       run_app_fn=None) -> dict:
    """App 被 kill -9 后：先写 `/tmp/run_app.txt`，再重启 launcher。
    实测 launcher 启动时读 run_app.txt 立即拉起 kitchen_agent（约 0.7s）；若没有该文件
    launcher 只停在桌面（之前 restart 失败/耗时 25s 的根因）。失败再 switch_app 兜底。"""
    steps = []
    writer = run_app_fn or (lambda: write_run_app(run_app_path))
    steps.append({"method": "prepare_run_app", "result": writer()})
    steps.append({"method": "restart_launcher",
                  "result": _restart_launcher(launcher_service)})
    if _wait_app(proc_root, app_pattern, 5.0, sleep_fn):
        return {"ok": True, "method": "run_app_restart_launcher", "steps": steps}
    steps.append({"method": "write_run_app_retry", "result": writer()})
    steps.append({"method": "switch_app_after_launcher", "result": _switch_app()})
    if _wait_app(proc_root, app_pattern, 3.0, sleep_fn):
        return {"ok": True, "method": "switch_app_after_launcher", "steps": steps}
    return {"ok": False, "method": "failed", "steps": steps}


class Watchdog:
    def __init__(self, *, out_path: Path | None = None, event_log: Path | None = None,
                 app_pattern: str = "kitchen_agent/main.py",
                 proc_root: Path = Path("/proc"),
                 busy_lock: Path = Path(DEFAULT_BUSY_LOCK),
                 launcher_service: str = "launcher.service",
                 dry_run: bool = False, dead_threshold: int = 1,
                 backoff_base: float = 5.0, backoff_max: float = 60.0,
                 app_pids_fn=None, launcher_active_fn=None, restart_fn=None,
                 clean_lock_fn=None, clock=time.time, sleep_fn=time.sleep,
                 check_launcher: bool = True):
        self.out_path = out_path
        self.event_log = event_log
        self.app_pattern = app_pattern
        self.proc_root = proc_root
        self.busy_lock = busy_lock
        self.launcher_service = launcher_service
        self.dry_run = dry_run
        self.dead_threshold = max(1, int(dead_threshold))
        self.backoff_base = max(0.1, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self.app_pids_fn = app_pids_fn or (lambda: find_pids(self.proc_root, self.app_pattern))
        self.launcher_active_fn = launcher_active_fn or (
            lambda: _systemctl_active(self.launcher_service))
        self.restart_fn = restart_fn or (
            lambda: default_restart_fn(proc_root=self.proc_root,
                                       app_pattern=self.app_pattern,
                                       launcher_service=self.launcher_service,
                                       sleep_fn=self.sleep_fn))
        self.clean_lock_fn = clean_lock_fn or (
            lambda: clean_stale_busy_lock(self.busy_lock, self.proc_root))
        self.clock = clock
        self.sleep_fn = sleep_fn
        self.check_launcher = check_launcher
        self.started_at = self.clock()
        self.checks = 0
        self.restarts = 0
        self.failures = 0
        self.stale_lock_cleanups = 0
        self.consecutive_dead = 0
        self.backoff_sec = 0.0
        self.next_attempt_ts = 0.0
        self.last_action = "init"
        self.last_check: dict | None = None
        self.history: list[dict] = []

    def snapshot(self) -> dict:
        return {
            "schema": 1,
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "started_at": self.started_at,
            "updated_at": self.clock(),
            "checks": self.checks,
            "restarts": self.restarts,
            "failures": self.failures,
            "stale_lock_cleanups": self.stale_lock_cleanups,
            "consecutive_dead": self.consecutive_dead,
            "backoff_sec": round(self.backoff_sec, 1),
            "next_attempt_in_sec": max(0.0, round(self.next_attempt_ts - self.clock(), 1)),
            "last_action": self.last_action,
            "last_check": self.last_check,
            "restart_history": self.history[-10:],
            "mode": "loop",
            "interval_hint": None,
        }

    def _persist(self, event: dict | None = None) -> None:
        snap = self.snapshot()
        if self.out_path:
            try:
                self.out_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.out_path.with_suffix(self.out_path.suffix + ".tmp")
                tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=2),
                               encoding="utf-8")
                tmp.replace(self.out_path)
            except Exception:  # noqa: BLE001
                pass
        if event and self.event_log:
            try:
                if str(ROOT) not in sys.path:
                    sys.path.insert(0, str(ROOT))
                from kitchen import log_health  # noqa: PLC0415
                log_health.append_jsonl(self.event_log, event, chain=False, fsync=True)
            except Exception:  # noqa: BLE001
                pass

    def check_once(self) -> dict:
        ts = float(self.clock())
        self.checks += 1
        pids = self.app_pids_fn()
        state = {"ts": ts, "check": self.checks, "app_pids": pids,
                 "action": "running" if pids else "dead", "restarted": False}
        if pids:
            self.consecutive_dead = 0
            self.backoff_sec = 0.0
            self.next_attempt_ts = 0.0
            self.last_action = "running"
            self.last_check = state
            self._persist()
            return state

        launcher_active = self.launcher_active_fn() if self.check_launcher else True
        state["launcher_active"] = launcher_active
        if not launcher_active:
            # 维护态：power_bench/deploy 有意停掉 launcher，不抢着拉起
            self.consecutive_dead = 0
            self.last_action = "skip_launcher_inactive"
            state["action"] = self.last_action
            self.last_check = state
            self._persist(event={"ts": ts, "event": self.last_action})
            return state

        self.consecutive_dead += 1
        if self.consecutive_dead < self.dead_threshold:
            self.last_action = "observe_dead"
            state["action"] = self.last_action
            self.last_check = state
            self._persist()
            return state
        if ts < self.next_attempt_ts:
            self.last_action = "skip_backoff"
            state["action"] = self.last_action
            state["retry_in_sec"] = round(self.next_attempt_ts - ts, 1)
            self.last_check = state
            self._persist()
            return state

        if self.dry_run:
            self.last_action = "would_restart"
            state["action"] = self.last_action
            self.last_check = state
            self._persist()
            return state

        lock = self.clean_lock_fn()
        state["stale_lock"] = lock
        if lock.get("removed"):
            self.stale_lock_cleanups += 1
        try:
            res = self.restart_fn() or {}
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "method": "exception",
                   "error": f"{type(e).__name__}: {e}"[:200]}
        state["restart_result"] = res
        now_pids = self.app_pids_fn()
        ok = bool(res.get("ok")) and bool(now_pids)
        if not res.get("ok") and now_pids:
            ok = True
        state["app_pids_after"] = now_pids
        state["restarted"] = ok
        if ok:
            self.restarts += 1
            self.consecutive_dead = 0
            self.backoff_sec = 0.0
            self.next_attempt_ts = 0.0
            self.last_action = "restarted"
        else:
            self.failures += 1
            self.backoff_sec = (self.backoff_base if self.backoff_sec <= 0
                                else min(self.backoff_max, self.backoff_sec * 2))
            self.next_attempt_ts = ts + self.backoff_sec
            self.last_action = "restart_failed"
            state["backoff_sec"] = self.backoff_sec
        state["action"] = self.last_action
        rec = {"ts": ts, "action": self.last_action, "ok": ok,
               "method": res.get("method"), "pids_after": now_pids,
               "stale_lock_removed": bool(lock.get("removed")),
               "backoff_sec": self.backoff_sec}
        self.history.append(rec)
        self.last_check = state
        self._persist(event={"event": "watchdog", **rec})
        return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="灶灵板端 App 看门狗")
    ap.add_argument("--loop", action="store_true", help="持续运行（systemd 用）")
    ap.add_argument("--once", action="store_true", help="检查一次（默认）")
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--max-checks", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "data" / "board_watchdog.json"))
    ap.add_argument("--event-log", default=str(ROOT / "data" / "board_watchdog.jsonl"))
    ap.add_argument("--app-pattern", default="kitchen_agent/main.py")
    ap.add_argument("--proc-root", default="/proc")
    ap.add_argument("--busy-lock", default=DEFAULT_BUSY_LOCK)
    ap.add_argument("--launcher-service", default="launcher.service")
    ap.add_argument("--dead-threshold", type=int, default=1)
    ap.add_argument("--backoff-base", type=float, default=5.0)
    ap.add_argument("--backoff-max", type=float, default=60.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check-launcher", action="store_true", default=True)
    ap.add_argument("--ignore-launcher-state", action="store_true",
                    help="即使 launcher inactive 也尝试拉起（测试用）")
    args = ap.parse_args(argv)
    wd = Watchdog(out_path=Path(args.out), event_log=Path(args.event_log),
                  app_pattern=args.app_pattern, proc_root=Path(args.proc_root),
                  busy_lock=Path(args.busy_lock), launcher_service=args.launcher_service,
                  dry_run=args.dry_run, dead_threshold=args.dead_threshold,
                  backoff_base=args.backoff_base, backoff_max=args.backoff_max,
                  check_launcher=not args.ignore_launcher_state)
    stop = {"flag": False}

    def _sig(_s, _f):
        stop["flag"] = True

    try:
        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)
    except Exception:  # noqa: BLE001
        pass
    n = 0
    while not stop["flag"]:
        st = wd.check_once()
        n += 1
        if not args.loop:
            print(json.dumps(st, ensure_ascii=False))
            return 0 if st.get("app_pids") or st.get("restarted") or args.dry_run else 1
        if args.max_checks and n >= args.max_checks:
            break
        remaining = max(0.1, args.interval)
        while remaining > 0 and not stop["flag"]:
            step = min(1.0, remaining)
            time.sleep(step)
            remaining -= step
    return 0


if __name__ == "__main__":
    raise SystemExit(main())