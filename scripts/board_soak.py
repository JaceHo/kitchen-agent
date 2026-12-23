#!/usr/bin/env python3
"""灶灵 ZaoLing · 板端长稳 soak 采样器（W6 成熟度证据）。

监控模式（默认，建议板端与生产 App 同跑）：
  每 interval 秒采样一次：MemAvailable、App 进程 RSS/HWM、CPU 负载、温度、
  磁盘余量、audit/events 日志增长、最近巡检时间（是否停摆）、管理台 8770 健康与延迟、
  App 进程 PID 变化（是否被重启/崩溃）。
  输出：
    - JSONL 明细（--jsonl）
    - 可复算聚合 JSON（--out，每次采样后更新，中断/到时也会收尾）
用法（板端）：
  python3 scripts/board_soak.py --duration 300 --interval 5 \
      --out /maixapp/zaoling/data/board_soak.json \
      --jsonl /maixapp/zaoling/data/board_soak.jsonl
  # 24h 长稳：--duration 86400（或 0 持续到 SIGTERM）
边界：只读采样，不改配置、不发通知、不抢相机/音频；不能替代真实厨房场景评测。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import platform
import re
import signal
import socket
import statistics
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return default


def parse_meminfo(text: str) -> dict:
    vals: dict[str, float] = {}
    for line in text.splitlines():
        m = re.match(r"^(\w+):\s*(\d+)\s*kB", line)
        if m:
            vals[m.group(1)] = float(m.group(2))
    avail = vals.get("MemAvailable")
    if avail is None:
        avail = sum(vals.get(k, 0.0) for k in ("MemFree", "Buffers", "Cached"))
    return {
        "mem_total_mb": round(vals.get("MemTotal", 0.0) / 1024.0, 1),
        "mem_free_mb": round(vals.get("MemFree", 0.0) / 1024.0, 1),
        "mem_avail_mb": round(avail / 1024.0, 1),
    }


def parse_pid_status(text: str) -> dict:
    out: dict[str, int | str] = {}
    for line in text.splitlines():
        if line.startswith("Name:"):
            out["name"] = line.split(":", 1)[1].strip()
            continue
        m = re.match(r"^(VmRSS|VmHWM|VmSize|Threads):\s*(\d+)", line)
        if m:
            out[m.group(1)] = int(m.group(2))
    return {
        "rss_mb": round(out.get("VmRSS", 0) / 1024.0, 1) if "VmRSS" in out else None,
        "hwm_mb": round(out.get("VmHWM", 0) / 1024.0, 1) if "VmHWM" in out else None,
        "threads": int(out.get("Threads", 0)) if "Threads" in out else None,
    }


def find_pids(proc_root: Path, pattern: str) -> list[int]:
    pids: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except Exception:  # noqa: BLE001
        return pids
    for ent in entries:
        if not ent.name.isdigit():
            continue
        try:
            cmd = (ent / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            continue
        if pattern in cmd:
            pids.append(int(ent.name))
    return sorted(pids)


def read_thermal(thermal_root: Path = Path("/sys/class/thermal")) -> float | None:
    vals: list[float] = []
    try:
        for z in thermal_root.glob("thermal_zone*/temp"):
            try:
                raw = float(z.read_text(encoding="utf-8").strip())
            except Exception:  # noqa: BLE001
                continue
            # 常见 millidegree；极小值按摄氏度处理
            vals.append(raw / 1000.0 if raw > 200 else raw)
    except Exception:  # noqa: BLE001
        pass
    return round(max(vals), 2) if vals else None


def disk_free_mb(path: str | Path) -> float | None:
    try:
        st = os.statvfs(str(path))
        return round(st.f_bavail * st.f_frsize / (1024.0 * 1024.0), 1)
    except Exception:  # noqa: BLE001
        return None


def _tail_json_lines(path: Path, max_bytes: int = 65536) -> list[dict]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                raw = f.read()
                # 丢弃可能半截的首行
                lines = raw.splitlines()[1:]
            else:
                lines = f.read().splitlines()
        out = []
        for ln in lines[-20:]:
            try:
                obj = json.loads(ln.decode("utf-8", "replace"))
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:  # noqa: BLE001
                continue
        return out
    except Exception:  # noqa: BLE001
        return []


def latest_audit(audit_path: Path) -> dict:
    rows = _tail_json_lines(audit_path)
    patrol = [r for r in rows if r.get("kind") == "patrol"]
    last = patrol[-1] if patrol else (rows[-1] if rows else {})
    return {
        "last_audit_ts": last.get("ts"),
        "last_audit_risk": ((last.get("meta") or {}).get("risk")
                            if last.get("kind") == "patrol" else None),
        "last_audit_kind": last.get("kind"),
    }


def http_probe(url: str, timeout: float = 5.0) -> dict:
    if not url:
        return {"ok": None, "status": None, "latency_ms": None}
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(200000).decode("utf-8", "replace")
            status = int(getattr(r, "status", 200))
        data = {}
        try:
            data = json.loads(body)
        except Exception:  # noqa: BLE001
            pass
        chain = data.get("chain") if isinstance(data, dict) else None
        return {
            "ok": 200 <= status < 300,
            "status": status,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "patrol_rounds": (data.get("patrol_rounds")
                              if isinstance(data, dict) else None),
            "chain_ok": (chain.get("ok")
                         if isinstance(chain, dict) else None),
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": None,
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "error": f"{type(e).__name__}: {e}"[:120]}


def sample_once(*, proc_root: Path = Path("/proc"),
                thermal_root: Path = Path("/sys/class/thermal"),
                app_pattern: str = "kitchen_agent/main.py",
                audit_path: Path = ROOT / "data" / "audit.jsonl",
                events_path: Path | None = None,
                console_url: str = "",
                now: float | None = None) -> dict:
    ts = float(now if now is not None else time.time())
    mem = parse_meminfo(_read(proc_root / "meminfo"))
    uptime_raw = _read(proc_root / "uptime").split()
    uptime = float(uptime_raw[0]) if uptime_raw else None
    load = os.getloadavg() if hasattr(os, "getloadavg") else (None, None, None)
    pids = find_pids(proc_root, app_pattern)
    pid = pids[0] if pids else None
    app = {"pid": pid, "rss_mb": None, "hwm_mb": None, "threads": None}
    if pid is not None:
        app.update(parse_pid_status(_read(proc_root / str(pid) / "status")))
    audit_meta = latest_audit(audit_path)
    events_path = events_path or audit_path.with_name("events.jsonl")
    try:
        audit_bytes = audit_path.stat().st_size
    except Exception:  # noqa: BLE001
        audit_bytes = None
    try:
        events_bytes = events_path.stat().st_size
    except Exception:  # noqa: BLE001
        events_bytes = None
    last_ts = audit_meta.get("last_audit_ts")
    audit_age = round(max(0.0, ts - float(last_ts)), 1) if isinstance(last_ts, (int, float)) else None
    return {
        "ts": round(ts, 3),
        "iso": dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds"),
        "uptime_sec": round(uptime, 1) if uptime is not None else None,
        "mem": mem,
        "load": [round(x, 2) if x is not None else None for x in load],
        "thermal_c": read_thermal(thermal_root),
        "disk_free_mb": disk_free_mb(ROOT if (ROOT / "data").exists() else "/"),
        "app": app,
        "audit": {**audit_meta, "age_sec": audit_age,
                  "bytes": audit_bytes, "events_bytes": events_bytes},
        "console": http_probe(console_url) if console_url else {"ok": None},
    }


def _pctl(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    ys = sorted(xs)
    if len(ys) == 1:
        return round(ys[0], 2)
    pos = (len(ys) - 1) * q
    lo = int(math.floor(pos))
    hi = min(len(ys) - 1, lo + 1)
    f = pos - lo
    return round(ys[lo] * (1 - f) + ys[hi] * f, 2)


def summarize(samples: list[dict], *, hostkind: str = "unknown",
              host: str | None = None, stale_sec: float = 180.0,
              mem_floor_mb: float = 50.0) -> dict:
    samples = [s for s in samples if isinstance(s, dict)]
    if not samples:
        return {"schema": 1, "ok": False, "verdict": "NO_DATA", "samples": 0}
    ts = [float(s.get("ts")) for s in samples if isinstance(s.get("ts"), (int, float))]
    avail = [s["mem"]["mem_avail_mb"] for s in samples
             if isinstance(s.get("mem"), dict) and s["mem"].get("mem_avail_mb") is not None]
    rss = [s["app"].get("rss_mb") for s in samples
           if isinstance(s.get("app"), dict) and s["app"].get("rss_mb") is not None]
    hwm = [s["app"].get("hwm_mb") for s in samples
           if isinstance(s.get("app"), dict) and s["app"].get("hwm_mb") is not None]
    thermal = [s.get("thermal_c") for s in samples if s.get("thermal_c") is not None]
    console_lat = [s["console"].get("latency_ms") for s in samples
                   if isinstance(s.get("console"), dict)
                   and s["console"].get("ok") is not None
                   and s["console"].get("latency_ms") is not None]
    app_ok = [bool(s.get("app", {}).get("pid")) for s in samples]
    pids: list[int] = []
    restarts = 0
    stale_samples = 0
    console_failures = 0
    for s in samples:
        pid = (s.get("app") or {}).get("pid")
        if pid:
            if pids and pid != pids[-1]:
                restarts += 1
            if not pids or pid != pids[-1]:
                pids.append(pid)
        age = (s.get("audit") or {}).get("age_sec")
        if age is not None and age > stale_sec:
            stale_samples += 1
        con = s.get("console") or {}
        if con.get("ok") is False:
            console_failures += 1
    a0 = samples[0].get("audit") or {}
    a1 = samples[-1].get("audit") or {}
    audit_growth = None
    if isinstance(a0.get("bytes"), int) and isinstance(a1.get("bytes"), int):
        audit_growth = round((a1["bytes"] - a0["bytes"]) / 1024.0, 2)
    events_growth = None
    if isinstance(a0.get("events_bytes"), int) and isinstance(a1.get("events_bytes"), int):
        events_growth = round((a1["events_bytes"] - a0["events_bytes"]) / 1024.0, 2)
    duration = round(max(ts) - min(ts), 2) if ts else None
    verdict = "PASS"
    reasons = []
    if duration is not None and duration < 300:
        # 短测给 SMOKE，避免把 1–4 分钟采样冒充 24h 长稳
        verdict = "SMOKE"
        reasons.append("duration<300s（仅短测烟测，不是 24h 长稳）")
    if restarts > 0:
        verdict = "WARN"
        reasons.append(f"app_restarts={restarts}")
    if stale_samples > 0:
        verdict = "WARN"
        reasons.append(f"stale_audit_samples={stale_samples}")
    if console_failures > 0:
        verdict = "WARN"
        reasons.append(f"console_failures={console_failures}")
    if avail and min(avail) < mem_floor_mb:
        verdict = "FAIL"
        reasons.append(f"mem_avail_min_mb={min(avail)}<{mem_floor_mb}")
    return {
        "schema": 1,
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": host or socket.gethostname(),
        "hostkind": hostkind,
        "ok": verdict in ("PASS", "SMOKE"),
        "verdict": verdict,
        "reasons": reasons,
        "samples": len(samples),
        "duration_sec": duration,
        "start_ts": min(ts) if ts else None,
        "end_ts": max(ts) if ts else None,
        "app": {
            "alive_samples": sum(app_ok),
            "distinct_pids": pids,
            "restarts": restarts,
            "rss_mb": {"min": round(min(rss), 1) if rss else None,
                       "p50": _pctl(rss, 0.5), "max": round(max(rss), 1) if rss else None},
            "hwm_mb_max": round(max(hwm), 1) if hwm else None,
        },
        "memory": {
            "mem_avail_mb": {"min": min(avail) if avail else None,
                             "p50": _pctl(avail, 0.5),
                             "max": max(avail) if avail else None},
            "mem_floor_mb": mem_floor_mb,
        },
        "thermal_c_max": max(thermal) if thermal else None,
        "console": {
            "probed": bool(console_lat),
            "failures": console_failures,
            "latency_ms": {"p50": _pctl(console_lat, 0.5),
                           "max": round(max(console_lat), 1) if console_lat else None},
        },
        "audit": {
            "stale_samples": stale_samples,
            "stale_sec": stale_sec,
            "audit_bytes_growth_kb": audit_growth,
            "events_bytes_growth_kb": events_growth,
            "first_age_sec": a0.get("age_sec"),
            "last_age_sec": a1.get("age_sec"),
            "last_risk": a1.get("last_audit_risk"),
        },
    }


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def run_soak(*, duration: float, interval: float, out_path: Path, jsonl_path: Path,
             app_pattern: str, audit_path: Path, console_url: str,
             stale_sec: float = 180.0, max_samples: int = 0,
             mem_floor_mb: float = 50.0,
             proc_root: Path = Path("/proc"),
             thermal_root: Path = Path("/sys/class/thermal"),
             sleep_fn=time.sleep, now_fn=time.time) -> dict:
    hostkind = "board" if (Path("/maixapp").exists() or platform.machine() in ("aarch64", "riscv64")) else "dev"
    samples: list[dict] = []
    stop = {"flag": False}

    def _sig(_signum, _frame):
        stop["flag"] = True

    try:
        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)
    except Exception:  # noqa: BLE001
        pass
    out_path.parent.mkdir(parents=True, exist_ok=True)
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    started = now_fn()
    last_summary_write = 0.0
    while not stop["flag"]:
        s = sample_once(proc_root=proc_root, thermal_root=thermal_root,
                        app_pattern=app_pattern, audit_path=audit_path,
                        console_url=console_url, now=now_fn())
        samples.append(s)
        with jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
        if max_samples and len(samples) >= max_samples:
            break
        if duration and (now_fn() - started) >= duration:
            break
        if now_fn() - last_summary_write >= max(5.0, interval):
            _write_json(out_path, summarize(samples, hostkind=hostkind, stale_sec=stale_sec,
                                            mem_floor_mb=mem_floor_mb))
            last_summary_write = now_fn()
        # 可被 SIGTERM 打断的 sleep：分片等待
        remaining = interval
        while remaining > 0 and not stop["flag"]:
            step = min(1.0, remaining)
            sleep_fn(step)
            remaining -= step
            if duration and (now_fn() - started) >= duration:
                stop["flag"] = True
                break
    summary = summarize(samples, hostkind=hostkind, stale_sec=stale_sec,
                        mem_floor_mb=mem_floor_mb)
    _write_json(out_path, summary)
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="灶灵板端长稳 soak 采样器")
    ap.add_argument("--duration", type=float, default=300.0,
                    help="采样时长秒；0=持续到 SIGTERM")
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--out", default=str(ROOT / "data" / "board_soak.json"))
    ap.add_argument("--jsonl", default=str(ROOT / "data" / "board_soak.jsonl"))
    ap.add_argument("--app-pattern", default="kitchen_agent/main.py")
    ap.add_argument("--audit", default=str(ROOT / "data" / "audit.jsonl"))
    ap.add_argument("--console-url", default="http://127.0.0.1:8770/api/dashboard")
    ap.add_argument("--mem-floor-mb", type=float, default=50.0,
                    help="可用内存告警下限（447MB 板带相机常驻基线约 80MB）")
    ap.add_argument("--no-http", action="store_true")
    ap.add_argument("--stale-sec", type=float, default=180.0)
    ap.add_argument("--max-samples", type=int, default=0)
    args = ap.parse_args(argv)
    res = run_soak(duration=args.duration, interval=args.interval,
                   out_path=Path(args.out), jsonl_path=Path(args.jsonl),
                   app_pattern=args.app_pattern, audit_path=Path(args.audit),
                   console_url="" if args.no_http else args.console_url,
                   mem_floor_mb=args.mem_floor_mb,
                   stale_sec=args.stale_sec, max_samples=args.max_samples)
    print(json.dumps({k: res.get(k) for k in
                      ("verdict", "samples", "duration_sec", "reasons")},
                     ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())