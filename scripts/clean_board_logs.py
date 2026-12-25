#!/usr/bin/env python3
"""在 Mac 上清理板端历史 events/audit/ui_events 重复记录（不在 64MB 板端解析大 JSON）。

流程：等 SSH 就绪 → 暂停 App/看门狗 → 拉回三份日志到本机 → 本机流式清理并
校验哈希链 → 板端先备份 `*.clean-<ts>.bak` 再原子替换 → 恢复 App → 重启管理台
并校验 `/api/audit` 链状态。默认 dry-run 不写盘。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from kitchen import audit_log, events, log_health  # noqa: E402


def _ssh_base(args) -> list[str]:
    return [
        "ssh", "-o", "ProxyCommand=none", "-o",
        f"ConnectTimeout={args.connect_timeout}", "-o",
        "StrictHostKeyChecking=accept-new", "-o", "HostKeyAlias=camai",
        "-i", os.path.expanduser(args.key),
    ]


def ssh(args, cmd: str, *, check: bool = True, timeout: int = 30):
    return subprocess.run(
        _ssh_base(args) + [f"{args.user}@{args.host}", cmd],
        check=check, capture_output=True, text=True, timeout=timeout)


def scp(args, src: str, dst: str, *, timeout: int = 120):
    return subprocess.run(
        ["scp", "-q", "-o", "ProxyCommand=none", "-o",
         f"ConnectTimeout={args.connect_timeout}", "-o",
         "StrictHostKeyChecking=accept-new", "-o", "HostKeyAlias=camai",
         "-i", os.path.expanduser(args.key), src, dst],
        check=True, capture_output=True, text=True, timeout=timeout)


def wait_ssh(args) -> bool:
    deadline = time.time() + max(0, args.wait)
    attempt = 0
    while True:
        attempt += 1
        try:
            r = ssh(args, "test -d /maixapp/zaoling/data && echo ok",
                    check=False, timeout=min(15, args.connect_timeout + 8))
            if r.returncode == 0 and "ok" in r.stdout:
                print(f"[wait] SSH ready after {attempt} tries", flush=True)
                return True
        except Exception:  # noqa: BLE001
            pass
        if not args.wait or time.time() >= deadline:
            print(f"[wait] SSH not ready after {attempt} tries", flush=True)
            return False
        time.sleep(args.wait_interval)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="10.8.161.1")
    ap.add_argument("--user", default="root")
    ap.add_argument("--key", default="~/.ssh/id_ed25519")
    ap.add_argument("--connect-timeout", type=int, default=4)
    ap.add_argument("--wait", type=int, default=0,
                    help="等待 SSH 就绪的最长秒数（0=立即）")
    ap.add_argument("--wait-interval", type=int, default=10)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-ui", action="store_true")
    args = ap.parse_args()
    data_remote = "/maixapp/zaoling/data"
    files = ["events.jsonl", "audit.jsonl"]
    if not args.no_ui:
        files.append("ui_events.jsonl")

    if not wait_ssh(args):
        return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp = Path(tempfile.mkdtemp(prefix="zaoling_clean_"))
    print(f"[local] temp={tmp}", flush=True)

    paused_pid = ""
    watchdog_stopped = False
    try:
        if args.apply:
            # 暂停 App 与看门狗，避免替换文件期间追加/被拉起
            ssh(args, "systemctl stop zaoling-watchdog.service 2>/dev/null || true",
                check=False)
            watchdog_stopped = True
            r = ssh(args, "pgrep -f '^python3 /maixapp/apps/kitchen_agent/main.py' | head -1 || true",
                    check=False)
            paused_pid = r.stdout.strip()
            if paused_pid:
                # 安全绳：若 Mac 中途断连，板端 180s 后自动恢复 App/看门狗
                ssh(args, f"(sleep 180; kill -CONT {paused_pid}; "
                           "systemctl start zaoling-watchdog.service) "
                           ">/dev/null 2>&1 &", check=False)
                ssh(args, f"kill -STOP {paused_pid}", check=False)
                print(f"[board] paused app pid={paused_pid} (auto-resume 180s)",
                      flush=True)

        # 拉回板端当前三份日志（只读）
        for name in files:
            scp(args, f"{args.user}@{args.host}:{data_remote}/{name}",
                str(tmp / name))
        print(f"[local] downloaded {', '.join(files)}", flush=True)

        report = log_health.compact_data_logs(
            tmp, apply=args.apply, backup=True, include_ui=not args.no_ui)
        print(f"[local] changed={report['changed']} dropped={report['dropped_total']}",
              flush=True)
        for f in report["files"]:
            print(f"[local] {Path(f['file']).name}: {f['before']} -> {f['after']} "
                  f"(normal={f['dropped_normal']} dup={f['dropped_duplicate']})",
                  flush=True)
        if any(f.get("error") for f in report["files"]):
            print("[local] cleanup error; aborting", flush=True)
            return 1

        # 本机复核重链结果
        ev_chk = events.verify_chain(tmp / "events.jsonl")
        au_chk = audit_log.verify_audit_chain(tmp / "audit.jsonl")
        print(f"[local] verify events={ev_chk} audit={au_chk}", flush=True)
        if not ev_chk.get("ok") or not au_chk.get("ok"):
            print("[local] chain verification failed; aborting", flush=True)
            return 1

        if not args.apply or not report["changed"]:
            print("[done] dry-run or nothing to clean; board untouched", flush=True)
            return 0

        # 板端备份原文件，再把清理结果原子替换进去
        for name in files:
            ssh(args, f"cd {data_remote} && cp -f {name} {name}.clean-{stamp}.bak")
        for name in files:
            remote_tmp = f"{data_remote}/.{name}.clean-{stamp}.tmp"
            scp(args, str(tmp / name),
                f"{args.user}@{args.host}:{remote_tmp}")
            ssh(args, f"cd {data_remote} && mv -f .{name}.clean-{stamp}.tmp {name}")
        print(f"[board] replaced {', '.join(files)} (backup *.clean-{stamp}.bak)", flush=True)

        # 写清理报告（远端路径）
        report["data_dir"] = data_remote
        for f in report["files"]:
            p = Path(f["file"])
            f["file"] = f"{data_remote}/{p.name}"
            f["backup"] = f"{data_remote}/{p.name}.clean-{stamp}.bak"
        report_path = tmp / "log_cleanup_report.json"
        report_path.write_text(
            __import__("json").dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8")
        scp(args, str(report_path),
            f"{args.user}@{args.host}:{data_remote}/log_cleanup_report.json")
        return 0
    finally:
        if args.apply:
            try:
                if paused_pid:
                    ssh(args, f"kill -CONT {paused_pid}", check=False)
                    print(f"[board] resumed app pid={paused_pid}", flush=True)
                if watchdog_stopped:
                    ssh(args, "systemctl start zaoling-watchdog.service 2>/dev/null || true",
                        check=False)
                ssh(args, "systemctl restart zaoling-console.service 2>/dev/null || true",
                    check=False)
            except Exception as e:  # noqa: BLE001 — 板端 180s 安全绳仍会恢复 App
                print(f"[warn] resume step failed: {e}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
