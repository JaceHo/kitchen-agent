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

# ---------------------------------------------------------------------------
# 事件日志去重压缩（2026-12-25）
#
# 目的：清理历史里「画面/结论相同、每轮重复写」的无意义记录：
# - events.jsonl：巡检每轮的 normal/log_only 空记录不是事件，全部剔除；同一
#   目标同一天同一结论只保留首条与末条（保留首次发生与最新状态，证据照片不变）；
#   非 patrol 事件原样保留。
# - audit.jsonl：非巡检记录、手动巡检原样保留；自动巡检 round 与风险复核 verify
#   按「天 + 语义签名」保留首条与末条，去掉每轮重复的「今天家里一切正常」/同一错误。
# - ui_events.jsonl：按「天 + 去掉时间戳的完整事件」保留首条与末条，去掉 TV 环境
#   噪声同一句话刷几千条。
# 改写前整文件备份为 *.clean-<ts>.bak，链式文件重算 prev_hash/hash，保留审计链可验。
# ---------------------------------------------------------------------------


def _day_key(ts, offset_hours: int = 8) -> str:
    try:
        from datetime import datetime, timedelta, timezone
        return datetime.fromtimestamp(float(ts), timezone(timedelta(hours=offset_hours))).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown-day"


def _is_meaningful_patrol_event(e: dict) -> bool:
    """巡检 normal/log_only 空记录不算事件；异常/unknown/有实际动作的记录保留。"""
    if e.get("source") != "patrol":
        return True
    v = e.get("verdict") if isinstance(e.get("verdict"), dict) else {}
    if v.get("normal") is True and not str(e.get("hazard") or "").strip():
        actions = [a for a in (e.get("actions") or [])
                   if a not in ("", "log_only", None)]
        if not actions:
            return False
    return True


def _patrol_event_sig(e: dict) -> tuple:
    v = e.get("verdict") if isinstance(e.get("verdict"), dict) else {}
    hazard = str(e.get("hazard") or "")
    if hazard.endswith("判定失败转人工") or str(e.get("confidence") or "") == "未知":
        return ("unknown", str(v.get("summary") or "")[:80])
    return ("abnormal", hazard, str(e.get("confidence") or ""))


def compact_events(rows: list[dict]) -> tuple[list[dict], dict]:
    """清理 events.jsonl 无意义重复记录（保持原顺序；不改写保留行正文）。"""
    stats = {"before": len(rows), "dropped_normal": 0,
             "dropped_duplicate": 0}
    groups: dict[tuple, list[int]] = {}
    keep: set[int] = set()
    for i, e in enumerate(rows):
        if not isinstance(e, dict):
            continue
        if e.get("source") != "patrol":
            keep.add(i)
            continue
        if not _is_meaningful_patrol_event(e):
            stats["dropped_normal"] += 1
            continue
        v = e.get("verdict") if isinstance(e.get("verdict"), dict) else {}
        target = (v.get("target_id") or v.get("target_label")
                  or e.get("hazard") or "global")
        key = (_day_key(e.get("ts")), str(target), _patrol_event_sig(e))
        groups.setdefault(key, []).append(i)
    for idxs in groups.values():
        keep.add(idxs[0])
        keep.add(idxs[-1])
    kept = [e for i, e in enumerate(rows) if i in keep]
    stats["dropped_duplicate"] = len(rows) - stats["dropped_normal"] - len(kept)
    stats["after"] = len(kept)
    return kept, stats


def _audit_round_group(a: dict):
    kind, act = a.get("kind"), a.get("action")
    m = a.get("meta") if isinstance(a.get("meta"), dict) else {}
    if kind == "patrol" and act == "round":
        if m.get("manual"):
            return None
        return ("round", _day_key(a.get("ts")), m.get("risk"),
                str(a.get("title") or ""), str(a.get("summary") or ""),
                tuple(str(x) for x in (a.get("abnormal") or [])))
    if kind == "patrol" and act == "verify":
        return ("verify", _day_key(a.get("ts")), str(a.get("title") or ""),
                str(a.get("summary") or ""), m.get("status"),
                m.get("risk_before"), m.get("risk_after"), m.get("reason"))
    return None


