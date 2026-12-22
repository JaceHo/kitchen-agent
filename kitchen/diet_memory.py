#!/usr/bin/env python3
"""长期饮食记忆与营养状态持久化（本地最小数据、可审计、可删除）。

文件：
- `diet_log.jsonl`：只记录用户明确确认“开饭/吃完了/记一下这顿”的餐次；
  每条含菜名、估算份数、估算营养、食材克重与哈希链，不含照片/音频；
- `diet_profile.json`：家庭成员营养参考档案（可多人，重复成员表示多人）。

约束：
- 文件权限 0600；原子写（临时文件 + fsync + os.replace）；坏 JSON/坏档案不崩；
- 默认保留最近 30 天；支持清除全部、删除单条、改份数；所有改写重新串哈希链；
- 仅作日常参考粗估，不存医疗诊断，不云端同步。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

from . import audit_log
from . import nutrition
from . import nutrition_data as nd

DIET_VERSION = 1
DEFAULT_LOG_NAME = "diet_log.jsonl"
DEFAULT_PROFILE_NAME = "diet_profile.json"
RETENTION_DAYS = 30
MAX_ENTRIES = 1000
MAX_LOG_BYTES = 1024 * 1024
MAX_PROFILE_BYTES = 64 * 1024


class DietMemory:
    """饮食日志 + 家庭营养档案的统一入口；线程内串行使用，磁盘写为原子替换。"""

    def __init__(self, log_path: str | Path | None = None,
                 profile_path: str | Path | None = None, *,
                 now_fn=None):
        self.log_path = Path(log_path) if log_path else None
        if profile_path is not None:
            self.profile_path = Path(profile_path)
        elif self.log_path is not None:
            self.profile_path = self.log_path.with_name(DEFAULT_PROFILE_NAME)
        else:
            self.profile_path = None
        self._now = now_fn if callable(now_fn) else time.time
        self._mem_entries: list[dict] = []
        self._mem_profile_loaded = False
        self._members: list[str] = list(nd.DEFAULT_MEMBERS)
        self.last_error: str = ""
        self._load_profile()

    # ------------------------------------------------------------ 基础时间/路径
    def now(self) -> float:
        try:
            return float(self._now())
        except Exception:  # noqa: BLE001
            return time.time()

    def today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self.now()))

    def _date_of(self, ts: float) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))

    def _ensure_parent(self) -> None:
        for p in (self.log_path, self.profile_path):
            if p is not None:
                p.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _chmod_600(path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    # ------------------------------------------------------------ 档案
    def _default_profile(self) -> dict:
        return {"version": DIET_VERSION, "members": list(nd.DEFAULT_MEMBERS),
                "updated_at": self.now()}

    def _load_profile(self) -> None:
        self._members = list(nd.DEFAULT_MEMBERS)
        self._mem_profile_loaded = True
        p = self.profile_path
        if p is None or not p.is_file():
            return
        try:
            raw = p.read_bytes()
        except OSError as e:
            self.last_error = f"profile_read_failed:{type(e).__name__}"
            return
        if len(raw) > MAX_PROFILE_BYTES:
            self.last_error = "profile_oversize"
            return
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.last_error = "profile_bad_json"
            return
        if not isinstance(obj, dict):
            self.last_error = "profile_bad_entry"
            return
        members = obj.get("members")
        valid = nutrition.member_fallback(members) if members is not None else []
        if not valid:
            self.last_error = "profile_bad_members"
            return
        self._members = valid

    def members(self) -> list[str]:
        return list(self._members)

    def save_profile(self, members=None) -> list[str]:
        keys = nutrition.member_fallback(self._members if members is None else members)
        self._members = keys
        p = self.profile_path
        if p is None:
            return list(keys)
        self._ensure_parent()
        data = json.dumps({
            "version": DIET_VERSION, "members": keys,
            "updated_at": self.now(),
        }, ensure_ascii=False).encode("utf-8")
        self._atomic_write(p, data)
        return list(keys)

    def set_members(self, members) -> list[str]:
        return self.save_profile(members)

    def add_member(self, member_id: str) -> list[str]:
        mid = str(member_id or "").strip()
        if mid not in nd.PROFILES:
            return self.members()
        keys = self._members[:]
        if len(keys) >= 12:
            return keys
        keys.append(mid)
        return self.save_profile(keys)

    def reset_profile(self) -> list[str]:
        return self.save_profile(list(nd.DEFAULT_MEMBERS))

    def profile_labels(self) -> list[str]:
        return [nd.PROFILES[k]["label"] for k in self._members]

    # ------------------------------------------------------------ 读写日志
    def _entries_from_disk(self) -> list[dict]:
        p = self.log_path
        if p is None:
            return list(self._mem_entries)
        if not p.is_file():
            return []
        try:
            if p.stat().st_size > MAX_LOG_BYTES:
                self.last_error = "log_oversize"
                return []
        except OSError as e:
            self.last_error = f"log_stat_failed:{type(e).__name__}"
            return []
        rows = []
        for obj in audit_log.read_audit(p):
            if isinstance(obj, dict):
                rows.append(obj)
        return rows

    def entries(self) -> list[dict]:
        return self._entries_from_disk()

    def verify(self) -> dict:
        if self.log_path is None:
            # 内存模式也维护 prev/hash，按同样规则复核。
            prev = ""
            for e in self._mem_entries:
                claimed = str(e.get("hash") or "")
                expect = hashlib.sha256(
                    (prev + audit_log._canonical(e)).encode("utf-8")).hexdigest()
                if claimed != expect or str(e.get("prev_hash", "")) != prev:
                    return {"ok": False, "count": len(self._mem_entries),
                            "broken_at": 1, "reason": "hash_mismatch"}
                prev = claimed
            return {"ok": True, "count": len(self._mem_entries),
                    "broken_at": None, "reason": ""}
        if not self.log_path.is_file():
            return {"ok": True, "count": 0, "broken_at": None, "reason": ""}
        return audit_log.verify_audit_chain(self.log_path)

    def _append_entry(self, entry: dict) -> dict:
        rec = dict(entry)
        rec.pop("prev_hash", None)
        rec.pop("hash", None)
        if self.log_path is None:
            prev = str(self._mem_entries[-1].get("hash", "")) if self._mem_entries else ""
            rec["prev_hash"] = prev
            rec["hash"] = hashlib.sha256(
                (prev + audit_log._canonical(rec)).encode("utf-8")).hexdigest()
            self._mem_entries.append(rec)
            return dict(rec)
        self._ensure_parent()
        written = audit_log.append_audit(self.log_path, rec)
        self._chmod_600(self.log_path)
        return written

    def _atomic_write(self, path: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.",
                                        suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            self._chmod_600(path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _rechain(self, rows: list[dict]) -> list[dict]:
        prev = ""
        out: list[dict] = []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            rec = dict(raw)
            rec.pop("prev_hash", None)
            rec.pop("hash", None)
            rec["prev_hash"] = prev
            rec["hash"] = hashlib.sha256(
                (prev + audit_log._canonical(rec)).encode("utf-8")).hexdigest()
            prev = rec["hash"]
            out.append(rec)
        return out

    def _rewrite(self, rows: list[dict]) -> list[dict]:
        recs = self._rechain(rows)
        p = self.log_path
        if p is None:
            self._mem_entries = recs
            return [dict(x) for x in recs]
        self._ensure_parent()
        if not recs:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            return []
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs)
        self._atomic_write(p, body.encode("utf-8"))
        return [dict(x) for x in recs]

    # ------------------------------------------------------------ 记录餐次
    def log_meal(self, dish, servings: float = 2.0, *, source: str = "voice",
                 ts: float | None = None, date: str | None = None) -> dict:
        """记录一顿已确认吃掉的菜；菜名须在菜谱库内。不自动调用。"""
        name = str(dish or "").strip()
        if not name:
            raise ValueError("菜名为空")
        est = nutrition.estimate_recipe(name, servings)
        if est.get("confidence") == "unknown":
            raise ValueError(f"未找到菜谱：{name}")
        stamp = self.now() if ts is None else float(ts)
        day = str(date or self._date_of(stamp))
        entry = {
            "version": DIET_VERSION,
            "id": f"meal-{int(stamp * 1000)}-{uuid.uuid4().hex[:6]}",
            "ts": stamp,
            "date": day,
            "dish": name,
            "servings": est["servings"],
            "source": str(source or "voice")[:24],
            "nutrition": {
                "totals": est["totals"], "low": est["low"], "high": est["high"],
                "per_serving": est["per_serving"], "added": est.get("added") or {},
                "range_rel": est.get("range_rel", nd.ESTIMATE_REL_RANGE),
                "confidence": "estimated",
            },
            "groups": est["groups"],
            "ingredients": est["ingredients"],
            "missing": est.get("missing") or [],
            "disclaimer": nd.REFERENCE["disclaimer"],
        }
        self.prune()
        rec = self._append_entry(entry)
        self.prune(max_entries=MAX_ENTRIES)
        return rec

    def last_entry(self) -> dict | None:
        rows = self.entries()
        if not rows:
            return None
        return max(rows, key=lambda e: float(e.get("ts") or 0))

    def entries_for_date(self, date: str | None = None) -> list[dict]:
        day = str(date or self.today())
        rows = [e for e in self.entries() if str(e.get("date") or "") == day]
        rows.sort(key=lambda e: float(e.get("ts") or 0))
        return rows

    def recent(self, days: int = 7) -> list[dict]:
        try:
            n = max(1, int(days))
        except (TypeError, ValueError, OverflowError):
            n = 7
        cutoff = time.strftime("%Y-%m-%d",
                               time.localtime(self.now() - (n - 1) * 86400))
        rows = [e for e in self.entries() if str(e.get("date") or "") >= cutoff]
        rows.sort(key=lambda e: float(e.get("ts") or 0))
        return rows

    def summary(self, date: str | None = None, *, days: int | None = None) -> dict:
        if days is not None:
            rows = self.recent(days)
            out = nutrition.summarize(rows, self.members(), date=None)
            out["range"] = f"最近{int(days)}天"
            return out
        day = str(date or self.today())
        return nutrition.summarize(self.entries_for_date(day), self.members(),
                                   date=day)

    def recent_dish_names(self, days: int = 3) -> list[str]:
        return [str(e.get("dish") or "") for e in self.recent(days)
                if str(e.get("dish") or "")]

    def correct_servings(self, servings: float,
                         entry_id: str | None = None) -> dict | None:
        """改某一顿份数（默认最后一顿），重算营养并重串哈希链。"""
        rows = self.entries()
        if not rows:
            return None
        target = None
        if entry_id:
            for e in rows:
                if str(e.get("id") or "") == str(entry_id):
                    target = e
                    break
        else:
            target = max(rows, key=lambda e: float(e.get("ts") or 0))
        if target is None:
            return None
        try:
            new_serv = nutrition._safe_servings(servings)
        except Exception:  # noqa: BLE001
            new_serv = 2.0
        est = nutrition.estimate_recipe(str(target.get("dish") or ""), new_serv)
        if est.get("confidence") == "unknown":
            raise ValueError("原记录菜谱已不存在")
        target = dict(target)
        target["servings"] = est["servings"]
        target["nutrition"] = {
            "totals": est["totals"], "low": est["low"], "high": est["high"],
            "per_serving": est["per_serving"], "added": est.get("added") or {},
            "range_rel": est.get("range_rel", nd.ESTIMATE_REL_RANGE),
            "confidence": "estimated",
        }
        target["groups"] = est["groups"]
        target["ingredients"] = est["ingredients"]
        target["corrected"] = True
        target["corrected_at"] = self.now()
        updated = _replace_row(rows, target)
        recs = self._rewrite(updated)
        for r in recs:
            if str(r.get("id") or "") == str(target.get("id") or ""):
                return r
        return None

    def remove_entry(self, entry_id: str | None = None) -> bool:
        """删除一条记录（默认最后一顿）；返回是否删了。"""
        rows = self.entries()
        if not rows:
            return False
        if entry_id is None:
            target = max(rows, key=lambda e: float(e.get("ts") or 0))
            entry_id = str(target.get("id") or "")
        kept = [e for e in rows if str(e.get("id") or "") != str(entry_id)]
        if len(kept) == len(rows):
            return False
        self._rewrite(kept)
        return True

    def clear(self) -> int:
        """清空饮食记录（保留家庭档案）；返回清除条数。"""
        count = len(self.entries())
        self._rewrite([])
        self._mem_entries = []
        return count

    def prune(self, *, retention_days: int = RETENTION_DAYS,
              max_entries: int = MAX_ENTRIES) -> int:
        """滚动保留最近 N 天（默认 30 天）与最大条数；返回删掉的条数。"""
        rows = self.entries()
        if not rows:
            return 0
        try:
            days = max(1, int(retention_days))
        except (TypeError, ValueError, OverflowError):
            days = RETENTION_DAYS
        cutoff = time.strftime("%Y-%m-%d",
                               time.localtime(self.now() - (days - 1) * 86400))
        kept = [e for e in rows if str(e.get("date") or "") >= cutoff]
        if len(kept) > max(1, int(max_entries)):
            kept = kept[-max(1, int(max_entries)):]
        if len(kept) == len(rows):
            return 0
        self._rewrite(kept)
        return len(rows) - len(kept)

    def describe_storage(self) -> dict:
        """给文档/诊断用的存储说明（不含内容）。"""
        return {
            "log_path": str(self.log_path) if self.log_path else "",
            "profile_path": str(self.profile_path) if self.profile_path else "",
            "retention_days": RETENTION_DAYS,
            "max_entries": MAX_ENTRIES,
            "members": self.members(),
            "disclaimer": nd.REFERENCE["disclaimer"],
        }


def _replace_row(rows: list[dict], target: dict) -> list[dict]:
    out = []
    tid = str(target.get("id") or "")
    for e in rows:
        if str(e.get("id") or "") == tid:
            out.append(target)
        else:
            out.append(e)
    return out