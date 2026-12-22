#!/usr/bin/env python3
"""轻量 Experiential Memory：append-only 经验摘要（无向量库、纯本地、可清除）。

输入（只读）：
- `diet_log.jsonl`：已确认的餐次与粗估营养（由 DietMemory 管理）；
- `audit.jsonl`：偏好更新、巡检风险轮次、用户“我在这里”确认；
- 可选 `preferences` 快照：用于比较“最近偏好变化”。

输出：
- `experience_log.jsonl`：每次摘要变化追加一条 `experience_snapshot`，
  与审计日志共用同一 SHA-256 哈希链格式（audit_log.append_audit），权限 0600；
  支持 verify / latest / refresh / remove_last / clear；坏链拒读拒写。

边界：
- 仅作日常参考，不做医疗判断；不含照片/音频，不云同步；
- 仅学习“常做菜、最近偏好变化、反复缺口、提醒确认率”，不引入向量库或黑盒画像。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from pathlib import Path

from . import audit_log
from . import diet_memory
from . import nutrition
from . import nutrition_data as nd

EXPERIENCE_VERSION = 1
DEFAULT_LOG_NAME = "experience_log.jsonl"
RETENTION_DAYS = 30
MAX_SNAPSHOTS = 200
MAX_READ_BYTES = 512 * 1024


def _safe_num(value, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def _read_jsonl(path: Path | None) -> list[dict]:
    """宽容读取本地 JSONL；坏行跳过（调用方另用 verify 复核链）。"""
    if path is None:
        return []
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size > MAX_READ_BYTES:
            return []
        rows: list[dict] = []
        for bline in p.read_bytes().splitlines():
            if not bline.strip():
                continue
            try:
                obj = json.loads(bline.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows
    except OSError:
        return []


def _gap_label(key: str) -> str:
    k = str(key or "")
    return (nd.NUTRIENT_LABELS.get(k) or nd.GROUP_LABELS.get(k) or k or "未命名")


class ExperienceMemory:
    """经验摘要的持久化与派生；不修改 diet/audit 源文件。"""

    def __init__(self, log_path: str | Path | None = None, *,
                 diet_path: str | Path | None = None,
                 audit_path: str | Path | None = None,
                 profile_path: str | Path | None = None,
                 now_fn=None):
        self.log_path = Path(log_path) if log_path else None
        self.diet_path = Path(diet_path) if diet_path else None
        if profile_path is not None:
            self.profile_path = Path(profile_path)
        elif self.diet_path is not None:
            self.profile_path = self.diet_path.with_name(
                diet_memory.DEFAULT_PROFILE_NAME)
        else:
            self.profile_path = None
        self.audit_path = Path(audit_path) if audit_path else None
        self._now = now_fn if callable(now_fn) else time.time
        self.last_error = ""
        self._mem_entries: list[dict] = []

    # ------------------------------------------------------------ 基础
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
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _chmod_600(path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def verify(self) -> dict:
        if self.log_path is None:
            return {"ok": True, "count": len(self._mem_entries),
                    "broken_at": None, "reason": "memory_only"}
        out = audit_log.verify_audit_chain(self.log_path)
        if not out.get("ok"):
            self.last_error = f"chain:{out.get('reason')}"
        return out

    def entries(self, *, strict: bool = True) -> list[dict]:
        """读取经验快照；strict 模式下坏链拒读（返回空）。"""
        if self.log_path is None:
            return [dict(x) for x in self._mem_entries]
        health = self.verify()
        if strict and not health.get("ok"):
            self.last_error = f"chain:{health.get('reason')}"
            return []
        rows = audit_log.read_audit(self.log_path)
        return [r for r in rows if r.get("kind") == "experience_snapshot"]

    def _append(self, entry: dict) -> dict:
        if self.log_path is None:
            prev = str((self._mem_entries[-1].get("hash") or "")
                       if self._mem_entries else "")
            rec = dict(entry)
            rec.pop("prev_hash", None)
            rec.pop("hash", None)
            rec["prev_hash"] = prev
            rec["hash"] = hashlib.sha256(
                (prev + audit_log._canonical(rec)).encode("utf-8")).hexdigest()
            self._mem_entries.append(rec)
            return dict(rec)
        self._ensure_parent()
        written = audit_log.append_audit(self.log_path, entry)
        self._chmod_600(self.log_path)
        return written

    def _atomic_write(self, path: Path, data: bytes) -> None:
        import tempfile
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                        dir=str(path.parent))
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
        if self.log_path is None:
            self._mem_entries = recs
            return [dict(x) for x in recs]
        if not recs:
            try:
                self.log_path.unlink(missing_ok=True)
            except OSError:
                pass
            return []
        self._ensure_parent()
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs)
        self._atomic_write(self.log_path, body.encode("utf-8"))
        return [dict(x) for x in recs]

    # ------------------------------------------------------------ 派生摘要
    def _members(self) -> list[str]:
        try:
            if self.profile_path is not None and self.profile_path.is_file():
                dm = diet_memory.DietMemory(
                    log_path=None, profile_path=self.profile_path,
                    now_fn=self._now)
                return list(dm.members())
        except Exception:  # noqa: BLE001
            pass
        return list(nd.DEFAULT_MEMBERS)

    @staticmethod
    def _empty_summary(now: float) -> dict:
        return {
            "version": EXPERIENCE_VERSION,
            "generated_at": now,
            "lookback_days": RETENTION_DAYS,
            "frequent_dishes": [],
            "recurring_gaps": [],
            "preference_changes": [],
            "preference_delta": {"added_tags": [], "removed_tags": [],
                                 "added_ingredients": [],
                                 "removed_ingredients": []},
            "preferences_snapshot": None,
            "alert_stats": {"alert_rounds": 0, "ack_count": 0,
                            "confirmation_rate": None},
            "today": "",
            "sources": {"diet_entries": 0, "audit_entries": 0},
            "notes": [],
            "disclaimer": "本地经验摘要仅作日常参考，不是医疗建议；可随时清空。",
        }

    def derive_summary(self, *, preferences: dict | None = None,
                       now: float | None = None,
                       lookback_days: int = RETENTION_DAYS) -> dict:
        """从 diet/audit 源数据派生经验摘要（不写盘）。"""
        stamp = self.now() if now is None else float(now)
        days = max(1, int(lookback_days or RETENTION_DAYS))
        cutoff = time.strftime("%Y-%m-%d",
                               time.localtime(stamp - (days - 1) * 86400))
        summary = self._empty_summary(stamp)
        summary["lookback_days"] = days
        summary["today"] = time.strftime("%Y-%m-%d", time.localtime(stamp))
        summary["sources"] = {"diet_entries": 0, "audit_entries": 0}

        # ---- 饮食历史：常做菜 / 反复缺口
        diet_rows = _read_jsonl(self.diet_path)
        recent_rows = [e for e in diet_rows
                       if str(e.get("date") or "") >= cutoff]
        summary["sources"]["diet_entries"] = len(recent_rows)
        by_dish: dict[str, dict] = {}
        by_day: dict[str, list[dict]] = {}
        for e in recent_rows:
            name = str(e.get("dish") or "").strip()
            if not name:
                continue
            ts = _safe_num(e.get("ts"), 0.0)
            day = str(e.get("date") or self._date_of(ts))
            item = by_dish.setdefault(name, {
                "dish": name, "count": 0, "servings": 0.0,
                "last_date": day, "last_ts": ts,
            })
            item["count"] += 1
            item["servings"] += _safe_num(e.get("servings"), 0.0)
            if ts >= item["last_ts"] or day >= item["last_date"]:
                item["last_ts"] = max(ts, item["last_ts"])
                if day >= item["last_date"]:
                    item["last_date"] = day
            by_day.setdefault(day, []).append(e)
        frequent = sorted(by_dish.values(),
                          key=lambda x: (-int(x["count"]), -x["last_ts"]))
        for it in frequent:
            it["servings"] = round(float(it["servings"]), 2)
            it.pop("last_ts", None)
        summary["frequent_dishes"] = frequent[:8]

        members = self._members()
        gap_counts: dict[str, int] = {}
        gap_days: dict[str, list[str]] = {}
        day_rows = sorted(by_day.items(), key=lambda kv: kv[0], reverse=True)
        for day, rows in day_rows[:7]:
            try:
                sm = nutrition.summarize(rows, members, date=day)
                gaps = [str(g) for g in (sm.get("gaps") or []) if str(g)]
            except Exception:  # noqa: BLE001
                gaps = []
            for g in set(gaps):
                gap_counts[g] = gap_counts.get(g, 0) + 1
                gap_days.setdefault(g, []).append(day)
        recurring = []
        for key, count in sorted(gap_counts.items(),
                                 key=lambda kv: (-kv[1], kv[0])):
            recurring.append({"key": key, "label": _gap_label(key),
                              "days": count,
                              "last_date": max(gap_days.get(key) or [""])})
        summary["recurring_gaps"] = recurring[:6]

        # ---- 审计：偏好变化 + 提醒确认率
        audit_rows = _read_jsonl(self.audit_path)
        summary["sources"]["audit_entries"] = len(audit_rows)
        pref_changes: list[dict] = []
        alert_rounds = 0
        ack_count = 0
        for e in audit_rows:
            ts = _safe_num(e.get("ts"), 0.0)
            if ts and self._date_of(ts) < cutoff:
                continue
            kind = str(e.get("kind") or "")
            action = str(e.get("action") or "")
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            if kind == "select" and action == "preference":
                pref_changes.append({
                    "ts": ts,
                    "date": self._date_of(ts) if ts else "",
                    "action": str(meta.get("action") or "set"),
                    "tags": [str(x) for x in (meta.get("tags") or [])][:8],
                    "ingredients": [str(x) for x in
                                    (meta.get("ingredients") or [])][:8],
                })
            elif kind == "patrol" and action == "round":
                risk = str(meta.get("risk") or "unknown")
                if risk in ("warn", "danger", "unknown"):
                    alert_rounds += 1
            elif kind == "patrol" and action == "ack":
                ack_count += 1
        pref_changes.sort(key=lambda x: x.get("ts") or 0)
        summary["preference_changes"] = pref_changes[-8:]
        rate = None
        if alert_rounds > 0:
            rate = round(min(1.0, ack_count / float(alert_rounds)), 2)
        summary["alert_stats"] = {
            "alert_rounds": alert_rounds,
            "ack_count": ack_count,
            "confirmation_rate": rate,
        }

        # ---- 偏好变化：与上一份快照里的偏好对比（没有旧快照则只记录当前）
        current_pref = None
        if isinstance(preferences, dict):
            current_pref = {
                "avoid_tags": [str(x) for x in
                               (preferences.get("avoid_tags") or []) if str(x)],
                "avoid_ingredients": [str(x) for x in
                                      (preferences.get("avoid_ingredients") or [])
                                      if str(x)],
            }
        prev = self.latest(strict=True)
        prev_pref = (prev or {}).get("preferences_snapshot")
        if current_pref is not None:
            summary["preferences_snapshot"] = current_pref
            if isinstance(prev_pref, dict):
                delta = {}
                for key, field_name in (
                    ("avoid_tags", "tags"),
                    ("avoid_ingredients", "ingredients"),
                ):
                    old = set(str(x) for x in (prev_pref.get(key) or []))
                    new = set(current_pref.get(key) or [])
                    delta[f"added_{field_name}"] = sorted(new - old)
                    delta[f"removed_{field_name}"] = sorted(old - new)
                summary["preference_delta"] = delta
        summary["notes"] = [
            "基于本地 diet_log.jsonl / audit.jsonl 派生；不引入向量库或云端画像。",
            "份量营养为粗估（±30%），经验摘要只做日常参考。",
        ]
        return summary

    @staticmethod
    def _fingerprint(summary: dict) -> str:
        body = copy.deepcopy(summary)
        body.pop("generated_at", None)
        return hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def latest(self, *, strict: bool = True) -> dict | None:
        rows = self.entries(strict=strict)
        if not rows:
            return None
        sm = rows[-1].get("summary")
        return copy.deepcopy(sm) if isinstance(sm, dict) else None

    def refresh(self, *, preferences: dict | None = None,
                append: bool = True, now: float | None = None) -> dict:
        """重新派生摘要；有变化才追加一条哈希链快照（append-only）。"""
        if self.log_path is not None:
            health = self.verify()
            if not health.get("ok"):
                self.last_error = f"chain:{health.get('reason')}"
                raise ValueError("experience_chain_broken")
        summary = self.derive_summary(preferences=preferences, now=now)
        prev_rows = self.entries(strict=True)
        prev_summary = (prev_rows[-1].get("summary")
                        if prev_rows and isinstance(prev_rows[-1].get("summary"), dict)
                        else None)
        if not append:
            out = copy.deepcopy(summary)
            out["stored"] = False
            out["snapshot_count"] = len(prev_rows)
            return out
        # 无任何源数据且没有旧快照：不急着写盘，保持目录干净。
        no_data = (int(summary["sources"].get("diet_entries") or 0) == 0
                   and int(summary["sources"].get("audit_entries") or 0) == 0
                   and int((summary.get("alert_stats") or {}).get("alert_rounds") or 0) == 0)
        if prev_summary is not None and self._fingerprint(prev_summary) == self._fingerprint(summary):
            out = copy.deepcopy(prev_summary)
            out["stored"] = False
            out["snapshot_count"] = len(prev_rows)
            return out
        pref_snap = summary.get("preferences_snapshot") or {}
        pref_nonempty = bool(pref_snap.get("avoid_tags")
                             or pref_snap.get("avoid_ingredients"))
        if no_data and not prev_rows and not pref_nonempty:
            out = copy.deepcopy(summary)
            out["stored"] = False
            out["snapshot_count"] = 0
            return out
        written = self._append({
            "version": EXPERIENCE_VERSION,
            "kind": "experience_snapshot",
            "ts": summary["generated_at"],
            "summary": summary,
        })
        out = copy.deepcopy(summary)
        out["stored"] = True
        out["snapshot_count"] = len(prev_rows) + 1
        out["snapshot_id"] = str(written.get("hash") or "")[:12]
        return out

    def remove_last(self) -> bool:
        """删除最近一条经验快照并重串哈希链；返回是否删了。"""
        if self.log_path is not None and not self.verify().get("ok"):
            self.last_error = "chain_broken"
            return False
        rows = self.entries(strict=True)
        if not rows:
            return False
        kept = rows[:-1]
        self._rewrite(kept)
        return True

    def clear(self) -> int:
        """清空经验摘要（不动饮食记录/审计）；返回清除条数。"""
        if self.log_path is not None and not self.verify().get("ok"):
            count = len(_read_jsonl(self.log_path))
        else:
            count = len(self.entries(strict=True))
        self._rewrite([])
        return count

    # ------------------------------------------------------------ 展示/诊断
    @staticmethod
    def format_summary(summary: dict | None, *, compact: bool = True) -> str:
        if not isinstance(summary, dict):
            return "还没有饮食经验记录，先确认几顿再来看看。"
        dishes = summary.get("frequent_dishes") or []
        gaps = summary.get("recurring_gaps") or []
        alerts = summary.get("alert_stats") or {}
        delta = summary.get("preference_delta") or {}
        pref_changes = summary.get("preference_changes") or []
        if not dishes and not gaps and not pref_changes and not alerts.get("alert_rounds"):
            return "还没有足够的饮食记录，先记几顿再来看看。"
        parts: list[str] = []
        if dishes:
            top = "、".join(f"{d.get('dish')}×{int(d.get('count', 0) or 0)}"
                             for d in dishes[:2] if d.get("dish"))
            if top:
                parts.append(f"最常做 {top}")
        if gaps:
            part = "、".join(f"{g.get('label', g.get('key', ''))}"
                              f"({int(g.get('days', 0) or 0)}天)"
                              for g in gaps[:2])
            if part:
                parts.append(f"反复缺口 {part}")
        rate = alerts.get("confirmation_rate")
        if rate is not None and alerts.get("alert_rounds"):
            parts.append(f"提醒确认 {int(alerts.get('ack_count', 0) or 0)}/"
                         f"{int(alerts.get('alert_rounds', 0) or 0)}")
        added = list(delta.get("added_tags") or []) + list(
            delta.get("added_ingredients") or [])
        removed = list(delta.get("removed_tags") or []) + list(
            delta.get("removed_ingredients") or [])
        if added:
            parts.append("新避开 " + "、".join(added[:3]))
        elif removed:
            parts.append("恢复 " + "、".join(removed[:3]))
        elif pref_changes:
            last = pref_changes[-1]
            bits = list(last.get("tags") or []) + list(
                last.get("ingredients") or [])
            if bits:
                parts.append(f"最近偏好 {last.get('action', '') or 'set'} "
                             + "、".join(bits[:3]))
        head = "经验参考（本地）：" if compact else "本地经验摘要："
        tail = "；可清空，非医疗建议" if compact else "；仅日常参考，可清空。"
        return head + "；".join(parts) + tail

    def describe_storage(self) -> dict:
        return {
            "log_path": str(self.log_path) if self.log_path else "",
            "diet_path": str(self.diet_path) if self.diet_path else "",
            "audit_path": str(self.audit_path) if self.audit_path else "",
            "profile_path": str(self.profile_path) if self.profile_path else "",
            "lookback_days": RETENTION_DAYS,
            "max_snapshots": MAX_SNAPSHOTS,
            "log_format": "append_only_sha256_chain",
            "disclaimer": "本地经验摘要仅作日常参考，不是医疗建议；可随时清空。",
        }