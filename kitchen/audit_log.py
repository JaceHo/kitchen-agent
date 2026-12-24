#!/usr/bin/env python3
"""巡检 / 烹饪（食材池 · 选菜 · 做菜）统一复盘审计日志。

每条记录 = 时间 + 类型 + 标题/摘要 + 实拍/界面快照 + 元数据 + 哈希链：
- 图片先按内容 sha256 去重归档到同目录 ``audit_photos/``，记录里存相对路径；
- 事件正文按上一条 hash 串链（flock 串行追加），可用 ``verify_audit_chain``
  复核是否被改/截断；照片也可按 ``photo_sha256`` 复核；
- 落盘位置由调用方决定（板端 UI 默认与 events.jsonl 同目录的 audit.jsonl）。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import threading
import time
from pathlib import Path

KIND_LABELS = {"patrol": "巡检", "pool": "食材池", "select": "选菜", "cook": "做菜", "diet": "饮食"}
FILTER_KINDS = {
    "all": None,
    "patrol": frozenset({"patrol"}),
    "recipe": frozenset({"pool", "select", "cook"}),
    "diet": frozenset({"diet"}),
}
VALID_PHOTO_SUFFIX = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
# 逐照片哈希缓存：(abs_path, size, mtime_ns, declared_sha) -> "ok" | "mismatch"
# 看板/巡检照片归档增长后，重复验全部照片会拖慢 447MB 板端管理台；内容没变就复用结果。
_PHOTO_HASH_CACHE: dict[tuple, str] = {}
_PHOTO_HASH_LOCK = threading.Lock()
# 已从磁盘懒加载过照片哈希缓存的审计目录（避免重启/第一次打开复核时重哈希 1800+ 张图）
_PHOTO_CACHE_LOADED_DIRS: set[str] = set()


def _photo_cache_path(audit_path: str | Path) -> Path:
    return Path(audit_path).resolve().parent / ".photo_hash_cache.json"


def _load_photo_hash_cache(audit_path: str | Path) -> None:
    fp = _photo_cache_path(audit_path)
    parent_key = str(fp.parent)
    with _PHOTO_HASH_LOCK:
        if parent_key in _PHOTO_CACHE_LOADED_DIRS:
            return
        _PHOTO_CACHE_LOADED_DIRS.add(parent_key)
    try:
        raw = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 无缓存/坏缓存都按冷启动重算
        return
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return
    loaded: dict[tuple, str] = {}
    for it in items:
        if (isinstance(it, list) and len(it) == 5
                and isinstance(it[0], str) and isinstance(it[1], int)
                and isinstance(it[2], int) and isinstance(it[3], str)
                and it[4] in ("ok", "mismatch")):
            loaded[(it[0], it[1], it[2], it[3])] = it[4]
    if loaded:
        with _PHOTO_HASH_LOCK:
            _PHOTO_HASH_CACHE.update(loaded)


def _save_photo_hash_cache(audit_path: str | Path) -> None:
    fp = _photo_cache_path(audit_path)
    prefix = str(fp.parent) + os.sep
    with _PHOTO_HASH_LOCK:
        items = [[k[0], int(k[1]), int(k[2]), str(k[3]), v]
                 for k, v in _PHOTO_HASH_CACHE.items()
                 if isinstance(k, tuple) and len(k) == 4
                 and isinstance(k[0], str) and k[0].startswith(prefix)]
    if not items:
        return
    tmp = fp.with_name(f".{fp.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps({"items": items}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, fp)
    except Exception:  # noqa: BLE001 — 缓存写失败不影响复核结果
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


def _canonical(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k not in ("prev_hash", "hash")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True)


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entry_photo_path(entry: dict, audit_path: str | Path) -> Path | None:
    """返回记录关联照片的绝对/可读路径；无照片或文件不存在返回 None。"""
    if not isinstance(entry, dict):
        return None
    rel = str(entry.get("photo") or "").strip()
    if not rel:
        return None
    p = Path(rel)
    if not p.is_absolute():
        p = Path(audit_path).parent / p
    return p if p.is_file() else None


def append_audit(path: str | Path, entry: dict) -> dict:
    """线程/进程安全追加一条记录并串哈希链，返回写盘后的记录（含 hash）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = dict(entry)
    rec.pop("prev_hash", None)
    rec.pop("hash", None)
    with open(p, "a+b") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.seek(0)
            raw = f.read()
            lines = [ln for ln in raw.splitlines() if ln.strip()]
            prev = ""
            if lines:
                try:
                    last = json.loads(lines[-1].decode("utf-8"))
                    val = last.get("hash", "") if isinstance(last, dict) else ""
                    prev = val if isinstance(val, str) else ""
                except (UnicodeDecodeError, json.JSONDecodeError):
                    prev = ""
            if raw and not raw.endswith(b"\n"):
                f.write(b"\n")
            rec["prev_hash"] = prev
            rec["hash"] = hashlib.sha256((prev + _canonical(rec)).encode("utf-8")).hexdigest()
            f.write((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return rec


def read_audit(path: str | Path) -> list[dict]:
    """按写盘顺序读全部记录；坏行跳过（断点由 verify_audit_chain 报告）。"""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    for bline in p.read_bytes().splitlines():
        if not bline.strip():
            continue
        try:
            obj = json.loads(bline.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def read_audit_tail(path: str | Path, offset: int = 0) -> tuple[list[dict], int]:
    """增量读取：只解析 offset 之后完整换行结尾的新审计行。

    返回 (新记录按写盘顺序列表, 新 offset)。文件被截断/替换（size < offset）
    时退回从 0 读，供板端看板每轮巡检刷新复用，避免每轮重读+重解析全量
    1500+ 行造成内存抖动/CPU 峰值。
    """
    p = Path(path)
    if not p.exists():
        return [], 0
    try:
        size = p.stat().st_size
    except OSError:
        return [], 0
    if offset < 0 or offset > size:
        offset = 0
    if offset == size:
        return [], offset
    try:
        with p.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return [], offset
    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        return [], offset
    chunk = data[:last_nl + 1]
    new_offset = offset + len(chunk)
    out: list[dict] = []
    for bline in chunk.splitlines():
        if not bline.strip():
            continue
        try:
            obj = json.loads(bline.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out, new_offset


def _verify_chain_bytes(raw: bytes, *, start_line: int = 1,
                        prev_hash: str = "") -> tuple[dict, str]:
    """校验一段从行边界开始的审计 JSONL，返回 (校验结果, 末条 hash)。"""
    raw_lines = [ln for ln in raw.splitlines() if ln.strip()]
    events: list[tuple[int, dict]] = []
    line_no = max(1, int(start_line)) - 1
    for bline in raw_lines:
        line_no += 1
        try:
            obj = json.loads(bline.decode("utf-8"))
        except UnicodeDecodeError:
            return {"ok": False, "count": line_no - 1, "broken_at": line_no,
                    "reason": "bad_utf8"}, prev_hash
        except json.JSONDecodeError:
            return {"ok": False, "count": line_no - 1, "broken_at": line_no,
                    "reason": "bad_json"}, prev_hash
        if not isinstance(obj, dict):
            return {"ok": False, "count": line_no - 1, "broken_at": line_no,
                    "reason": "bad_entry"}, prev_hash
        events.append((line_no, obj))
    prev = prev_hash
    for i, e in events:
        claimed = e.get("hash", "")
        expect = hashlib.sha256((prev + _canonical(e)).encode("utf-8")).hexdigest()
        if not isinstance(claimed, str) or claimed != expect or e.get("prev_hash", "") != prev:
            return {"ok": False, "count": line_no, "broken_at": i,
                    "reason": "hash_mismatch"}, prev
        prev = claimed
    return {"ok": True, "count": line_no, "broken_at": None, "reason": ""}, prev


def verify_audit_chain(path: str | Path) -> dict:
    """复核审计链：返回 {ok, count, broken_at, reason}。"""
    p = Path(path)
    if not p.exists():
        return {"ok": True, "count": 0, "broken_at": None, "reason": ""}
    result, _ = _verify_chain_bytes(p.read_bytes(), start_line=1, prev_hash="")
    return result


def verify_audit_chain_cached(path: str | Path,
                             cache: dict | None = None) -> tuple[dict, dict | None]:
    """增量复核审计链：文件只追加时复用已校验前缀，避免板端进入记录页卡 ~2s。

    返回 (结果, 新缓存)。任何情况下结果都与 ``verify_audit_chain`` 等价：
    - inode 变了 / 旧前缀字节被改 / 文件变短 → 回退全量校验；
    - 只追加时只解析并校验新增尾部（旧前缀用 SHA-256 快速确认未被改）；
    - 文件内容未变时直接复用上次结果。
    """
    p = Path(path)
    if not p.exists():
        return {"ok": True, "count": 0, "broken_at": None, "reason": ""}, None
    try:
        st = p.stat()
        raw = p.read_bytes()
        if len(raw) != int(st.st_size):
            st = p.stat()
            raw = p.read_bytes()
    except OSError:
        return verify_audit_chain(path), None
    identity = (int(st.st_dev), int(st.st_ino))
    full_sha = hashlib.sha256(raw).hexdigest()
    if (isinstance(cache, dict) and cache.get("identity") == identity
            and cache.get("prefix_sha") == full_sha
            and int(cache.get("offset") or -1) == len(raw)
            and isinstance(cache.get("result"), dict)):
        return dict(cache["result"]), cache
    result: dict | None = None
    last_hash = ""
    if isinstance(cache, dict) and cache.get("identity") == identity:
        prev_result = cache.get("result")
        offset = int(cache.get("offset") or 0)
        prev_sha = str(cache.get("prefix_sha") or "")
        if (isinstance(prev_result, dict) and prev_result.get("ok")
                and offset > 0 and offset <= len(raw) and prev_sha
                and hashlib.sha256(raw[:offset]).hexdigest() == prev_sha):
            res, lh = _verify_chain_bytes(
                raw[offset:], start_line=int(cache.get("count") or 0) + 1,
                prev_hash=str(cache.get("prev_hash") or ""))
            if res.get("ok"):
                result, last_hash = res, lh
    if result is None:
        result, last_hash = _verify_chain_bytes(raw, start_line=1, prev_hash="")
    new_cache = {
        "identity": identity,
        "offset": len(raw),
        "prefix_sha": full_sha,
        "count": int(result.get("count") or 0),
        "prev_hash": last_hash if result.get("ok") else "",
        "result": dict(result),
    }
    return dict(result), new_cache


def verify_photos(path: str | Path, entries: list[dict] | None = None,
                  start_line: int = 1) -> dict:
    """逐条复核照片文件与 photo_sha256；返回 {ok, total, ok_count, missing, mismatch}。

    `start_line` 用于只校验子集时保留真实审计行号（管理台看板只校验最近事件，
    避免每次刷新都重读/哈希全部历史照片）。照片内容未变时复用哈希结果。
    """
    entries = read_audit(path) if entries is None else entries
    _load_photo_hash_cache(path)
    total = ok_count = missing = mismatch = 0
    changed = False
    issues: list[dict] = []
    try:
        base_line = max(0, int(start_line))
    except (TypeError, ValueError):
        base_line = 1
    for i, e in enumerate(entries, base_line):
        declared = str(e.get("photo_sha256") or "")
        rel = str(e.get("photo") or "")
        if not declared and not rel:
            continue
        total += 1
        rel = rel.strip()
        if not rel:
            missing += 1
            issues.append({"line": i, "kind": e.get("kind"), "reason": "missing"})
            continue
        p = Path(rel)
        if not p.is_absolute():
            p = Path(path).parent / p
        cache_key = None
        try:
            # 一次 stat 同时完成「存在/是普通文件/大小/mtime」判定，避免旧实现
            # 先 is_file() 再 stat() 且 resolve() 逐级 readlink 的重复系统调用；
            # 板端 audit_photos 超过 2000 张时这是复核慢的主因之一。
            st = p.stat()
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(str(p))
            cache_key = (os.path.abspath(str(p)), st.st_size, st.st_mtime_ns, declared)
            with _PHOTO_HASH_LOCK:
                cached = _PHOTO_HASH_CACHE.get(cache_key)
        except OSError:
            missing += 1
            issues.append({"line": i, "kind": e.get("kind"), "reason": "missing"})
            continue
        if cached is None:
            try:
                actual = _sha_bytes(p.read_bytes())
            except OSError:
                missing += 1
                issues.append({"line": i, "kind": e.get("kind"), "reason": "unreadable"})
                continue
            cached = "mismatch" if (declared and actual != declared) else "ok"
            if cache_key is not None:
                with _PHOTO_HASH_LOCK:
                    _PHOTO_HASH_CACHE[cache_key] = cached
                changed = True
        if cached == "mismatch":
            mismatch += 1
            issues.append({"line": i, "kind": e.get("kind"), "reason": "hash_mismatch"})
        else:
            ok_count += 1
    if changed:
        _save_photo_hash_cache(path)
    return {"ok": missing == 0 and mismatch == 0, "total": total,
            "ok_count": ok_count, "missing": missing, "mismatch": mismatch,
            "issues": issues}


def summarize(entries: list[dict]) -> dict:
    counts = {k: 0 for k in KIND_LABELS}
    for e in entries:
        k = str(e.get("kind") or "")
        if k in counts:
            counts[k] += 1
    return {"total": len(entries), "counts": counts}


class AuditLog:
    """审计日志写入器：图片归档 + 哈希链追加（线程安全）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.photo_dir = self.path.parent / "audit_photos"
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.photo_dir.mkdir(parents=True, exist_ok=True)

    def archive_photo(self, src: str | Path | None) -> tuple[str, str]:
        """把照片按内容 sha256 归档到 audit_photos/，返回 (相对路径, sha256)。"""
        if not src:
            return "", ""
        try:
            p = Path(str(src))
            if not p.is_file():
                return "", ""
            data = p.read_bytes()
            if not data:
                return "", ""
            digest = _sha_bytes(data)
            suffix = p.suffix.lower()
            if suffix not in VALID_PHOTO_SUFFIX:
                suffix = ".jpg"
            dest = self.photo_dir / f"{digest[:16]}{suffix}"
            if not dest.exists():
                tmp = dest.with_name(
                    dest.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
                try:
                    tmp.write_bytes(data)
                    os.replace(tmp, dest)
                finally:
                    if tmp.exists():
                        tmp.unlink(missing_ok=True)
            return f"audit_photos/{dest.name}", digest
        except OSError:
            return "", ""

    def record(self, kind: str, action: str, *, title: str = "",
               summary: str = "", photo: str | Path | None = None,
               meta: dict | None = None, ts: float | None = None) -> dict:
        kind = str(kind or "patrol")
        if kind not in KIND_LABELS:
            kind = "patrol"
        rel, digest = self.archive_photo(photo)
        entry = {
            "ts": round(float(time.time() if ts is None else ts), 3),
            "kind": kind,
            "action": str(action or ""),
            "title": str(title or "")[:120],
            "summary": str(summary or "")[:400],
            "photo": rel,
            "photo_sha256": digest,
            "meta": dict(meta) if isinstance(meta, dict) else {},
        }
        with self._lock:
            return append_audit(self.path, entry)

    def entries(self, *, kind: str | None = None, limit: int | None = None,
                newest_first: bool = False) -> list[dict]:
        rows = read_audit(self.path)
        if kind == "patrol":
            rows = [e for e in rows if e.get("kind") == "patrol"]
        elif kind == "recipe":
            rows = [e for e in rows if e.get("kind") in FILTER_KINDS["recipe"]]
        elif kind:
            rows = [e for e in rows if e.get("kind") == kind]
        if newest_first:
            rows = rows[::-1]
        if limit is not None and int(limit) > 0:
            rows = rows[:int(limit)]
        return rows

    def verify(self) -> dict:
        return verify_audit_chain(self.path)