#!/usr/bin/env python3
"""板到当天 preflight 采集器（F2 硬件参与证据 / W2 板上数字的前置检查）。

设计目标：板到后一条命令把「设备信息 + 资源 + 时钟 + MAP 验权 + busy 锁 + 运行时」
采成结构化 JSON（data/board_evidence.json），作为「板子真的在看/判/喊」的原始证据，
而不是口头声明。在 Mac（dev-host）上跑同样安全：板专属项如实标 SKIP，不失败。

只用标准库（板上不一定有 pytest/yaml；本脚本不依赖 kitchen 包）。
用法：
  python3 scripts/board_preflight.py [--env-file ~/.config/kitchen-agent/map.env]
                                     [--output data/board_evidence.json]
退出码：0 无 FAIL（可带 WARN/SKIP）；1 有 FAIL；2 参数/写盘错误。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import re
import socket
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "board_evidence.json"
MAP_DEFAULT_BASE = "https://api.modelbest.cn/v1"
MAIXAPP = Path("/maixapp/modelbest")


def parse_meminfo(text: str) -> dict:
    """解析 /proc/meminfo → {'total_mb': float, 'avail_mb': float}（缺项为 None）。"""
    vals = {}
    for line in text.splitlines():
        m = re.match(r"^(\w+):\s+(\d+)\s+kB", line)
        if not m:
            continue
        kb = float(m.group(2))
        vals[m.group(1)] = round(kb / 1024.0, 1)
    total = vals.get("MemTotal")
    avail = vals.get("MemAvailable")
    if avail is None:                      # 老内核无 MemAvailable：退回 Free+Buffers+Cached
        parts = [vals.get(k, 0.0) for k in ("MemFree", "Buffers", "Cached")]
        avail = round(sum(parts), 1) if any(parts) else None
    return {"total_mb": total, "avail_mb": avail}


def classify_memory(avail_mb: float | None) -> tuple[str, str]:
    if avail_mb is None:
        return "SKIP", "无 /proc/meminfo（非 Linux 或容器屏蔽）"
    if avail_mb >= 150:
        return "PASS", f"可用 {avail_mb:.0f} MB"
    if avail_mb >= 100:
        return "WARN", f"可用仅 {avail_mb:.0f} MB（<150 MB）"
    return "FAIL", f"可用仅 {avail_mb:.0f} MB（<100 MB，驻留进程必须精简）"


def classify_disk(free_mb: float) -> tuple[str, str]:
    if free_mb >= 100:
        return "PASS", f"剩余 {free_mb:.0f} MB"
    if free_mb >= 50:
        return "WARN", f"剩余仅 {free_mb:.0f} MB（<100 MB）"
    return "FAIL", f"剩余仅 {free_mb:.0f} MB（<50 MB）"


def classify_skew(sec: float) -> tuple[str, str]:
    if sec > 60:
        return "FAIL", f"时钟偏差 {sec:.1f}s（>60s，事件时间戳不可信）"
    if sec > 10:
        return "WARN", f"时钟偏差 {sec:.1f}s（>10s，建议先等 NTP）"
    return "PASS", f"时钟偏差 {sec:.1f}s"


def load_env_file(path: str | Path) -> dict:
    """把 KEY=VALUE 行注入 os.environ（跳过注释/空行；不覆盖已有环境变量）。"""
    loaded = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[len("export "):].strip()
        k, v = s.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        loaded[k] = v
        os.environ.setdefault(k, v)
    return loaded


def _is_board() -> bool:
    if MAIXAPP.exists() or Path("/maixapp").exists():
        return True
    if importlib.util.find_spec("maix") is not None:
        return True
    return platform.system() == "Linux" and platform.machine() in ("riscv64", "aarch64")


def _check(cid: str, title: str, status: str, detail: str) -> dict:
    return {"id": cid, "title": title, "status": status, "detail": detail}


def _http_date_skew(url: str, timeout: float = 6.0) -> tuple[float | None, str]:
    req = urllib.request.Request(url, method="GET")
    date_hdr = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            date_hdr = r.headers.get("Date")
    except urllib.error.HTTPError as e:
        # 401/403 也带 Date 头：取时间不受验权结果影响
        date_hdr = e.headers.get("Date") if e.headers else None
        if not date_hdr:
            return None, f"HTTP {e.code}（无 Date 头）"
    except Exception as e:                 # noqa: BLE001 — 网络失败如实记录
        return None, f"{type(e).__name__}: {e}"
    if not date_hdr:
        return None, "响应无 Date 头"
    try:
        srv = parsedate_to_datetime(date_hdr)
        if srv.tzinfo is None:
            srv = srv.replace(tzinfo=timezone.utc)
        return abs(time.time() - srv.timestamp()), date_hdr
    except Exception as e:                 # noqa: BLE001
        return None, f"Date 解析失败 {e}"


def _map_auth_check(key: str, base: str, model: str) -> tuple[str, str]:
    base = (base or MAP_DEFAULT_BASE).strip().rstrip("/")
    url = base if base.endswith("/models") else (
        base[:-len("/chat/completions")] + "/models"
        if base.endswith("/chat/completions") else base + "/models")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
            ids = [str(x.get("id", "")) for x in body.get("data", [])
                   if isinstance(x, dict)]
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return "FAIL", f"MAP 验权失败 HTTP {e.code}（Key 无效/未授权）"
        return "WARN", f"MAP /models HTTP {e.code}"
    except Exception as e:                 # noqa: BLE001
        return "WARN", f"MAP 不可达：{type(e).__name__}: {e}"
    if model and model not in ids:
        return "WARN", (f"Key 可用（{len(ids)} 个模型）但未列出 "
                        f"{model}（检查可见范围/拼写）")
    tail = f"含目标模型 {model}" if model in ids else "未指定 MAP_MODEL"
    return "PASS", f"Key 有效，{len(ids)} 个模型，{tail}"


def run_checks(env_file: str | None = None) -> dict:
    if env_file:
        load_env_file(env_file)
    board = _is_board()
    checks: list[dict] = []
    sysname, mach = platform.system(), platform.machine()
    checks.append(_check("host", "主机身份",
                         "PASS" if board else "SKIP",
                         f"{sysname} {platform.release()} · {mach} · "
                         f"{'board' if board else 'dev-host（非板端，结论不算板端验收）'}"))

    py = platform.python_version()
    ok_py = sys.version_info >= (3, 8)
    checks.append(_check("python", "Python 版本",
                         "PASS" if ok_py else "FAIL",
                         f"{py}" + ("" if ok_py else "（需要 ≥3.8）")))

    has_yaml = importlib.util.find_spec("yaml") is not None
    checks.append(_check("pyyaml", "PyYAML（env/*.yaml 需要）",
                         "PASS" if has_yaml else ("FAIL" if board else "WARN"),
                         "已安装" if has_yaml else
                         "缺失：pip install pyyaml（或用项目 Python 解释器）"))

    # 内存
    mem = {}
    mp = Path("/proc/meminfo")
    if mp.exists():
        try:
            mem = parse_meminfo(mp.read_text(encoding="utf-8", errors="replace"))
        except Exception:                 # noqa: BLE001
            mem = {}
    st, detail = classify_memory(mem.get("avail_mb"))
    if st == "PASS":
        detail += f" / 共 {mem.get('total_mb')} MB"
    checks.append(_check("memory", "可用内存", st, detail))

    # 磁盘
    disk_target = MAIXAPP if MAIXAPP.exists() else Path("/")
    try:
        free_mb = shutil.disk_usage(disk_target).free / (1024 * 1024)
        st, detail = classify_disk(free_mb)
        checks.append(_check("disk", "磁盘余量", st, f"{disk_target} · {detail}"))
    except Exception as e:                # noqa: BLE001
        checks.append(_check("disk", "磁盘余量", "WARN", f"无法读取：{e}"))

    # busy 锁目录（板专属）
    run_dir = MAIXAPP / "run"
    if run_dir.exists():
        busy = run_dir / "busy"
        if busy.exists():
            checks.append(_check("busy_lock", "设备忙碌锁", "WARN",
                                 f"{busy} 已存在（确认是否别的应用占用）"))
        elif os.access(run_dir, os.W_OK):
            probe = run_dir / f".preflight.{os.getpid()}"
            try:
                probe.write_text(str(os.getpid()))
                probe.unlink()
                checks.append(_check("busy_lock", "设备忙碌锁", "PASS",
                                     f"{run_dir} 可写（probe 已清理）"))
            except Exception as e:        # noqa: BLE001
                checks.append(_check("busy_lock", "设备忙碌锁", "FAIL",
                                     f"写入失败：{e}"))
        else:
            checks.append(_check("busy_lock", "设备忙碌锁", "FAIL",
                                 f"{run_dir} 不可写"))
    else:
        checks.append(_check("busy_lock", "设备忙碌锁", "SKIP",
                             f"{run_dir} 不存在（非板端）"))

    # 时钟 / 网络（一次请求同时给 Date 头）
    base = os.environ.get("MAP_API_BASE", MAP_DEFAULT_BASE)
    models_url = (base.rstrip("/") + "/models"
                  if not base.rstrip("/").endswith("/models") else base.rstrip("/"))
    if base.rstrip("/").endswith("/chat/completions"):
        models_url = base.rstrip("/")[:-len("/chat/completions")] + "/models"
    skew, raw = _http_date_skew(models_url)
    if skew is None:
        checks.append(_check("clock", "时钟同步", "WARN", f"无法取标准时间：{raw}"))
    else:
        st, detail = classify_skew(skew)
        checks.append(_check("clock", "时钟同步", st, detail))

    # MAP Key 验权
    key = (os.environ.get("MAP_API_KEY")
           or os.environ.get("MODELBEST_API_KEY") or "").strip()
    if not key:
        checks.append(_check("map_auth", "MAP Key 验权",
                             "FAIL" if board else "SKIP",
                             "未设置 MAP_API_KEY / MODELBEST_API_KEY"))
    else:
        st, detail = _map_auth_check(key, base, os.environ.get("MAP_MODEL", ""))
        checks.append(_check("map_auth", "MAP Key 验权", st, detail))

    # 运行 profile
    env_val = os.environ.get("KITCHEN_ENV", "")
    if not env_val:
        st, detail = ("WARN", "KITCHEN_ENV 未设置（默认 dev）") if board else (
            "SKIP", "未设置（dev 默认）")
        checks.append(_check("kitchen_env", "KITCHEN_ENV", st, detail))
    else:
        st = "PASS"
        detail = f"KITCHEN_ENV={env_val}"
        if board and env_val == "dev":
            st, detail = "WARN", "板端仍用 dev profile（应为 qa/prod）"
        checks.append(_check("kitchen_env", "KITCHEN_ENV", st, detail))

    # 板端运行时/相机痕迹
    if board:
        has_maix = importlib.util.find_spec("maix") is not None
        vids = sorted(Path("/dev").glob("video*"))
        st = "PASS" if (has_maix or vids) else "WARN"
        checks.append(_check("runtime", "板端运行时/相机", st,
                             f"maix 模块={'有' if has_maix else '无'}；"
                             f"/dev/video*={len(vids)} 个"))
    else:
        checks.append(_check("runtime", "板端运行时/相机", "SKIP",
                             "非板端，无法验证 AX_POOL/设备独占"))

    counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for c in checks:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    return {
        "schema": 1,
        "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hostkind": "board" if board else "dev-host",
        "hostname": socket.gethostname(),
        "platform": f"{sysname} {platform.release()} {mach}",
        "python": py,
        "map_env_file": bool(env_file),
        "checks": checks,
        "counts": counts,
        "ok": counts["FAIL"] == 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="board-day preflight evidence collector")
    ap.add_argument("--env-file", default=None,
                    help="加载 KEY=VALUE（如 ~/.config/kitchen-agent/map.env）")
    ap.add_argument("--output", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    rep = run_checks(args.env_file)
    out = Path(args.output)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    except Exception as e:                # noqa: BLE001
        print(f"写盘失败：{e}", file=sys.stderr)
        return 2
    for c in rep["checks"]:
        print(f"[{c['status']:4}] {c['id']:12} {c['title']} — {c['detail']}")
    print(f"BOARD_PREFLIGHT: {'PASS' if rep['ok'] else 'FAIL'} "
          f"({rep['hostkind']} · {rep['counts']}) -> {out}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())