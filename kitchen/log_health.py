#!/usr/bin/env python3
"""JSONL 日志抗断电加固与损坏自愈。

背景（2026-12-25 板端实测）：
- 硬断电/重启后 `audit.jsonl`、`events.jsonl`、`ui_events.jsonl`、
  `experience_log.jsonl` 中出现整段 `\\x00` 空洞（已分配但未落盘的块），
  管理台审计链报 `bad_json`、记录总数对不上；
- 根因：追加写入只 `flush()`（甚至未 flush），没有 `fsync()`，且写入前
  每次整文件读取（几 MB）既慢又放大掉电窗口。

本模块提供两件事（单一真源）：
1. `append_jsonl()`：跨进程文件锁 + 只读末尾一行取 prev_hash + 完整行
   写入 + `flush()` + `os.fsync()`；链式日志与普通 JSONL 共用；
2. `repair_data_logs()`：启动时扫描 data/*.jsonl，把含 NUL / 截断坏行
   的文件原子重写（坏行剔除、NUL 剥离、链式文件重算后续 hash），原文件
   先完整备份为 `*.corrupt-<ts>.bak` 并写 `log_repair_report.json`。
   纯 `hash_mismatch`（无 NUL、无坏行的原地篡改）绝不自动重链，保留
   审计防篡改证据。
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path

# 已知哈希链日志（audit_log / experience_log / diet_log 同格式；events 同算法）
CHAINED_NAMES = {
    "audit.jsonl",
    "diet_log.jsonl",
    "experience_log.jsonl",
    "events.jsonl",
}
_REPORT_NAME = "log_repair_report.json"


def _canonical(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k not in ("prev_hash", "hash")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True)


def chain_hash(prev: str, entry: dict) -> str:
    return hashlib.sha256((prev + _canonical(entry)).encode("utf-8")).hexdigest()


def _lock_path(path: Path) -> Path:
    return path.with_name("." + path.name + ".lock")


@contextlib.contextmanager
def _file_lock(path: Path):
    """与数据文件同目录的持久锁文件（rename 修复后仍有效）。"""
    lp = _lock_path(path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "a+b") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _last_nonempty_line(f, size: int) -> bytes:
    """只读文件尾部，返回最后一个非空行（不整文件读取）。"""
    if size <= 0:
        return b""
    pos = size
    data = b""
    chunk = 65536
    while pos > 0:
        start = max(0, pos - chunk)
        f.seek(start)
        data = f.read(pos - start) + data
        pos = start
        stripped = data.rstrip(b"\r\n")
        if stripped:
            idx = stripped.rfind(b"\n")
            if idx >= 0 or pos == 0:
                return stripped[idx + 1:]
        if pos == 0:
            return b""
        if len(data) >= 8 * 1024 * 1024:      # 异常超长单行：放弃，按空链
            return b""
        chunk = min(chunk * 2, 8 * 1024 * 1024)
    return b""


def _last_hash_from_open(f, size: int) -> str:
    bline = _last_nonempty_line(f, size).replace(b"\x00", b"").strip()
    if not bline:
        return ""
    try:
        obj = json.loads(bline.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    val = obj.get("hash", "") if isinstance(obj, dict) else ""
    return val if isinstance(val, str) else ""


def append_jsonl(path: str | Path, entry: dict, *, chain: bool = False,
                 fsync: bool = True) -> dict:
    """线程/进程安全追加一行 JSON；chain=True 时串哈希链。

    与旧实现相比：
    - 用独立 `.lock` 文件串行（os.replace 修复不会绕过锁）；
    - 只读末尾一行取 prev_hash，不再每次整文件读取；
    - 完整一行一次写入后 flush + fsync，硬断电不再留下未落盘 NUL 块；
    - 旧文件末尾缺换行先补 `\\n`，坏尾行按空链续写（保持既有诚实语义）。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = dict(entry)
    if chain:
        rec.pop("prev_hash", None)
        rec.pop("hash", None)
    with _file_lock(p):
        with open(p, "a+b") as f:
            size = f.seek(0, os.SEEK_END)
            last_byte = b""
            if size > 0:
                f.seek(size - 1)
                last_byte = f.read(1)
            prev = _last_hash_from_open(f, size) if chain else ""
            if chain:
                rec["prev_hash"] = prev
                rec["hash"] = chain_hash(prev, rec)
            if size > 0 and last_byte != b"\n":
                f.write(b"\n")
            line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
            f.write(line)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
    return rec