def compact_audit(rows: list[dict]) -> tuple[list[dict], dict]:
    """清理 audit.jsonl：只压自动巡检 round/verify 的同日重复，其余全保留。"""
    stats = {"before": len(rows), "dropped_duplicate": 0}
    groups: dict[tuple, list[int]] = {}
    keep: set[int] = set()
    for i, a in enumerate(rows):
        if not isinstance(a, dict):
            continue
        key = _audit_round_group(a)
        if key is None:
            keep.add(i)
        else:
            groups.setdefault(key, []).append(i)
    for idxs in groups.values():
        keep.add(idxs[0])
        keep.add(idxs[-1])
    kept = [a for i, a in enumerate(rows) if i in keep]
    stats["dropped_duplicate"] = len(rows) - len(kept)
    stats["after"] = len(kept)
    return kept, stats


def compact_ui_events(rows: list[dict]) -> tuple[list[dict], dict]:
    """清理 ui_events.jsonl：同日完全同事件（忽略 ts）保留首末条。"""
    stats = {"before": len(rows), "dropped_duplicate": 0}
    groups: dict[tuple, list[int]] = {}
    for i, e in enumerate(rows):
        if not isinstance(e, dict):
            continue
        body = {k: v for k, v in e.items() if k != "ts"}
        sig = json.dumps(body, ensure_ascii=False, sort_keys=True,
                         default=str)
        groups.setdefault((_day_key(e.get("ts")), sig), []).append(i)
    keep: set[int] = set()
    for idxs in groups.values():
        keep.add(idxs[0])
        keep.add(idxs[-1])
    kept = [e for i, e in enumerate(rows) if i in keep]
    stats["dropped_duplicate"] = len(rows) - len(kept)
    stats["after"] = len(kept)
    return kept, stats


def _scan_compact_rows(path: Path, kind: str) -> dict:
    """逐行扫描并计算保留行（流式低内存：不把 9k+ 条 JSON 同时装进 64MB 板端）。"""
    groups: dict[tuple, list] = {}
    keep: dict[int, dict] = {}
    rows_count = 0
    bad = 0
    normal_drop = 0
    with path.open("rb") as fh:
        for idx, bline in enumerate(fh):
            if not bline.strip():
                continue
            obj, _had_nul, valid = _clean_line(bline.rstrip(b"\r\n"))
            if obj is None:
                # 纯空行 (valid=True) 跳过；NUL/坏 JSON 计入 bad 并删除
                if not valid:
                    bad += 1
                continue
            rows_count += 1
            if kind == "events":
                if obj.get("source") != "patrol":
                    keep[idx] = obj
                    continue
                if not _is_meaningful_patrol_event(obj):
                    normal_drop += 1
                    continue
                v = obj.get("verdict") if isinstance(obj.get("verdict"), dict) else {}
                target = (v.get("target_id") or v.get("target_label")
                          or obj.get("hazard") or "global")
                key = (_day_key(obj.get("ts")), str(target),
                       _patrol_event_sig(obj))
            elif kind == "audit":
                key = _audit_round_group(obj)
                if key is None:
                    keep[idx] = obj
                    continue
            else:  # ui_events
                body = {k: v for k, v in obj.items() if k != "ts"}
                sig = json.dumps(body, ensure_ascii=False, sort_keys=True,
                                 default=str)
                key = (_day_key(obj.get("ts")), sig)
            st = groups.get(key)
            if st is None:
                groups[key] = [idx, obj, None]
            else:
                if st[2] is not None:
                    keep.pop(st[2][0], None)
                st[2] = (idx, obj)
    for idx0, first, last in groups.values():
        keep[idx0] = first
        if last is not None:
            keep[last[0]] = last[1]
    ordered = [(idx, keep[idx]) for idx in sorted(keep)]
    dropped_dup = rows_count - normal_drop - len(ordered)
    return {
        "rows_count": rows_count, "kept": ordered, "bad": bad,
        "dropped_normal": normal_drop, "dropped_duplicate": dropped_dup,
    }


