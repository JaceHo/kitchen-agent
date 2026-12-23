#!/usr/bin/env python3
"""家里的食材本（全局食材池）持久化真源：管理台、板端烹饪模式、手机补图、口述共用。

此前管理台的 `pantry.json` 只是独立库存清单：板端启动/进入烹饪只读内存食材池
（相机/手机/口述），重启即丢，也看不到管理台维护的食材。本模块把 `pantry.json`
收敛成唯一共享真源：

- `data_dir/pantry.json`（与 events/audit 同目录）原子写，管理台与板端进程共用；
- 写串行化：进程内线程锁 + 跨进程 `flock`（有就锁 `pantry.json.lock`，没有降级）；
- 每条食材保留来源（manual / pool / photo / phone / voice / camera / board 可叠加）；
- 归一化复用 `cooking.merge_inventory`（番茄→西红柿、去重、保持顺序）；
- 未知食材名保留（管理台允许记「秋葵」等常见池外食材），但限长/限量，坏文件不崩。

无硬件依赖，dev / qa / 测试共用。函数返回 dict 与旧 ConsoleApp 接口兼容。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from . import cooking

DEFAULT_FILENAME = "pantry.json"
DEFAULT_NOTE = ("全屋共享食材池（pantry.json）：管理台编辑、灶灵相机识别、手机补图收下、"
                "口述增删都会同步；进入烹饪模式自动载入上次/家里食材。")
MAX_ITEMS = 200
MAX_NAME_LEN = 40
MAX_NOTE_LEN = 160
MAX_SOURCE_LEN = 60

try:  # POSIX：管理台与板端两个进程可能同时改同一份 pantry.json
    import fcntl  # type: ignore
except Exception:  # noqa: BLE001 — 非 POSIX 降级为线程锁
    fcntl = None  # type: ignore

_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.RLock:
    key = str(path.resolve()) if path.is_absolute() else str(path)
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _THREAD_LOCKS[key] = lk
        return lk


class _WriteLock:
    """线程锁 + 文件锁；锁文件与 pantry 同目录，不修改 pantry 内容。"""

    def __init__(self, path: Path):
        self.path = path
        self.lock_path = path.with_name(path.name + ".lock")
        self.tlock = _thread_lock(path)
        self.fd: int | None = None

    def __enter__(self):
        self.tlock.acquire()
        if fcntl is not None:
            try:
                self.lock_path.parent.mkdir(parents=True, exist_ok=True)
                self.fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(self.fd, fcntl.LOCK_EX)
            except Exception:  # noqa: BLE001 — 锁不可用不能拦业务；线程锁仍生效
                if self.fd is not None:
                    try:
                        os.close(self.fd)
                    except OSError:
                        pass
                    self.fd = None
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self.tlock.release()
        return False


def _safe_float(raw, default: float = 0.0) -> float:
    if isinstance(raw, bool):
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if v == v and abs(v) != float("inf") else default


def _clean_ts(raw, default: float = 0.0) -> float:
    return _safe_float(raw, default)


def _now(now=None) -> float:
    v = _safe_float(now, 0.0)
    return v if v > 0 else time.time()


def normalize_name(raw) -> str:
    """食材名归一：去空白、别名→标准名（复用 cooking 单一真源），限长，未知保留。"""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    try:
        norm = cooking.merge_inventory([text])
        if norm:
            text = norm[0]
    except Exception:  # noqa: BLE001 — 纯数据清洗，归一失败保留原文
        pass
    return text[:MAX_NAME_LEN].strip()


def split_names(names) -> list[str]:
    """把输入（字符串/列表/集合）按中英文逗号、顿号、分号、换行拆开并归一去重。"""
    chunks: list[str] = []

    def _walk(v) -> None:
        if v is None:
            return
        if isinstance(v, str):
            for part in re.split(r"[,，、;；\n]+", v):
                if part.strip():
                    chunks.append(part.strip())
        elif isinstance(v, (list, tuple, set)):
            for item in v:
                _walk(item)

    _walk(names)
    out: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        nm = normalize_name(chunk)
        if nm and nm not in seen:
            seen.add(nm)
            out.append(nm)
    return out


def _source_tokens(src, default: str | None = None) -> list[str]:
    text = str(src or "").strip()
    out: list[str] = []
    for part in text.split("+"):
        p = part.strip()[:20]
        if p and p not in out:
            out.append(p)
    if not out and default:
        out = [default]
    return out


def _merge_sources(existing, new) -> str:
    toks = _source_tokens(existing, "manual")
    for t in _source_tokens(new, None):
        if t not in toks:
            toks.append(t)
    return "+".join(toks)[:MAX_SOURCE_LEN].strip("+")


def _clean_item(it: dict, now_default: float = 0.0) -> dict | None:
    if not isinstance(it, dict):
        return None
    name = normalize_name(it.get("name"))
    if not name:
        return None
    src = _merge_sources(it.get("source") or "manual", "")
    note = str(it.get("note") or "")[:MAX_NOTE_LEN]
    added = _clean_ts(it.get("added_at"), now_default)
    updated = _clean_ts(it.get("updated_at"), added or now_default)
    if added <= 0:
        added = updated if updated > 0 else now_default
    if updated <= 0:
        updated = added
    return {"name": name, "source": src, "note": note,
            "added_at": added, "updated_at": updated}


def _read_unlocked(path: Path) -> dict:
    raw = None
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 坏 JSON/半写/权限问题一律按空处理，不崩调用方
        raw = None
    items: list[dict] = []
    seen: set[str] = set()
    source_items = raw.get("items") if isinstance(raw, dict) else []
    if isinstance(source_items, (list, tuple)):
        for it in source_items:
            cleaned = _clean_item(it if isinstance(it, dict) else {}, 0.0)
            if cleaned is None or cleaned["name"] in seen:
                continue
            seen.add(cleaned["name"])
            items.append(cleaned)
            if len(items) >= MAX_ITEMS:
                break
    updated = _clean_ts(raw.get("updated_at"), 0.0) if isinstance(raw, dict) else 0.0
    if updated <= 0:
        updated = max((it["updated_at"] for it in items), default=0.0)
    return {"version": 1, "items": items, "updated_at": updated}


def _write_unlocked(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=str(path.parent),
                prefix=path.name + ".tmp.", delete=False) as f:
            tmp_name = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def load(path) -> dict:
    """只读快照（原子替换保证读到完整文件；不加写锁，避免查询创建锁文件）。"""
    return _read_unlocked(Path(path))


def load_items(path) -> list[dict]:
    return load(path).get("items", [])


def payload(path, *, note: str = DEFAULT_NOTE) -> dict:
    data = load(path)
    items = data["items"]
    sources = sorted({str(x.get("source") or "manual") for x in items})
    return {"ok": True, "items": items, "count": len(items),
            "sources": sources, "updated_at": data.get("updated_at", 0.0),
            "note": note}


def add_items(path, names, *, source: str = "manual", note: str = "", now=None) -> dict:
    """添加/合并食材：别名归一、去重、累加来源；已有条目只补备注/来源，不重排。"""
    clean = split_names(names)
    if not clean:
        return {"ok": False, "error": "请填写食材名称（可用逗号一次添加多个）"}
    p = Path(path)
    ts = _now(now)
    src = _merge_sources(source or "manual", "")
    note_txt = str(note or "")[:MAX_NOTE_LEN]
    added: list[str] = []
    updated: list[str] = []
    with _WriteLock(p):
        data = _read_unlocked(p)
        items = data["items"]
        by_name = {it["name"]: it for it in items}
        for nm in clean:
            found = by_name.get(nm)
            if found is not None:
                changed = False
                if note_txt:
                    found["note"] = note_txt
                    changed = True
                merged_src = _merge_sources(found.get("source"), src)
                if merged_src != found.get("source"):
                    found["source"] = merged_src
                    changed = True
                if changed:
                    found["updated_at"] = ts
                updated.append(nm)
                continue
            if len(items) >= MAX_ITEMS:
                continue
            item = {"name": nm, "source": src, "note": note_txt,
                    "added_at": ts, "updated_at": ts}
            items.append(item)
            by_name[nm] = item
            added.append(nm)
        data["version"] = 1
        data["items"] = items
        data["updated_at"] = ts
        _write_unlocked(p, data)
    return {"ok": True, "added": added, "updated": updated,
            "count": len(items), "items": items}


def remove_item(path, name, *, now=None) -> dict:
    """从全局食材池移除某样；不存在返回 ok=False（HTTP 层映射 404）。"""
    nm = normalize_name(name)
    if not nm:
        return {"ok": False, "error": "缺少食材名称"}
    p = Path(path)
    ts = _now(now)
    with _WriteLock(p):
        data = _read_unlocked(p)
        before = len(data["items"])
        data["items"] = [it for it in data["items"] if it["name"] != nm]
        if len(data["items"]) == before:
            return {"ok": False, "error": f"食材本里没有「{nm}」"}
        data["version"] = 1
        data["updated_at"] = ts
        _write_unlocked(p, data)
    return {"ok": True, "removed": nm, "count": len(data["items"])}


def update_note(path, name, *, note=None, now=None) -> dict:
    """更新某样食材的备注（None 不改备注，仅刷新 updated_at，兼容旧接口）。"""
    nm = normalize_name(name)
    if not nm:
        return {"ok": False, "error": "缺少食材名称"}
    p = Path(path)
    ts = _now(now)
    with _WriteLock(p):
        data = _read_unlocked(p)
        found = None
        for it in data["items"]:
            if it["name"] == nm:
                found = it
                break
        if found is None:
            return {"ok": False, "error": f"食材本里没有「{nm}」"}
        if note is not None:
            found["note"] = str(note)[:MAX_NOTE_LEN]
        found["updated_at"] = ts
        data["version"] = 1
        data["updated_at"] = ts
        _write_unlocked(p, data)
    return {"ok": True, "item": found, "count": len(data["items"])}


def to_pool_items(items: list[dict]) -> list[tuple[str, list[str]]]:
    """把 pantry.json 条目转为 `(name, sources)`，供板端 IngredientPool 载入。"""
    out: list[tuple[str, list[str]]] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        nm = normalize_name(it.get("name"))
        if not nm:
            continue
        srcs = _source_tokens(it.get("source") or "manual")
        out.append((nm, srcs))
    return out