def _clean_line(bline: bytes) -> tuple[dict | None, bool, bool]:
    """返回 (parsed_dict | None, had_nul, valid)。

    NUL 剥离后再解析：板端坏行常见形态是 `<NUL 串>{"ts": ...}` 粘连，
    剥离 NUL 能救回整条记录；纯 NUL 行则解析为空 → 丢弃。
    """
    had_nul = b"\x00" in bline
    cleaned = bline.replace(b"\x00", b"") if had_nul else bline
    if not cleaned.strip():
        return None, had_nul, False if had_nul else True  # 纯空行：正常忽略
    try:
        obj = json.loads(cleaned.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, had_nul, False
    if not isinstance(obj, dict):
        return None, had_nul, False
    return obj, had_nul, True


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _backup_corrupt(path: Path, raw: bytes, mode: int | None) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.corrupt-{stamp}.bak")
    n = 1
    while bak.exists():
        bak = path.with_name(f"{path.name}.corrupt-{stamp}-{n}.bak")
        n += 1
    _atomic_write_bytes(bak, raw, mode=mode)
    return bak


def repair_jsonl(path: str | Path, *, chain: bool | None = None,
                 backup: bool = True) -> dict:
    """修复单个 JSONL：剔除纯 NUL/坏 JSON 行，剥离行内 NUL，链式文件重链。

    - 只有存在 NUL 或坏行时才改写；纯 hash_mismatch（合法 JSON）不触碰；
    - 改写前原文件完整备份为 `*.corrupt-<ts>.bak`；
    - 返回修复摘要（不抛异常，调用方启动路径安全）。
    """
    p = Path(path)
    out = {
        "file": str(p), "repaired": False, "chain": bool(chain),
        "raw_bytes": 0, "clean_bytes": 0, "lines_before": 0,
        "lines_kept": 0, "lines_removed": 0, "nul_bytes": 0,
        "backup": "", "error": "",
    }
    if not p.is_file():
        return out
    try:
        with _file_lock(p):
            if not p.is_file():
                return out
            try:
                st = p.stat()
                mode = stat.S_IMODE(st.st_mode)
            except OSError:
                mode = None
            raw = p.read_bytes()
            out["raw_bytes"] = len(raw)
            out["nul_bytes"] = raw.count(b"\x00")
            if chain is None:
                chain = p.name in CHAINED_NAMES
            out["chain"] = bool(chain)
            # 快路径：无 NUL 且末尾是完整合法 JSON 行 → 直接跳过，避免板端
            # 每次启动把 13MB JSONL 全量 json.loads（实测 MIPS 上 ~15s 卡启动）。
            if b"\x00" not in raw:
                clean_tail = True
                if raw and not raw.endswith(b"\n"):
                    clean_tail = False
                elif raw:
                    tail = raw.rstrip(b"\n").rsplit(b"\n", 1)[-1]
                    try:
                        obj_tail = json.loads(tail.decode("utf-8"))
                        if not isinstance(obj_tail, dict):
                            clean_tail = False
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        clean_tail = False
                if clean_tail:
                    out["clean_bytes"] = len(raw)
                    return out
            blines = raw.splitlines()
            out["lines_before"] = len(blines)
            rows: list[dict] = []
            corrupted = False
            removed = 0
            for bline in blines:
                obj, had_nul, valid = _clean_line(bline)
                if had_nul:
                    corrupted = True
                if obj is not None:
                    rows.append(obj)
                elif had_nul or not valid:
                    corrupted = True
                    removed += 1
            if not corrupted:
                out["lines_kept"] = len(rows)
                out["clean_bytes"] = len(raw)
                return out
            if chain:
                prev = ""
                new_rows: list[dict] = []
                for row in rows:
                    rec = dict(row)
                    rec.pop("prev_hash", None)
                    rec.pop("hash", None)
                    rec["prev_hash"] = prev
                    rec["hash"] = chain_hash(prev, rec)
                    prev = rec["hash"]
                    new_rows.append(rec)
                rows = new_rows
            data = "".join(
                json.dumps(r, ensure_ascii=False) + "\n" for r in rows
            ).encode("utf-8")
            bak_path = _backup_corrupt(p, raw, mode) if backup else Path("")
            _atomic_write_bytes(p, data, mode=mode)
            out.update({
                "repaired": True,
                "clean_bytes": len(data),
                "lines_kept": len(rows),
                "lines_removed": removed,
                "backup": str(bak_path) if backup else "",
                "rechained": bool(chain),
            })
            return out
    except Exception as e:  # noqa: BLE001 — 修复失败不能阻断 App/管理台启动
        out["error"] = f"{type(e).__name__}: {e}"
        return out


def repair_data_logs(data_dir: str | Path, *, apply: bool = True) -> dict:
    """扫描 data_dir/*.jsonl 并修复；apply=False 只做检测不落盘。"""
    d = Path(data_dir)
    results: list[dict] = []
    repaired: list[dict] = []
    if d.is_dir():
        for p in sorted(d.glob("*.jsonl")):
            if not p.is_file() or p.name.endswith(".bak"):
                continue
            res = repair_jsonl(p, chain=p.name in CHAINED_NAMES,
                               backup=True) if apply else _inspect_jsonl(p)
            results.append(res)
            if res.get("repaired") or res.get("needs_repair"):
                repaired.append(res)
    report = {
        "ts": round(time.time(), 3),
        "data_dir": str(d),
        "repaired": bool(apply and any(x.get("repaired") for x in results)),
        "files": results,
    }
    if apply and report["repaired"]:
        try:
            _atomic_write_bytes(
                d / _REPORT_NAME,
                json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
                mode=0o600,
            )
        except OSError:
            pass
    return report


def _inspect_jsonl(path: Path) -> dict:
    """只检查不修复：有多少 NUL / 坏行。"""
    out = {"file": str(path), "repaired": False, "needs_repair": False,
           "nul_bytes": 0, "lines_before": 0, "bad_lines": 0}
    try:
        raw = path.read_bytes()
    except OSError as e:
        out["error"] = str(e)
        return out
    out["nul_bytes"] = raw.count(b"\x00")
    lines = raw.splitlines()
    out["lines_before"] = len(lines)
    bad = 0
    for bline in lines:
        obj, had_nul, valid = _clean_line(bline)
        if had_nul or (obj is None and not valid):
            bad += 1
    out["bad_lines"] = bad
    out["needs_repair"] = bad > 0 or out["nul_bytes"] > 0
    return out


def snapshot_state(path: str | Path) -> tuple[int, int] | None:
    """测试/调试辅助：不存在返回 None。"""
    try:
        st = Path(path).stat()
        return int(st.st_size), int(st.st_mtime_ns)
    except OSError:
        return None