def _copy_file_fsync(src: Path, dst: Path, mode: int | None) -> None:
    import shutil
    with src.open("rb") as fi, dst.open("wb") as fo:
        shutil.copyfileobj(fi, fo, 65536)
        fo.flush()
        os.fsync(fo.fileno())
    if mode is not None:
        try:
            os.chmod(dst, mode)
        except OSError:
            pass


def _write_compact_file(path: Path, ordered: list[tuple[int, dict]], *,
                        chain: bool, mode: int | None) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            prev = ""
            for _idx, row in ordered:
                if chain:
                    rec = dict(row)
                    rec.pop("prev_hash", None)
                    rec.pop("hash", None)
                    rec["prev_hash"] = prev
                    rec["hash"] = chain_hash(prev, rec)
                    prev = rec["hash"]
                    out = rec
                else:
                    out = row
                f.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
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


def compact_data_logs(data_dir: str | Path, *, apply: bool = True,
                      backup: bool = True, include_ui: bool = True) -> dict:
    """清理历史 events/audit/ui_events 重复记录；默认只预演，apply=True 才写盘。

    流式逐行扫描，内存只保留「首末条 + 非巡检行」，避免 64MB 板端 OOM。
    """
    d = Path(data_dir)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    specs = [
        ("events.jsonl", "events", True),
        ("audit.jsonl", "audit", True),
    ]
    if include_ui:
        specs.append(("ui_events.jsonl", "ui", False))
    files: list[dict] = []
    for name, kind, chain in specs:
        p = d / name
        info = {"file": str(p), "exists": p.is_file(), "applied": False,
                "before": 0, "after": 0, "dropped": 0,
                "dropped_normal": 0, "dropped_duplicate": 0,
                "bad_lines": 0, "backup": "", "error": ""}
        if not p.is_file():
            files.append(info)
            continue
        try:
            with _file_lock(p):
                if not p.is_file():
                    files.append(info)
                    continue
                st = p.stat()
                mode = stat.S_IMODE(st.st_mode)
                scan = _scan_compact_rows(p, kind)
                ordered = scan["kept"]
                info.update({
                    "before": scan["rows_count"], "after": len(ordered),
                    "dropped": scan["rows_count"] - len(ordered),
                    "bad_lines": scan["bad"],
                    "dropped_normal": scan["dropped_normal"],
                    "dropped_duplicate": scan["dropped_duplicate"],
                })
                needs = bool(scan["bad"] or len(ordered) != scan["rows_count"])
                if not apply or not needs:
                    files.append(info)
                    continue
                bak_path = ""
                if backup:
                    bp = p.with_name(f"{p.name}.clean-{stamp}.bak")
                    n = 1
                    while bp.exists():
                        bp = p.with_name(f"{p.name}.clean-{stamp}-{n}.bak")
                        n += 1
                    _copy_file_fsync(p, bp, mode)
                    bak_path = str(bp)
                _write_compact_file(p, ordered, chain=chain, mode=mode)
                info.update({"applied": True, "backup": bak_path})
                files.append(info)
        except Exception as e:  # noqa: BLE001 — 清理失败不能破坏原日志
            info["error"] = f"{type(e).__name__}: {e}"
            files.append(info)
    changed = any(f.get("applied") for f in files)
    report = {
        "ts": round(time.time(), 3),
        "data_dir": str(d),
        "apply": bool(apply),
        "changed": changed,
        "files": files,
        "dropped_total": sum(int(f.get("dropped") or 0) for f in files),
        "bad_lines_total": sum(int(f.get("bad_lines") or 0) for f in files),
    }
    if apply and changed:
        try:
            _atomic_write_bytes(
                d / "log_cleanup_report.json",
                json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
                mode=0o600,
            )
        except OSError:
            pass
    return report
