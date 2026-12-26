#!/usr/bin/env python3
"""灶灵 ZaoLing 管理台（含独立手机补拍页）：单文件 HTML + Python 标准库 HTTP 服务。

一个端口（默认 8770）、一个入口、一套鉴权与品牌：
  今日看板 · 记录与报告 · 菜谱与食材（内含「家里的食材本」与拍照入本） · 场景预设 · 通知与硬件 · 模拟灶灵
  `/` 是管理台；`/capture` 是独立的手机补拍页（与管理台同一品牌/上传界面/同源 API/同一 `--token`，
  但不含管理台导航与看板；拍照入本不单独占 Tab，管理台只在「菜谱与食材 → 家里的食材本」保留入口与状态）。

设计纪律：
- HTTP 只用标准库（http.server / json / csv / mimetypes），不新增 Flask/前端构建依赖；
  手机补拍复用 `kitchen.photo_inbox.PhotoInbox`（Pillow 验图，沿用板端已有依赖）；
- 只读本机 `data/audit.jsonl`、`diet_log.jsonl`、`ui_events.jsonl` 等既有真源，
  不造一份平行数据库；导出 CSV/HTML 直接复用 audit 证据链；
- 所有写操作（应用预设 / 模拟 / 补拍上传）都是显式 POST，模拟器**不写真实审计链**；
- 手机通过局域网访问：`python3 scripts/console.py --lan --port 8770`
  （共享网络建议加 `--token ...`，全站统一校验，不再有第二个端口/第二套 token）。
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import mimetypes
import os
import re
import sys
import threading

# 447MB 板端：复核/日报/导出/菜谱证据会扫描全部审计与照片，多个浏览器标签或
# QA 并发请求同时进入会瞬间复制多份大列表并拖死 SSH/8770；这里串行化重接口。
_AUDIT_HEAVY_LOCK = threading.RLock()
import time
import urllib.parse
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import audit_log as audit_mod  # noqa: E402
from kitchen import brand as brand_mod  # noqa: E402
from kitchen import feedback as feedback_mod  # noqa: E402
from kitchen import household_presets as presets_mod  # noqa: E402
from kitchen import pantry_store  # noqa: E402
from kitchen import state as state_mod  # noqa: E402
from kitchen import voice_profiles as voice_profiles_mod  # noqa: E402
from kitchen.user_text import (friendly_patrol_detail,  # noqa: E402
                               friendly_patrol_summary, friendly_status,
                               looks_technical)

DEFAULT_PORT = 8770
DEFAULT_HOST = "127.0.0.1"
MAX_BODY = 64 * 1024
HEARTBEAT_FRESH_SEC = 90.0     # board_state / audit / ui_events 任一心跳在该窗口内 → 板端在线
LOGO_PATH = ROOT / "board_app" / "icon.png"


def _safe_error_message(exc, fallback: str = "请求没成功，请检查后再试") -> str:
    """HTTP 用户可见错误：只保留中文业务提示，内部异常/英文诊断统一换自然中文。"""
    text = str(exc or "").strip()
    if (text and re.search(r"[\u4e00-\u9fff]", text)
            and not looks_technical(text)):
        return friendly_status(text, fallback=fallback)
    return fallback


def _display_audit_meta(meta: dict) -> dict:
    """审计详情里的点位摘要/隐患按用户态展示；原始诊断仍保留在 audit.jsonl。"""
    src = meta if isinstance(meta, dict) else {}
    out = dict(src)
    detail = out.get("detail")
    if isinstance(detail, list):
        safe_detail = []
        for p in detail:
            if not isinstance(p, dict):
                safe_detail.append(p)
                continue
            item = dict(p)
            if "summary" in item:
                item["summary"] = friendly_patrol_detail(item.get("summary") or "")
            if isinstance(item.get("hazards"), list):
                item["hazards"] = [_display_hazard(h)
                                   for h in item.get("hazards") or []]
            safe_detail.append(item)
        out["detail"] = safe_detail
    if isinstance(out.get("abnormal"), list):
        out["abnormal"] = [_display_hazard(x) for x in out.get("abnormal") or []]
    return out


def _display_hazard(h) -> str:
    if isinstance(h, dict):
        return friendly_patrol_detail(h.get("item") or "", fallback="待确认")
    return friendly_patrol_detail(h, fallback="待确认")


def _logo_bytes() -> bytes:
    """官方透明底 ZaoLing 图标（board_app/icon.png），用作管理台 logo 与 favicon。"""
    try:
        return LOGO_PATH.read_bytes()
    except OSError:
        return b""


def _logo_data_uri() -> str:
    data = _logo_bytes()
    if data:
        return "data:image/png;base64," + base64.b64encode(data).decode("ascii")
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
           "<rect width='64' height='64' rx='14' fill='#ffb56b'/>"
           "<text x='32' y='44' text-anchor='middle' font-size='34' font-weight='700' fill='#0b2423'>灶</text></svg>")
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")

KIND_LABELS = {"patrol": "巡检", "pool": "食材池", "select": "选菜", "cook": "做菜", "diet": "饮食"}
RISK_LABELS = {"safe": "安全", "warn": "留意", "danger": "危险", "unknown": "待判定"}
AUDIT_KINDS = ("patrol", "pool", "select", "cook", "diet")
REVIEW_STATUS_LABELS = {"reviewed": "已复核", "flagged": "需跟进"}


def _audit_photo_name(entry: dict) -> str:
    rel = str((entry or {}).get("photo") or "").strip()
    if not rel:
        return ""
    return os.path.basename(rel.replace("\\", "/"))


def _audit_photo_status(entry: dict, line: int, issue_lines: dict[int, str]) -> tuple[str, str]:
    """返回 (photo_status, photo_name)；status ∈ ok / missing / mismatch / none。"""
    rel = str(entry.get("photo") or "").strip()
    declared = str(entry.get("photo_sha256") or "").strip()
    name = _audit_photo_name(entry)
    if not rel and not declared:
        return "none", ""
    reason = issue_lines.get(int(line))
    if reason == "hash_mismatch":
        return "mismatch", name
    if reason or not rel or not name:
        return "missing", name
    return "ok", name


def _now(now_fn=None) -> float:
    return float(now_fn() if callable(now_fn) else time.time())


def _safe_float(raw, default: float = 0.0) -> float:
    if isinstance(raw, bool):
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if math.isfinite(v) else default


def _day_bounds(now: float) -> tuple[float, float, str]:
    lt = time.localtime(now)
    start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return start, start + 86400.0, time.strftime("%Y-%m-%d", lt)


def _fmt_time(ts) -> str:
    try:
        t = float(ts)
    except (TypeError, ValueError, OverflowError):
        return "-"
    if not math.isfinite(t) or t <= 0:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def _read_json(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _read_jsonl_tail(path: Path, limit: int) -> list[dict]:
    """从文件尾部倒读最后 limit 条 dict，避免看板每次轮询解析整份 ui_events/审计。"""
    out_rev: list[dict] = []
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            buf = b""
            while pos > 0 and len(out_rev) < limit:
                step = min(65536, pos)
                pos -= step
                f.seek(pos)
                chunk = f.read(step) + buf
                lines = chunk.split(b"\n")
                if pos > 0:
                    buf = lines[0]
                    lines = lines[1:]
                else:
                    buf = b""
                for bline in reversed(lines):
                    line = bline.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        out_rev.append(obj)
                        if len(out_rev) >= limit:
                            break
    except OSError:
        return []
    return list(reversed(out_rev[:limit]))


def _read_jsonl(path: Path, limit: int = 0) -> list[dict]:
    if not path.is_file():
        return []
    if limit and limit > 0:
        return _read_jsonl_tail(path, int(limit))
    out: list[dict] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        return []
    return out


def _load_recipes_raw(path: Path) -> list[dict]:
    obj = _read_json(path)
    if not obj:
        return []
    recs = obj.get("recipes")
    if not isinstance(recs, list):
        return []
    return [r for r in recs if isinstance(r, dict)]


def _recipe_needs(rec: dict) -> list[str]:
    out: list[str] = []
    for key in ("needs", "extra_needs"):
        vals = rec.get(key)
        if isinstance(vals, list):
            for x in vals:
                s = str(x).strip()
                if s and s not in out:
                    out.append(s)
    return out


def _simple_recommend(recipes: list[dict], available: list[str], top_k: int = 2) -> list[dict]:
    """纯标准库兜底推荐（与 cooking.recommend 的分组/等权口径一致）。

    正常运行时优先调用 `kitchen.cooking.recommend`；此兜底只在
    精简环境（无 PyYAML 等）下启用，保证管理台模拟器仍可演示。
    """
    have = [str(x).strip() for x in (available or []) if str(x).strip()]
    if not have:
        return []
    have_set = set(have)
    hits = []
    for r in recipes:
        name = str(r.get("name") or "")
        needs = _recipe_needs(r)
        if not name or not needs:
            continue
        matched = [n for n in needs if n in have_set]
        if not matched:
            continue
        # 覆盖度：命中/需求，至少 0.5 或全中
        score = len(matched) / len(needs)
        if not (score >= 0.5):
            continue
        # 分组：按用户点名顺序找主料命中（菜名/primary_ingredients）
        primary = r.get("primary_ingredients") or r.get("main_ingredients") or []
        if isinstance(primary, str):
            primary = [primary]
        group = len(have)
        for idx, q in enumerate(have):
            if q in needs and (q in name or q in [str(x) for x in primary]):
                group = idx
                break
        missing = [n for n in needs if n not in have_set]
        hits.append({
            "name": name, "priority_group": group,
            "recognized_matches": len(matched), "score": round(score, 3),
            "missing": missing, "needs": needs,
            "mins": int(r.get("mins") or 0), "tags": list(r.get("tags") or []),
            "steps": list(r.get("steps") or []), "timers": list(r.get("timers") or []),
        })
    hits.sort(key=lambda x: (x["priority_group"], -x["recognized_matches"],
                             -x["score"], len(x["missing"]), x["mins"], x["name"]))
    seen: list[list[str]] = []
    out: list[dict] = []
    for h in hits:
        hs = list(h["needs"])
        dup = False
        for s in seen:
            u = set(hs) | set(s)
            if u and len(set(hs) & set(s)) / len(u) > 0.6:
                dup = True
                break
        if dup:
            continue
        seen.append(hs)
        out.append(h)
        if len(out) >= top_k:
            break
    return out


def recommend_dishes(ingredients: list[str], recipes: list[dict], top_k: int = 2) -> list[dict]:
    try:
        from kitchen import cooking  # 延迟导入：精简环境不阻塞管理台
        return cooking.recommend(ingredients, top_k=top_k)
    except Exception:  # noqa: BLE001 — 兜底：只做确定性本库匹配
        return _simple_recommend(recipes, ingredients, top_k=top_k)


class Simulator:
    """不接硬件的确定性状态机演练（评委可一键跑完整升级链）。

    - 与真机共用 `kitchen.state` 的 `update_state / risk_level / acknowledge`；
    - 预设安全宽限从 `household.json` 读取并同步给状态机（仅作用于本进程）；
    - 逻辑时钟可手动快进，不等待真实 30/60 秒；
    - 结果不写 audit.jsonl，明确标为模拟。
    """

    def __init__(self, app: "ConsoleApp"):
        self.app = app
        self._lock = threading.RLock()
        self.now = _now(app.now_fn)
        self.state = state_mod.KitchenState(updated_ts=self.now)
        self.risk = "safe"
        self.cue = None
        self.actions: list[str] = []
        self.reply = "模拟灶灵已就绪：先点「灶台开火」，再点「离开厨房」看完整告警链。"
        self.history: list[dict] = []
        self._sync_preset()
        self._record("reset", self.reply, "safe", None, [])

    def _cfg(self) -> dict:
        return presets_mod.runtime_settings(self.app.data_dir)

    def _sync_preset(self) -> dict:
        cfg = self._cfg()
        s = cfg["safety"]
        state_mod.apply_runtime_limits(
            stove_hot_threshold=s["stove_hot_threshold"],
            person_grace_sec=s["person_grace_sec"],
            away_return_grace_sec=s["away_return_grace_sec"],
            ack_sec=s["ack_sec"],
        )
        return cfg

    def _record(self, action: str, reply: str, risk: str, cue: str | None,
                actions: list[str], extra: dict | None = None) -> None:
        row = {
            "ts": self.now, "time": _fmt_time(self.now), "action": action,
            "reply": reply, "risk": risk, "risk_label": RISK_LABELS.get(risk, risk),
            "cue": cue, "actions": list(actions),
        }
        if isinstance(extra, dict):
            row.update(extra)
        self.history.append(row)
        self.history = self.history[-40:]

    def _actions_for(self, risk: str) -> list[str]:
        if risk == "danger":
            return ["screen_alert", "voice_callout", "push"]
        if risk in ("warn", "unknown"):
            return ["screen_alert", "manual_confirm"]
        return ["log_only"]

    def _cue_for(self, risk: str) -> str | None:
        return feedback_mod.RISK_TO_CUE.get(risk)

    def snapshot(self) -> dict:
        cfg = self._cfg()
        st = self.state
        acked = bool(st.acked_until and self.now <= st.acked_until)
        mode_label = "离开厨房" if st.mode == "away" else "在家/厨房有人"
        lim = state_mod.runtime_limits()
        return {
            "now": self.now,
            "time": _fmt_time(self.now),
            "mode": st.mode,
            "mode_label": mode_label,
            "stove_hot": round(float(st.stove_hot), 2),
            "person_present": bool(st.person_present),
            "acked": acked,
            "acked_until": st.acked_until,
            "risk": self.risk,
            "risk_label": RISK_LABELS.get(self.risk, self.risk),
            "cue": self.cue,
            "actions": self.actions,
            "reply": self.reply,
            "history": self.history[-8:],
            "preset": {"id": cfg.get("preset_id"), "label": cfg.get("label") or "默认参数"},
            "limits": {
                "stove_hot_threshold": lim["STOVE_HOT_THRESHOLD"],
                "person_grace_sec": lim["PERSON_GRACE_SEC"],
                "away_return_grace_sec": lim["AWAY_RETURN_GRACE_SEC"],
                "ack_sec": lim["ACK_SEC"],
            },
            "note": "模拟器只演示状态机与反馈，不写入真实审计链，也不触发真实硬件。",
        }

    def reset(self) -> dict:
        with self._lock:
            self.now = _now(self.app.now_fn)
            self.state = state_mod.KitchenState(updated_ts=self.now)
            self.risk = "safe"
            self.cue = None
            self.actions = []
            self.reply = "已重置：厨房有人、灶台已凉。先点「灶台开火」，再点「离开厨房」。"
            self.history = []
            self._sync_preset()
            self._record("reset", self.reply, self.risk, None, [])
            return self.snapshot()

    def _set_time(self, seconds: float) -> None:
        sec = max(0.0, min(3600.0, float(seconds or 0)))
        self.now += sec
        ev = self.state.evolved(self.now)
        self.state = state_mod.update_state(
            ev, ev.stove_hot, ev.person_present, ts=self.now, mode=ev.mode)

    def _refresh_risk(self, *, reply: str, action: str, extra: dict | None = None) -> dict:
        self.risk = state_mod.risk_level(self.state, self.now)
        self.actions = self._actions_for(self.risk)
        self.cue = self._cue_for(self.risk)
        self.reply = reply
        self._record(action, reply, self.risk, self.cue, self.actions, extra)
        return self.snapshot()

    def action(self, action: str, payload: dict | None = None) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        act = str(action or "").strip().lower()
        with self._lock:
            self._sync_preset()
            if act in ("reset", "重置"):
                return self.reset()
            if act in ("leave", "away", "我出门了", "我离开厨房了", "离开厨房", "离开"):
                self.state = state_mod.update_state(
                    self.state, self.state.stove_hot, False, ts=self.now, mode="away")
                grace = state_mod.AWAY_RETURN_GRACE_SEC
                if self.state.stove_hot >= state_mod.STOVE_HOT_THRESHOLD:
                    reply = (f"已切到「离开厨房」：灶台还热（{self.state.stove_hot:.2f}）。"
                             f"我继续盯着；{grace:g} 秒内没看到人回到灶台就升级告警。")
                else:
                    reply = "已切到「离开厨房」：灶台是凉的，我保持待机，等你回来。"
                return self._refresh_risk(reply=reply, action="leave")
            if act in ("return", "home", "回到厨房", "我回来了", "在家"):
                self.state = state_mod.update_state(
                    self.state, self.state.stove_hot, True, ts=self.now, mode="home")
                reply = "已回到「在家/厨房有人」：人在灶台边，风险按现场画面判断。"
                return self._refresh_risk(reply=reply, action="return")
            if act in ("stove_on", "stove_heat", "灶台开火", "开火"):
                self.state = state_mod.update_state(
                    self.state, 0.92, self.state.person_present, ts=self.now,
                    mode=self.state.mode)
                reply = "灶台已开火（热度 0.92）。"
                return self._refresh_risk(reply=reply, action="stove_on")
            if act in ("stove_off", "灶台关火", "关火"):
                self.state = replace(
                    state_mod.update_state(self.state, self.state.stove_hot,
                                           self.state.person_present, ts=self.now,
                                           mode=self.state.mode),
                    stove_hot=0.0, updated_ts=self.now)
                reply = "灶台已关火/变凉（模拟）。"
                return self._refresh_risk(reply=reply, action="stove_off")
            if act in ("ack", "im_here", "我在这里"):
                self.state = state_mod.acknowledge(self.state, self.now)
                reply = (f"已确认「我在这里」：{state_mod.ACK_SEC:g} 秒内不重复升级告警；"
                         "但视觉上仍无人且灶热时，确认窗结束会再次升级。")
                return self._refresh_risk(reply=reply, action="ack")
            if act in ("advance", "快进"):
                try:
                    sec = float(payload.get("seconds") or 30)
                except (TypeError, ValueError, OverflowError):
                    sec = 30.0
                if not math.isfinite(sec):
                    sec = 30.0
                self._set_time(sec)
                self.risk = state_mod.risk_level(self.state, self.now)
                self.actions = self._actions_for(self.risk)
                self.cue = self._cue_for(self.risk)
                if self.risk == "danger":
                    reply = ("🔴 危险告警：厨房无人看管且灶台仍热！触发 屏幕告警 + 本地喊话 + 推送，"
                             "说「我在这里」或「关火」可解除。")
                elif self.risk in ("warn", "unknown"):
                    reply = ("🟡 需要留意：灶台仍热但厨房无人，先屏幕提示并请确认；"
                             "继续超时会升级为危险告警。")
                else:
                    reply = "状态安全：灶台不热、人在场或已确认。"
                self.reply = reply
                self._record("advance", reply, self.risk, self.cue, self.actions,
                             {"seconds": sec})
                return self.snapshot()
            if act in ("what_to_eat", "吃什么", "今天吃什么"):
                raw = payload.get("ingredients")
                if isinstance(raw, str):
                    ings = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
                elif isinstance(raw, list):
                    ings = [str(x).strip() for x in raw if str(x).strip()]
                else:
                    ings = ["西红柿", "鸡蛋", "土豆"]
                if not ings:
                    ings = ["西红柿", "鸡蛋", "土豆"]
                recs = recommend_dishes(ings, self.app.recipes(), top_k=2)
                if not recs:
                    reply = f"按「{'、'.join(ings)}」暂时没匹配到菜谱；可以换一样食材试试。"
                else:
                    names = []
                    for r in recs:
                        miss = r.get("missing") or []
                        tail = f"（还缺 {'、'.join(miss[:3])}）" if miss else "（食材齐）"
                        names.append(f"{r.get('name')}{tail}")
                    reply = (f"按「{'、'.join(ings)}」推荐：{'；'.join(names)}。"
                             "这是本地确定性检索，不让大模型自由编步骤。")
                self.cue = "recognized"
                self.reply = reply
                self.actions = ["log_only"]
                self._record("what_to_eat", reply, self.risk, self.cue, self.actions,
                             {"ingredients": ings,
                              "dishes": [r.get("name") for r in recs]})
                return self.snapshot()
            raise KeyError(f"未知模拟动作：{action!r}")

    def query(self) -> dict:
        return self.snapshot()


class ConsoleApp:
    """管理台数据聚合 + 写操作；与 HTTP 解耦，方便测试直接调用。"""

    def __init__(self, data_dir: str | Path, *, recipes_path: str | Path | None = None,
                 now_fn=None, token: str = "", photo_inbox=None):
        self.data_dir = Path(data_dir)
        self.recipes_path = Path(recipes_path) if recipes_path else ROOT / "kitchen" / "recipes.json"
        self.now_fn = now_fn or time.time
        self.token = str(token or "")
        self._lock = threading.RLock()
        self._recipes_cache: list[dict] | None = None
        self._photo_inbox = photo_inbox
        self._photo_inbox_lock = threading.Lock()
        self._pantry_lock = threading.Lock()
        self._review_lock = threading.Lock()
        self._audit_cache: dict = {"key": None, "identity": None, "offset": 0,
                                  "prefix_sha": "", "entries": [], "history_id": 0}
        self._audit_history_seq = 0
        self._csv_row_cache: dict = {"history_id": 0, "rows": []}
        self._csv_diet_cache: dict = {"key": None, "lines": []}
        self._chain_cache: dict = {"key": None, "identity": None, "offset": 0,
                                  "prefix_sha": "", "count": 0, "prev_hash": "",
                                  "result": None}
        self._photo_verify_cache: dict = {"key": None, "result": None}
        self._csv_cache: dict = {"key": None, "text": ""}
        self._html_cache: dict = {"key": None, "limit": None, "text": ""}
        # 2026-12-25 启动自愈：硬断电造成的 NUL 空洞/坏行先备份再原子修复，
        # 管理台不再展示 bad_json 断链；纯 hash_mismatch（合法 JSON 篡改）保持原样。
        try:
            from . import log_health as _log_health
            _rep = _log_health.repair_data_logs(self.data_dir)
            for _it in _rep.get("files", []):
                if _it.get("repaired"):
                    print(f"[console] 日志自愈：{Path(_it['file']).name} 保留 {_it['lines_kept']} 行"
                          f"（剔除 {_it['lines_removed']} 坏行，NUL {_it['nul_bytes']} 字节，"
                          f"备份 {Path(_it['backup']).name}）", flush=True)
        except Exception:  # noqa: BLE001 — 自愈失败不阻断管理台启动
            pass
        self.simulator = Simulator(self)

    @property
    def photo_inbox(self):
        """统一站复用的手机补拍收件箱：根目录 = data_dir/photo_inbox。

        鉴权统一由 ConsoleApp.authorize 负责，这里不再给 PhotoInbox 单独 token；
        延迟初始化，避免只读看板的测试/启动在无补拍需求时提前建目录。
        """
        if self._photo_inbox is None:
            with self._photo_inbox_lock:
                if self._photo_inbox is None:
                    from kitchen.photo_inbox import PhotoInbox
                    self._photo_inbox = PhotoInbox(self.data_dir / "photo_inbox", token="")
        return self._photo_inbox

    # ------------------------------------------------------------ 家里的食材本
    def pantry_path(self) -> Path:
        """全屋共享食材池真源：管理台、板端烹饪、手机补图识别、口述共用。"""
        return self.data_dir / pantry_store.DEFAULT_FILENAME

    @staticmethod
    def _pantry_norm(raw) -> str:
        return pantry_store.normalize_name(raw)

    def _read_pantry(self) -> dict:
        return pantry_store.load(self.pantry_path())

    def pantry_payload(self) -> dict:
        with self._pantry_lock:
            return pantry_store.payload(self.pantry_path())

    def pantry_add(self, names, *, source: str = "manual", note: str = "") -> dict:
        with self._pantry_lock:
            return pantry_store.add_items(
                self.pantry_path(), names, source=source, note=note,
                now=_now(self.now_fn))

    def pantry_remove(self, name: str) -> dict:
        with self._pantry_lock:
            return pantry_store.remove_item(
                self.pantry_path(), name, now=_now(self.now_fn))

    def pantry_update(self, name: str, *, note: str | None = None) -> dict:
        with self._pantry_lock:
            return pantry_store.update_note(
                self.pantry_path(), name, note=note, now=_now(self.now_fn))

    # ---- data access ----
    def audit_path(self) -> Path:
        return self.data_dir / "audit.jsonl"

    def diet_log_path(self) -> Path:
        return self.data_dir / "diet_log.jsonl"

    def diet_profile_path(self) -> Path:
        return self.data_dir / "diet_profile.json"

    def resume_path(self) -> Path:
        return self.data_dir / "resume.json"

    def ui_events_path(self) -> Path:
        return self.data_dir / "ui_events.jsonl"

    def recipes(self) -> list[dict]:
        if self._recipes_cache is None:
            self._recipes_cache = _load_recipes_raw(self.recipes_path)
        return self._recipes_cache

    def _metrics_json(self) -> dict | None:
        for p in (self.data_dir / "metrics.json", ROOT / "data" / "metrics.json"):
            obj = _read_json(p)
            if obj:
                return obj
        return None

    @staticmethod
    def _audit_stat(path: Path):
        """返回 (cache_key, identity, size)；不存在时 (None, None, 0)。"""
        try:
            st = path.stat()
        except OSError:
            return None, None, 0
        identity = (str(path), int(st.st_dev), int(st.st_ino))
        key = identity + (int(st.st_size), int(st.st_mtime_ns))
        return key, identity, int(st.st_size)

    def _audit_entries(self) -> list[dict]:
        """读取审计记录：文件追加时只解析新增尾部，并校验旧前缀未被改写。

        巡检每 20s 追加一条，旧实现每次缓存失效都全量重读+JSON 解析 2000+
        行（板端约 0.8s）；这里按 inode + 偏移增量读取，并用前缀 SHA-256 防止
        原地篡改旧记录后仍复用旧结果。
        """
        path = self.audit_path()
        key, identity, size = self._audit_stat(path)
        with self._lock:
            c = self._audit_cache
            if key is not None and c.get("key") == key:
                return c.get("entries") or []
            identity_same = (identity is not None
                             and c.get("identity") == identity)
            offset = int(c.get("offset") or 0)
            prev_entries = c.get("entries") or []
            prev_sha = str(c.get("prefix_sha") or "")
            can_incremental = (identity_same and offset > 0
                               and size >= offset and bool(prev_sha))
        raw = None
        try:
            raw = path.read_bytes()
        except OSError:
            raw = None
        if raw is not None and can_incremental:
            prefix_ok = hashlib.sha256(raw[:offset]).hexdigest() == prev_sha
            if prefix_ok:
                entries = list(prev_entries)
                tail = raw[offset:]
                if tail:
                    for bline in tail.splitlines():
                        if not bline.strip():
                            continue
                        try:
                            obj = json.loads(bline.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if isinstance(obj, dict):
                            entries.append(obj)
                if key is not None:
                    with self._lock:
                        # 读文件期间若又追加了，下一次请求会按新 size 再增量。
                        # history_id 在「旧前缀未变、仅追加」时保持不变，供
                        # CSV 行缓存复用旧行；全量重读/篡改/截断则换新 id。
                        hist = int(c.get("history_id") or 0) or self._next_audit_history_id()
                        self._audit_cache = {
                            "key": key, "identity": identity, "offset": len(raw),
                            "prefix_sha": hashlib.sha256(raw).hexdigest(),
                            "entries": entries, "history_id": hist,
                        }
                return entries
        try:
            entries = audit_mod.read_audit(path)
        except Exception:  # noqa: BLE001 — 坏行/权限不崩管理台
            entries = _read_jsonl(path)
        if key is not None:
            try:
                if raw is None:
                    raw = path.read_bytes()
            except OSError:
                raw = None
            # 读取期间文件可能已变化：只有 size 与 raw 对齐才缓存，避免下次
            # 增量读取从错误偏移开始。
            if raw is not None and len(raw) == size:
                with self._lock:
                    self._audit_cache = {
                        "key": key, "identity": identity, "offset": size,
                        "prefix_sha": hashlib.sha256(raw).hexdigest(),
                        "entries": entries,
                        "history_id": self._next_audit_history_id(),
                    }
        return entries

    def _next_audit_history_id(self) -> int:
        with self._lock:
            self._audit_history_seq = int(self._audit_history_seq) + 1
            return self._audit_history_seq

    def _verify_chain_incremental(self, raw: bytes, prev_hash: str,
                                  old_count: int) -> tuple[dict, str, int]:
        """从已校验的前缀之后继续校验哈希链（与 verify_audit_chain 语义一致）。"""
        events: list[tuple[int, dict]] = []
        count = old_count
        for bline in raw.splitlines():
            if not bline.strip():
                continue
            count += 1
            try:
                obj = json.loads(bline.decode("utf-8"))
            except UnicodeDecodeError:
                return ({"ok": False, "count": count - 1, "broken_at": count,
                         "reason": "bad_utf8"}, prev_hash, old_count)
            except json.JSONDecodeError:
                return ({"ok": False, "count": count - 1, "broken_at": count,
                         "reason": "bad_json"}, prev_hash, old_count)
            if not isinstance(obj, dict):
                return ({"ok": False, "count": count - 1, "broken_at": count,
                         "reason": "bad_entry"}, prev_hash, old_count)
            events.append((count, obj))
        prev = prev_hash
        for line_no, e in events:
            claimed = e.get("hash", "")
            expect = hashlib.sha256(
                (prev + audit_mod._canonical(e)).encode("utf-8")).hexdigest()
            if not isinstance(claimed, str) or claimed != expect or e.get("prev_hash", "") != prev:
                return ({"ok": False, "count": old_count + len(events),
                         "broken_at": line_no, "reason": "hash_mismatch"},
                        prev, old_count)
            prev = claimed
        return ({"ok": True, "count": old_count + len(events),
                 "broken_at": None, "reason": ""}, prev, old_count + len(events))

    def _audit_chain_cached(self, audit_file: str | Path | None = None) -> dict:
        """哈希链复核缓存：追加后只校验新增行，旧记录未变不再重算全链。

        旧实现巡检每追加一条就重读+重解析+重哈希 2000+ 条（板端约 1.5s），
        直接拖慢复核/日报/导出接口；合并前缀 SHA-256 后仍能发现旧记录被改。
        """
        path = Path(audit_file) if audit_file else self.audit_path()
        key, identity, size = self._audit_stat(path)
        with self._lock:
            c = self._chain_cache
            if key is not None and c.get("key") == key:
                return dict(c.get("result") or {})
            identity_same = (identity is not None
                             and c.get("identity") == identity)
            offset = int(c.get("offset") or 0)
            prev_sha = str(c.get("prefix_sha") or "")
            prev_result = c.get("result")
            can_incremental = (identity_same and offset > 0
                               and size >= offset and bool(prev_sha)
                               and isinstance(prev_result, dict)
                               and bool(prev_result.get("ok")))
            prev_hash = str(c.get("prev_hash") or "")
            prev_count = int(c.get("count") or 0)
        raw = None
        try:
            raw = path.read_bytes()
        except OSError:
            raw = None
        if raw is not None and can_incremental:
            if hashlib.sha256(raw[:offset]).hexdigest() == prev_sha:
                result, new_prev, new_count = self._verify_chain_incremental(
                    raw[offset:], prev_hash, prev_count)
                if result.get("ok"):
                    if key is not None:
                        with self._lock:
                            self._chain_cache = {
                                "key": key, "identity": identity, "offset": len(raw),
                                "prefix_sha": hashlib.sha256(raw).hexdigest(),
                                "count": new_count, "prev_hash": new_prev,
                                "result": result,
                            }
                elif key is not None:
                    # 断链结果也缓存，避免坏文件反复全量校验；下次文件变化时
                    # 因为 result 非 ok 会退回完整校验重新确认。
                    with self._lock:
                        self._chain_cache = {
                            "key": key, "identity": identity, "offset": len(raw),
                            "prefix_sha": hashlib.sha256(raw).hexdigest(),
                            "count": new_count, "prev_hash": new_prev,
                            "result": result,
                        }
                return dict(result)
        try:
            result = audit_mod.verify_audit_chain(path)
        except Exception:  # noqa: BLE001
            result = {"ok": False, "count": len(self._audit_entries()), "broken_at": None,
                      "reason": "审计链校验不可用"}
        if key is not None:
            if raw is None:
                try:
                    raw = path.read_bytes()
                except OSError:
                    raw = None
            if raw is not None and len(raw) == size:
                last_hash = ""
                if result.get("ok"):
                    for bline in reversed(raw.splitlines()):
                        if not bline.strip():
                            continue
                        try:
                            obj = json.loads(bline.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            obj = None
                        if isinstance(obj, dict):
                            last_hash = str(obj.get("hash") or "")
                        break
                cached_result = dict(result)
                with self._lock:
                    self._chain_cache = {
                        "key": key, "identity": identity, "offset": size,
                        "prefix_sha": hashlib.sha256(raw).hexdigest(),
                        "count": int(result.get("count") or 0),
                        "prev_hash": last_hash,
                        "result": cached_result,
                    }
        return dict(result)

    def _audit_photos_dir_key(self, audit_file: Path):
        d = audit_file.parent / "audit_photos"
        try:
            st = d.stat()
            return (str(d), int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns))
        except OSError:
            return None

    def _photo_verify_cached(self, audit_file: Path | None = None,
                             *, force: bool = False) -> dict:
        """照片证据复核缓存：审计与 audit_photos 目录没变时直接复用结果。

        巡检每 20s 追加一条记录时，旧实现会让整份照片缓存失效并重 stat 2000+
        张图（板端约 0.8s/次）。这里在审计前缀未变、仅尾部追加时只校验新增
        条目；目录中照片被删除/新增（hash 校验结果可能变）或用户点「刷新复核」
        时仍做完整重检，不牺牲篡改/缺图发现能力。
        """
        path = Path(audit_file) if audit_file else self.audit_path()
        audit_key = self._audit_stat(path)[0]
        dir_key = self._audit_photos_dir_key(path)
        key = (audit_key, dir_key)
        entries = self._audit_entries()
        with self._lock:
            c = self._photo_verify_cache
            if audit_key is not None and not force:
                if c.get("key") == key and isinstance(c.get("result"), dict):
                    return dict(c["result"])
                ca = c.get("audit_key")
                # 仅审计文件尾部追加（audit_key 变、同一 history_id）才增量；
                # 目录变化但审计未变（删图/换图）或历史被重写则完整校验。
                if (isinstance(c.get("result"), dict)
                        and ca is not None and ca != audit_key
                        and int(c.get("history_id") or 0) > 0
                        and int(c.get("history_id") or 0) == int(
                            self._audit_cache.get("history_id") or 0)
                        and self._audit_cache.get("entries") is entries
                        and int(c.get("count") or 0) <= len(entries)):
                    prev_count = int(c.get("count") or 0)
                    prev_photos = c["result"]
                    hist_id = int(c.get("history_id") or 0)
                    incremental = (prev_count, prev_photos, hist_id)
                else:
                    incremental = None
            else:
                incremental = None
        if incremental is not None:
            prev_count, prev_photos, hist_id = incremental
            try:
                delta = audit_mod.verify_photos(path, entries[prev_count:])
            except Exception:  # noqa: BLE001
                delta = None
            if delta is not None:
                issues = list(prev_photos.get("issues") or [])
                for it in delta.get("issues") or []:
                    item = dict(it)
                    try:
                        item["line"] = int(item.get("line") or 0) + prev_count
                    except (TypeError, ValueError):
                        pass
                    issues.append(item)
                photos = {
                    "ok": bool(prev_photos.get("ok")) and bool(delta.get("ok")),
                    "total": int(prev_photos.get("total") or 0) + int(delta.get("total") or 0),
                    "ok_count": int(prev_photos.get("ok_count") or 0) + int(delta.get("ok_count") or 0),
                    "missing": int(prev_photos.get("missing") or 0) + int(delta.get("missing") or 0),
                    "mismatch": int(prev_photos.get("mismatch") or 0) + int(delta.get("mismatch") or 0),
                    "issues": issues,
                }
                if audit_key is not None:
                    with self._lock:
                        self._photo_verify_cache = {
                            "key": key, "audit_key": audit_key, "result": photos,
                            "history_id": hist_id, "count": len(entries),
                        }
                return dict(photos)
        try:
            photos = audit_mod.verify_photos(path, entries)
        except Exception:  # noqa: BLE001
            photos = {"ok": False, "total": 0, "ok_count": 0, "missing": 0,
                      "mismatch": 0, "issues": []}
        if audit_key is not None:
            with self._lock:
                hist_id = 0
                if self._audit_cache.get("entries") is entries:
                    hist_id = int(self._audit_cache.get("history_id") or 0)
                self._photo_verify_cache = {
                    "key": key, "audit_key": audit_key, "result": dict(photos),
                    "history_id": hist_id, "count": len(entries),
                }
                if force:
                    # 强制复核后让 HTML 导出缓存失效，避免继续复用旧校验结论。
                    self._html_cache = {"key": None, "limit": None, "text": ""}
        return dict(photos)

    def _diet_entries(self) -> list[dict]:
        return _read_jsonl(self.diet_log_path())

    def _device_status(self, now: float) -> dict:
        """板端实时状态：以真实心跳（board_state / audit / ui_events 最新时间）判在线，
        不把「没有上电事件」误报成「待机/未连接」。"""
        state_obj = _read_json(self.data_dir / "board_state.json") or {}
        events = _read_jsonl(self.ui_events_path(), limit=80)
        power = None
        for e in reversed(events):
            if str(e.get("event") or "").startswith("power_"):
                power = e
                break
        try:
            power_ts = float((power or {}).get("ts") or 0) or None
        except (TypeError, ValueError):
            power_ts = None
        power_age = None if power_ts is None else max(0.0, now - power_ts)
        power_fresh = power_age is not None and power_age <= 300.0
        ev = str((power or {}).get("event") or "")

        # 实时心跳候选：board_state.updated_ts / 最新 audit / 最新 ui_event（任一最新者）
        hb: list[tuple[float, str]] = []
        try:
            bs_ts = float(state_obj.get("updated_ts") or 0)
        except (TypeError, ValueError):
            bs_ts = 0.0
        if bs_ts > 0:
            hb.append((bs_ts, "board_state"))
        audit_ts = 0.0
        for e in reversed(_read_jsonl(self.audit_path(), limit=5)):
            try:
                t = float(e.get("ts") or 0)
            except (TypeError, ValueError):
                t = 0.0
            if t > 0:
                audit_ts = t
                break
        if audit_ts > 0:
            hb.append((audit_ts, "audit.jsonl"))
        ui_ts = 0.0
        for e in reversed(events):
            try:
                t = float(e.get("ts") or 0)
            except (TypeError, ValueError):
                t = 0.0
            if t > 0:
                ui_ts = t
                break
        if ui_ts > 0:
            hb.append((ui_ts, "ui_events.jsonl"))
        heartbeat_ts, heartbeat_source = max(hb, key=lambda x: x[0]) if hb else (None, None)
        hb_age = None if heartbeat_ts is None else max(0.0, now - heartbeat_ts)

        mode = str(state_obj.get("mode") or "").strip().lower()
        mode_labels = {"home": "值守中", "away": "离开厨房"}
        if heartbeat_ts is None:
            online = None
            state = "waiting"
            mode_label = "等待心跳"
            label = "等待板端心跳"
        elif hb_age is not None and hb_age <= HEARTBEAT_FRESH_SEC:
            online = True
            state = "online"
            if power_fresh and ev == "power_sleep":
                mode_label = "休眠省电中"
            elif power_fresh and ev == "power_dim":
                mode_label = "降亮待机中"
            elif mode in mode_labels:
                mode_label = mode_labels[mode]
            elif power_fresh and ev == "power_wake":
                mode_label = "已唤醒"
            else:
                mode_label = "运行中"
            label = f"在线 · {mode_label}"
        else:
            online = False
            state = "offline"
            mode_label = "心跳超时"
            label = "离线"
        sources = {}
        for ts, src in hb:
            sources[src] = {"ts": ts, "time": _fmt_time(ts), "age_sec": round(max(0.0, now - ts), 1)}
        return {
            "state": state,
            "label": label,
            "online": online,
            "realtime": True,
            "mode": mode or None,
            "mode_label": mode_label,
            "heartbeat_ts": heartbeat_ts,
            "heartbeat_time": _fmt_time(heartbeat_ts) if heartbeat_ts else "-",
            "heartbeat_age_sec": round(hb_age, 1) if hb_age is not None else None,
            "heartbeat_source": heartbeat_source,
            "heartbeat_sources": sources,
            "fresh_window_sec": HEARTBEAT_FRESH_SEC,
            "stove_hot": state_obj.get("stove_hot"),
            "person_present": state_obj.get("person_present"),
            "last_risk": state_obj.get("last_risk"),
            "ts": power_ts,
            "time": _fmt_time(power_ts),
            "backlight": (power or {}).get("backlight"),
            "latest_event": ev or None,
            "power_fresh": power_fresh,
            "stale": not bool(online),
        }

    def _diet_summary(self, now: float) -> dict:
        start, end, today = _day_bounds(now)
        rows = [e for e in self._diet_entries()
                if str(e.get("date") or "") == today
                or (start <= float(e.get("ts") or 0) < end)]
        meals = len(rows)
        kcal = 0.0
        gaps: list[str] = []
        for e in rows:
            nut = e.get("nutrition") if isinstance(e.get("nutrition"), dict) else {}
            totals = nut.get("totals") if isinstance(nut.get("totals"), dict) else {}
            try:
                kcal += float(totals.get("kcal") or 0)
            except (TypeError, ValueError):
                pass
        # 用既有 nutrition.summarize 算 gaps（仅当可用，避免重复逻辑）
        try:
            from kitchen import nutrition
            prof = _read_json(self.diet_profile_path()) or {}
            members = prof.get("members") if isinstance(prof.get("members"), list) else None
            if members is None:
                try:
                    from kitchen import nutrition_data as nd
                    members = [nd.DEFAULT_PROFILE]
                except Exception:  # noqa: BLE001
                    members = []
            summary = nutrition.summarize(rows, members, date=today)
            kcal = float(summary["nutrients"]["kcal"]["actual"])
            gaps = list(summary.get("gaps") or [])
            member_labels = list(summary.get("profile_labels") or [])
        except Exception:  # noqa: BLE001 — 管理台缺营养模块时仍给出餐次/kcal
            member_labels = []
        gap_labels = {
            "veg": "蔬菜", "protein": "蛋白质", "calcium": "钙", "iron": "铁",
            "vitc": "维C", "fiber": "纤维", "soy_nuts": "豆制品",
            "animal": "鱼禽肉蛋", "grain": "主食", "sodium_high": "少盐",
            "kcal": "能量", "tuber": "薯类", "fruit": "水果", "dairy": "奶类",
        }
        return {
            "date": today,
            "meals": meals,
            "kcal": round(kcal, 1),
            "gaps": gaps[:6],
            "gap_labels": [gap_labels.get(g, g) for g in gaps[:6]],
            "member_labels": member_labels,
            "range_note": "粗估 ±30%，仅作日常参考，非医疗/营养处方",
        }

    # ------------------------------------------------------------ 复核标记 / 记录与报告
    def review_marks_path(self) -> Path:
        """管理台复核标记账本（独立于 audit.jsonl，不写回/不篡改审计哈希链）。"""
        return self.data_dir / "audit_reviews.json"

    def _read_review_marks(self) -> dict:
        obj = _read_json(self.review_marks_path()) or {}
        marks = obj.get("marks") if isinstance(obj.get("marks"), dict) else {}
        return {str(k): v for k, v in marks.items() if isinstance(v, dict)}

    def _write_review_marks(self, marks: dict) -> None:
        path = self.review_marks_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        payload = {"updated_at": _now(self.now_fn), "marks": marks}
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _review_counts(self, entries: list[dict], marks: dict) -> dict:
        hashes = {str(e.get("hash") or "") for e in entries}
        reviewed = flagged = 0
        for h in hashes:
            m = marks.get(h)
            if not isinstance(m, dict):
                continue
            st = str(m.get("status") or "")
            if st == "reviewed":
                reviewed += 1
            elif st == "flagged":
                flagged += 1
        total = len(entries)
        return {"total": total, "reviewed": reviewed, "flagged": flagged,
                "pending": max(0, total - reviewed - flagged)}

    def review_mark(self, hash_value: str, status: str, note: str = "") -> dict:
        """标记/取消复核：写 data_dir/audit_reviews.json，不修改 audit.jsonl。"""
        h = str(hash_value or "").strip()
        st = str(status or "").strip()
        if not h:
            return {"ok": False, "_code": 400, "error": "缺少记录 hash"}
        if st not in ("reviewed", "flagged", "unmark"):
            return {"ok": False, "_code": 400, "error": "复核状态只能是 reviewed / flagged / unmark"}
        entries = self._audit_entries()
        hashes = [str(e.get("hash") or "") for e in entries]
        if h not in hashes:
            matches = [x for x in hashes if x.startswith(h)]
            if len(matches) != 1:
                return {"ok": False, "_code": 404, "error": "审计记录不存在"}
            h = matches[0]
        with self._review_lock:
            marks = self._read_review_marks()
            if st == "unmark":
                marks.pop(h, None)
                saved = None
            else:
                now = _now(self.now_fn)
                saved = {"status": st, "note": str(note or "").strip()[:300],
                         "ts": now, "time": _fmt_time(now)}
                marks[h] = saved
            self._write_review_marks(marks)
            counts = self._review_counts(entries, marks)
        return {"ok": True, "hash": h, "review": saved, "review_counts": counts}

    def _audit_item(self, entry: dict, line: int, photo_status: str,
                    photo_name: str, marks: dict) -> dict:
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        ts = entry.get("ts")
        kind = str(entry.get("kind") or "patrol")
        action = str(entry.get("action") or "")
        risk = str(meta.get("risk") or entry.get("risk") or "")
        h = str(entry.get("hash") or "")
        cue = ""
        if isinstance(meta.get("feedback"), dict):
            cue = str(meta["feedback"].get("cue") or "")
        review = marks.get(h) if isinstance(marks.get(h), dict) else None
        return {
            "line": line,
            "ts": ts,
            "time": _fmt_time(ts),
            "kind": kind,
            "kind_label": KIND_LABELS.get(kind, kind or "事件"),
            "action": action,
            "title": friendly_patrol_summary(
                entry.get("title") or action or "事件", fallback="事件"),
            "summary": friendly_patrol_summary(
                entry.get("summary") or ""),
            "risk": risk,
            "risk_label": RISK_LABELS.get(risk, ""),
            "dish": str(meta.get("dish") or ""),
            "cue": cue,
            "hash": h,
            "hash_short": h[:12],
            "prev_hash": str(entry.get("prev_hash") or ""),
            "photo": str(entry.get("photo") or ""),
            "photo_name": photo_name,
            "photo_status": photo_status,
            "photo_ok": photo_status == "ok",
            "photo_sha256": str(entry.get("photo_sha256") or ""),
            "meta": _display_audit_meta(meta),
            "review": review,
        }

    def review_payload(self, *, kind: str = "all", review: str = "all",
                       only_photo: bool = False, limit: int = 24,
                       offset: int = 0, force_verify: bool = False) -> dict:
        """记录与报告：审计证据时间线 + 完整性校验 + 巡检/烹饪截图 + 复核标记。"""
        entries = self._audit_entries()
        audit_file = self.audit_path()
        chain = self._audit_chain_cached(audit_file)
        photos = self._photo_verify_cached(audit_file, force=force_verify)
        issue_lines = {}
        for it in (photos.get("issues") or []):
            try:
                issue_lines[int(it.get("line"))] = str(it.get("reason") or "")
            except (TypeError, ValueError):
                continue
        marks = self._read_review_marks()
        rows = []
        for line, e in enumerate(entries, 1):
            pstatus, pname = _audit_photo_status(e, line, issue_lines)
            rows.append({"line": line, "entry": e, "status": pstatus, "name": pname})

        counts = {k: 0 for k in AUDIT_KINDS}
        for r in rows:
            k = str(r["entry"].get("kind") or "")
            if k in counts:
                counts[k] += 1
        total = len(rows)
        with_photo = sum(1 for r in rows if r["status"] == "ok")
        patrol_rounds = [r for r in rows
                         if r["entry"].get("kind") == "patrol"
                         and r["entry"].get("action") == "round"]
        patrol_with_photo = sum(1 for r in patrol_rounds if r["status"] == "ok")
        recipe_rows = [r for r in rows
                       if r["entry"].get("kind") in ("pool", "select", "cook")]
        recipe_with_photo = sum(1 for r in recipe_rows if r["status"] == "ok")
        cook_rows = [r for r in rows if r["entry"].get("kind") == "cook"]
        cook_with_photo = sum(1 for r in cook_rows if r["status"] == "ok")
        risk_rounds = 0
        for r in patrol_rounds:
            meta = r["entry"].get("meta") if isinstance(r["entry"].get("meta"), dict) else {}
            if str(meta.get("risk") or r["entry"].get("risk") or "").lower() in ("warn", "danger", "unknown"):
                risk_rounds += 1
        ack_count = sum(1 for r in rows if r["entry"].get("kind") == "patrol"
                        and r["entry"].get("action") == "ack")

        now = _now(self.now_fn)
        start, end, today = _day_bounds(now)
        today_rows = []
        for r in rows:
            try:
                ts = float(r["entry"].get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if start <= ts < end:
                today_rows.append(r)
        today_photo = sum(1 for r in today_rows if r["status"] == "ok")

        problems = [str(x) for x in (photos.get("issues") or [])[:8]]
        checks = [
            {"id": "chain", "label": "哈希链完整性",
             "level": "ok" if chain.get("ok") else "bad",
             "detail": (f"哈希链 OK · {chain.get('count', total)} 条记录逐条校验通过"
                        if chain.get("ok") else
                        f"哈希链断裂于第 {chain.get('broken_at')} 条（{chain.get('reason') or 'unknown'}）")},
            {"id": "photos", "label": "照片证据校验",
             "level": "ok" if photos.get("ok") else "bad",
             "detail": (f"照片证据 {photos.get('ok_count', 0)}/{photos.get('total', 0)} 通过 SHA-256 校验"
                        if photos.get("ok") else
                        f"照片缺失 {photos.get('missing', 0)} · 哈希不一致 {photos.get('mismatch', 0)}")},
            {"id": "patrol", "label": "巡检带图证据",
             "level": ("ok" if (not patrol_rounds or patrol_with_photo == len(patrol_rounds)) else "warn"),
             "detail": f"{patrol_with_photo}/{len(patrol_rounds)} 轮巡检带有效截图" + (
                 f" · 风险巡检 {risk_rounds} 次 · 我在这里确认 {ack_count} 次" if patrol_rounds else " · 还没有巡检轮次")},
            {"id": "recipe", "label": "烹饪步骤带图证据",
             "level": ("ok" if (not recipe_rows or recipe_with_photo == len(recipe_rows)) else "warn"),
             "detail": (f"{recipe_with_photo}/{len(recipe_rows)} 条烹饪事件带有效截图 · 做菜 {cook_with_photo}/{len(cook_rows)} 条带图"
                        if recipe_rows else "还没有食材池 / 选菜 / 做菜事件")},
            {"id": "report", "label": "报告可导出",
             "level": "ok" if (total == 0 or (chain.get("ok") and photos.get("ok"))) else "warn",
             "detail": "单文件 HTML（内嵌截图）/ 复盘 CSV / 今日家庭日报 Markdown"},
        ]
        rev_counts = self._review_counts(entries, marks)
        if total == 0:
            conclusion = {"ok": False, "level": "empty", "label": "还没有复盘记录",
                          "detail": "完成一次巡检或做菜后，这里会出现可复核的截图证据与报告。"}
        elif (not chain.get("ok")) or (not photos.get("ok")):
            conclusion = {"ok": False, "level": "bad", "label": "需要人工复核",
                          "detail": f"完整性检查未通过：{checks[0]['detail']}；{checks[1]['detail']}"}
        elif any(c["level"] == "warn" for c in checks):
            conclusion = {"ok": False, "level": "warn", "label": "有缺图项，建议人工复核",
                          "detail": f"哈希链与照片校验通过，但存在未带截图的巡检/烹饪事件；待复核 {rev_counts['pending']} 条"}
        else:
            conclusion = {"ok": True, "level": "ok", "label": "证据链完整 · 可复核",
                          "detail": f"哈希链 {total} 条通过 · 截图证据 {with_photo}/{total} 条通过校验 · 待复核 {rev_counts['pending']} 条"}

        kind_norm = kind if kind in ("all", "recipe", "pool", "select", "cook", "patrol", "diet") else "all"
        review_norm = review if review in ("all", "pending", "reviewed", "flagged") else "all"
        try:
            limit_n = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            limit_n = 24
        try:
            offset_n = max(0, int(offset))
        except (TypeError, ValueError):
            offset_n = 0

        def keep(r):
            e = r["entry"]
            k = str(e.get("kind") or "")
            if kind_norm == "recipe":
                if k not in ("pool", "select", "cook"):
                    return False
            elif kind_norm != "all" and k != kind_norm:
                return False
            if only_photo and r["status"] != "ok":
                return False
            m = marks.get(str(e.get("hash") or ""))
            st = str(m.get("status") or "") if isinstance(m, dict) else ""
            if review_norm == "pending":
                if st in ("reviewed", "flagged"):
                    return False
            elif review_norm in ("reviewed", "flagged") and st != review_norm:
                return False
            return True

        filtered = [r for r in reversed(rows) if keep(r)]
        page = filtered[offset_n:offset_n + limit_n]
        items = [self._audit_item(r["entry"], r["line"], r["status"], r["name"], marks) for r in page]
        return {
            "ok": True,
            "generated_at": now,
            "generated_time": _fmt_time(now),
            "date_today": today,
            "total": total,
            "counts": counts,
            "with_photo": with_photo,
            "without_photo": total - with_photo,
            "chain": {
                "ok": bool(chain.get("ok")),
                "count": int(chain.get("count", total) or 0),
                "broken_at": chain.get("broken_at"),
                "reason": str(chain.get("reason") or ""),
            },
            "photos": {
                "ok": bool(photos.get("ok")),
                "total": int(photos.get("total", 0) or 0),
                "ok_count": int(photos.get("ok_count", 0) or 0),
                "missing": int(photos.get("missing", 0) or 0),
                "mismatch": int(photos.get("mismatch", 0) or 0),
                "issues": problems,
            },
            "coverage": {
                "patrol_rounds": len(patrol_rounds),
                "patrol_with_photo": patrol_with_photo,
                "recipe_events": len(recipe_rows),
                "recipe_with_photo": recipe_with_photo,
                "cook_events": len(cook_rows),
                "cook_with_photo": cook_with_photo,
                "risk_rounds": risk_rounds,
                "ack_count": ack_count,
            },
            "checks": checks,
            "conclusion": conclusion,
            "review_counts": rev_counts,
            "today": {
                "date": today,
                "total": len(today_rows),
                "with_photo": today_photo,
            },
            "filter": {"kind": kind_norm, "review": review_norm,
                       "only_photo": bool(only_photo)},
            "offset": offset_n,
            "limit": limit_n,
            "filtered_total": len(filtered),
            "has_more": offset_n + len(items) < len(filtered),
            "items": items,
        }

    def daily_report_markdown(self) -> str:
        """今日家庭日报（Markdown）：巡检 / 告警 / 做菜 / 营养 / 证据复核。"""
        d = self.dashboard()
        now = _now(self.now_fn)
        start, end, today = _day_bounds(now)
        entries = self._audit_entries()
        photos = self._photo_verify_cached(self.audit_path())
        issue_lines = {}
        for it in (photos.get("issues") or []):
            try:
                issue_lines[int(it.get("line"))] = str(it.get("reason") or "")
            except (TypeError, ValueError):
                continue
        today_rows = []
        with_photo = 0
        for line, e in enumerate(entries, 1):
            try:
                ts = float(e.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if start <= ts < end:
                st, _ = _audit_photo_status(e, line, issue_lines)
                if st == "ok":
                    with_photo += 1
                today_rows.append((line, e, st))
        diet = d.get("diet") or {}
        dev = d.get("device") or {}
        lines = [
            f"# 灶灵 ZaoLing · 家庭日报 {today}",
            "",
            f"- 生成时间：{_fmt_time(now)}",
            f"- 数据源：`audit.jsonl`（今日 {len(today_rows)} 条，带有效截图 {with_photo} 条）+ `diet_log.jsonl`",
            "",
            "## 今日概览",
            "",
            f"- 巡检：{d.get('patrol_rounds', 0)} 轮；风险事件 {d.get('risk_events', 0)} 次"
            f"（留意 {d['risk_by_level'].get('warn', 0)} · 危险 {d['risk_by_level'].get('danger', 0)}"
            f" · 待判定 {d['risk_by_level'].get('unknown', 0)}）；我在这里确认 {d.get('ack_count', 0)} 次",
            f"- VLM 调用：{d.get('vlm_calls', 0)} 次；预筛跳过 {d['prefilter'].get('skipped', 0)} 次"
            f"（省 {d['prefilter'].get('skip_pct', 0)}%）",
            f"- 做菜：开始 {d.get('cook_started', 0)} 道 · 完成 {d.get('cook_done', 0)} 道"
            + (f"（{'、'.join(d.get('dishes_today') or [])}）" if d.get("dishes_today") else ""),
            f"- 营养粗估：{diet.get('meals', 0)} 餐 · {diet.get('kcal', 0)} 千卡"
            + (f" · 缺口：{'、'.join(diet.get('gap_labels') or [])}" if diet.get("gap_labels") else "")
            + "（±30% 粗估，非医疗/营养处方）",
            f"- 设备：{dev.get('label') or ('在线' if dev.get('online') else '等待心跳/离线')}",
            "",
            "## 证据与复核",
            "",
            f"- 哈希链：{'✅ OK · ' + str(d['chain'].get('count', len(entries))) + ' 条' if d['chain'].get('ok') else '❌ 断裂于第 ' + str(d['chain'].get('broken_at')) + ' 条'}",
            f"- 照片证据：{'✅ ' + str(photos.get('ok_count', 0)) + '/' + str(photos.get('total', 0)) + ' 通过校验' if photos.get('ok') else '❌ 缺失 ' + str(photos.get('missing', 0)) + ' · 哈希不一致 ' + str(photos.get('mismatch', 0))}",
            f"- 今日带图事件：{with_photo}/{len(today_rows)}",
            "- 导出：单文件 HTML 复盘报告（内嵌截图）/ 复盘 CSV / 本日报 Markdown",
            "",
            "## 今日事件（最新在前）",
            "",
        ]
        if today_rows:
            for line, e, st in reversed(today_rows[-30:]):
                kind = str(e.get("kind") or "patrol")
                meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
                hm = _fmt_time(e.get("ts"))[11:16]
                risk = str(meta.get("risk") or e.get("risk") or "")
                risk_txt = f" · {RISK_LABELS.get(risk, risk)}" if risk else ""
                photo_txt = "有截图" if st == "ok" else ("截图缺失" if st == "missing" else ("截图校验不一致" if st == "mismatch" else "无截图"))
                _sum = friendly_patrol_summary(e.get("summary") or "")
                _title = friendly_patrol_summary(
                    e.get("title") or e.get("action") or "事件", fallback="事件")
                lines.append(f"- {hm} [{KIND_LABELS.get(kind, kind)}{risk_txt}] {_title}"
                             f" —— {_sum}（证据：{photo_txt}）")
        else:
            lines.append("- 今日暂无事件记录。")
        lines += ["", "## 说明", "",
                  "- 复核标记在管理台 `记录与报告` 中维护，存放在 `audit_reviews.json`，不写回 `audit.jsonl`、不改变审计哈希链。",
                  "- 巡检/烹饪截图来自设备审计归档 `audit_photos/`，按内容 SHA-256 去重与校验。", ""]
        return "\n".join(lines)

    def dashboard(self) -> dict:
        now = _now(self.now_fn)
        start, end, today = _day_bounds(now)
        entries = self._audit_entries()
        today_rows = []
        for e in entries:
            try:
                ts = float(e.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if start <= ts < end:
                today_rows.append(e)
        patrol_rounds = 0
        risk_events = 0
        risk_by_level = {"warn": 0, "danger": 0, "unknown": 0}
        ack_count = 0
        vlm_calls = 0
        prefilter_skipped = 0
        prefilter_total = 0
        prefilter_analyzed = 0
        cook_started = 0
        cook_done = 0
        dishes: list[str] = []
        for e in today_rows:
            kind, action = str(e.get("kind") or ""), str(e.get("action") or "")
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            if kind == "patrol" and action == "round":
                patrol_rounds += 1
                risk = str(meta.get("risk") or e.get("risk") or "").lower()
                if risk in risk_by_level:
                    risk_events += 1
                    risk_by_level[risk] += 1
                pf = meta.get("prefilter") if isinstance(meta.get("prefilter"), dict) else {}
                try:
                    prefilter_total += int(pf.get("total") or 0)
                    prefilter_analyzed += int(pf.get("analyzed") or 0)
                    prefilter_skipped += int(pf.get("skipped") or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    vlm_calls += int(meta.get("vlm_calls") or pf.get("analyzed") or 0)
                except (TypeError, ValueError):
                    pass
            elif kind == "patrol" and action == "ack":
                ack_count += 1
            elif kind == "cook" and action == "start":
                cook_started += 1
            elif kind == "cook" and action == "done":
                cook_done += 1
                dish = str(meta.get("dish") or e.get("title") or "").strip()
                if dish:
                    dishes.append(dish)
        skip_pct = (round(100.0 * prefilter_skipped / prefilter_total, 1)
                    if prefilter_total > 0 else 0.0)
        chain = self._audit_chain_cached(self.audit_path())
        recent_entries = entries[-12:]
        recent_start = len(entries) - len(recent_entries) + 1
        try:
            # 看板只展示最近 12 条，不必每次刷新都哈希全部历史照片（447MB 板端
            # 在审计/照片增长到 800+ 后会把 /api/dashboard 拖到超时并堆积线程）。
            photos = audit_mod.verify_photos(self.audit_path(), recent_entries,
                                             start_line=recent_start)
        except TypeError:
            # 兼容旧测试替身/旧函数签名
            try:
                photos = audit_mod.verify_photos(self.audit_path(), entries)
            except Exception:  # noqa: BLE001
                photos = {"issues": []}
        except Exception:  # noqa: BLE001
            photos = {"issues": []}
        issue_lines = {}
        for it in (photos.get("issues") or []):
            try:
                issue_lines[int(it.get("line"))] = str(it.get("reason") or "")
            except (TypeError, ValueError):
                continue
        recent = []
        for j, e in enumerate(reversed(recent_entries)):
            line = len(entries) - j
            pstatus, pname = _audit_photo_status(e, line, issue_lines)
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            recent.append({
                "ts": e.get("ts"), "time": _fmt_time(e.get("ts")),
                "kind": e.get("kind") or "patrol",
                "kind_label": KIND_LABELS.get(str(e.get("kind") or ""), e.get("kind") or "事件"),
                "action": e.get("action") or "",
                "title": friendly_patrol_summary(
                    e.get("title") or e.get("action") or "事件", fallback="事件"),
                "summary": friendly_patrol_summary(
                    e.get("summary") or ""),
                "risk": meta.get("risk") or e.get("risk") or "",
                "hash": str(e.get("hash") or "")[:12],
                "cue": (meta.get("feedback") or {}).get("cue") if isinstance(meta.get("feedback"), dict) else "",
                "photo_name": pname,
                "photo_status": pstatus,
                "photo_ok": pstatus == "ok",
            })
        return {
            "date": today,
            "now": now,
            "now_time": _fmt_time(now),
            "patrol_rounds": patrol_rounds,
            "risk_events": risk_events,
            "risk_by_level": risk_by_level,
            "ack_count": ack_count,
            "vlm_calls": vlm_calls,
            "prefilter": {
                "total": prefilter_total, "analyzed": prefilter_analyzed,
                "skipped": prefilter_skipped, "skip_pct": skip_pct,
            },
            "cook_started": cook_started,
            "cook_done": cook_done,
            "dishes_today": dishes[:8],
            "diet": self._diet_summary(now),
            "device": self._device_status(now),
            "recent_events": recent,
            "audit_total": len(entries),
            "chain": {
                "ok": bool(chain.get("ok")),
                "count": int(chain.get("count", len(entries)) or 0),
                "broken_at": chain.get("broken_at"),
                "reason": chain.get("reason") or "",
            },
            "has_audit": self.audit_path().is_file(),
        }

    def presets_payload(self) -> dict:
        return {
            "presets": presets_mod.list_presets(),
            "current": presets_mod.current_state(self.data_dir),
            "defaults": {
                "voice": {"patrol": "沉稳男声", "recipe": "亲切女声"},
                "safety": state_mod.runtime_limits(),
            },
        }

    def preview_preset(self, preset_id: str) -> dict:
        return presets_mod.preview(self.data_dir, preset_id)

    def apply_preset(self, preset_id: str) -> dict:
        with self._lock:
            res = presets_mod.apply_preset(self.data_dir, preset_id, now=_now(self.now_fn))
            self.simulator._sync_preset()
            return res

    def restore_preset(self) -> dict:
        with self._lock:
            res = presets_mod.restore_previous(self.data_dir)
            self.simulator._sync_preset()
            return res

    def save_hardware_settings(self, payload: dict) -> dict:
        """管理台「硬件状态与参数」保存：安全阈值 / 闲时省电 / 音色。"""
        with self._lock:
            res = presets_mod.save_hardware_settings(
                self.data_dir, payload or {}, now=_now(self.now_fn))
            self.simulator._sync_preset()
            return dict(res, report=self.notify_payload())

    def recipe_detail(self, name: str) -> dict | None:
        """单道菜谱完整做法（供管理台点击卡片查看详情）。"""
        target = str(name or "").strip()
        if not target:
            return None
        for r in self.recipes():
            if str(r.get("name") or "").strip() == target:
                steps = [str(x) for x in (r.get("steps") or []) if str(x).strip()]
                timers = []
                for t in (r.get("timers") or []):
                    if isinstance(t, dict):
                        timers.append({
                            "at": t.get("at"),
                            "sec": t.get("sec"),
                            "say": str(t.get("say") or ""),
                        })
                return {
                    "name": str(r.get("name") or ""),
                    "mins": r.get("mins") or 0,
                    "tags": list(r.get("tags") or []),
                    "needs": _recipe_needs(r),
                    "primary_ingredients": list(r.get("primary_ingredients") or r.get("main_ingredients") or []),
                    "extra_needs": list(r.get("extra_needs") or []),
                    "steps": steps,
                    "steps_count": len(steps),
                    "timers": timers,
                    "source": str(r.get("source") or ""),
                    "evidence": self._recipe_evidence(target),
                }
        return None

    def _recipe_evidence(self, dish_name: str) -> dict:
        """这道菜最近做菜步骤的审计截图（管理台菜谱详情里可直接看实拍复核）。"""
        entries = self._audit_entries()
        photos = self._photo_verify_cached(self.audit_path())
        issue_lines = {}
        for it in (photos.get("issues") or []):
            try:
                issue_lines[int(it.get("line"))] = str(it.get("reason") or "")
            except (TypeError, ValueError):
                continue
        rows = []
        for line, e in enumerate(entries, 1):
            if str(e.get("kind") or "") != "cook":
                continue
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            dish = str(meta.get("dish") or "").strip()
            title = str(e.get("title") or "")
            if dish != dish_name and not (not dish and dish_name in title):
                continue
            pstatus, pname = _audit_photo_status(e, line, issue_lines)
            rows.append({
                "ts": e.get("ts"),
                "time": _fmt_time(e.get("ts")),
                "action": str(e.get("action") or ""),
                "title": friendly_patrol_summary(
                    e.get("title") or "", fallback="事件"),
                "summary": friendly_patrol_summary(
                    e.get("summary") or ""),
                "step": meta.get("idx") if meta.get("idx") is not None else meta.get("step"),
                "steps_total": meta.get("total") or meta.get("steps_total") or meta.get("total_steps"),
                "via": str(meta.get("via") or ""),
                "photo_name": pname,
                "photo_status": pstatus,
                "photo_ok": pstatus == "ok",
                "hash_short": str(e.get("hash") or "")[:12],
            })
        return {"total": len(rows), "with_photo": sum(1 for x in rows if x["photo_ok"]),
                "rows": rows[-8:][::-1]}

    def recipes_payload(self, query: str = "") -> dict:
        recs = self.recipes()
        q = str(query or "").strip().lower()
        matched = []
        for r in recs:
            hay = " ".join([
                str(r.get("name") or ""),
                " ".join(str(x) for x in (r.get("needs") or [])),
                " ".join(str(x) for x in (r.get("tags") or [])),
                " ".join(str(x) for x in (r.get("extra_needs") or [])),
            ]).lower()
            if not q or q in hay:
                matched.append({
                    "name": r.get("name") or "",
                    "mins": r.get("mins") or 0,
                    "tags": list(r.get("tags") or []),
                    "needs": _recipe_needs(r),
                    "steps_count": len(r.get("steps") or []),
                    "primary_ingredients": list(r.get("primary_ingredients") or r.get("main_ingredients") or []),
                })
        metrics = self._metrics_json() or {}
        rmeta = metrics.get("recipes") if isinstance(metrics.get("recipes"), dict) else {}
        pool_names = sorted({n for r in recs for n in _recipe_needs(r)})
        pool_n, covered_n, ratio = len(pool_names), 0, None
        source = "实时读取菜谱库"
        try:
            from kitchen import cooking
            st = cooking.coverage_stats(recs)
            pool_n, covered_n, ratio = int(st["pool"]), int(st["covered"]), st["ratio"]
            pool_names = sorted({str(x) for g in cooking.COMMON_INGREDIENTS.values() for x in g})
        except Exception:  # noqa: BLE001 — 精简环境兜底：分母退化为 needs 并集
            covered_n = len(pool_names)
            ratio = 1.0 if pool_n else 0.0
            if rmeta:
                pool_n = int(rmeta.get("ingredient_pool") or pool_n)
                covered_n = int(rmeta.get("ingredient_covered") or covered_n)
                ratio = rmeta.get("coverage_ratio", ratio)
                source = "data/metrics.json"
        try:
            size_bytes = self.recipes_path.stat().st_size
        except OSError:
            size_bytes = 0
        return {
            "total": len(recs),
            "matched": len(matched),
            "query": query,
            "items": matched[:500],
            "file_bytes": size_bytes,
            "file_kb": round(size_bytes / 1024.0, 1),
            "pool": pool_n,
            "covered": covered_n,
            "coverage_ratio": ratio,
            "pool_names": pool_names,
            "metrics_source": source,
            "note": "菜谱步骤来自本地 recipes.json 真值库，模型只负责识别/抽取，不自由编步骤。",
        }

    def notify_payload(self) -> dict:
        from kitchen import notifier
        channel = notifier.normalize_channel()
        f_id, f_secret, f_open = notifier.feishu_config()
        f_missing = [name for name, val in (
            ("FEISHU_APP_ID", f_id), ("FEISHU_APP_SECRET", f_secret),
            ("FEISHU_OPEN_ID", f_open)) if not val]
        feishu_ready = not f_missing
        channels = [
            {"id": "feishu", "label": "飞书机器人",
             "ready": feishu_ready,
             "detail": ("机器人私聊凭据已配置（环境变量注入，不回显）" if feishu_ready
                        else "缺少 " + " / ".join(f_missing)),
             "default": channel == "feishu"},
            {"id": "serverchan", "label": "Server酱",
             "ready": notifier.channel_ready("serverchan"),
             "detail": "WX_SENDKEY 已配置" if notifier.channel_ready("serverchan") else "未配置 WX_SENDKEY",
             "default": channel == "serverchan"},
            {"id": "wxpusher", "label": "WxPusher",
             "ready": notifier.channel_ready("wxpusher"),
             "detail": "WXPUSHER_APP_TOKEN + WXPUSHER_UID 已配置"
             if notifier.channel_ready("wxpusher") else "未配置 WxPusher 凭据",
             "default": channel == "wxpusher"},
            {"id": "wecom", "label": "企业微信",
             "ready": False, "detail": "预留接口位（未实现，不冒充已接通）"},
            {"id": "hardware", "label": "屏幕 + 语音 + 补光灯",
             "ready": True, "detail": "板端主进程直接执行；状态见右欄"},
        ]
        device = self._device_status(_now(self.now_fn))
        power_bench = _read_json(self.app_root() / "data" / "board_power_test.json") or {}
        wake_preview = power_bench.get("wake_preview") if isinstance(power_bench, dict) else []
        wake_ms = {}
        if isinstance(wake_preview, list):
            for ev in wake_preview:
                if isinstance(ev, dict) and ev.get("trigger") and ev.get("preview_ms") is not None:
                    wake_ms[str(ev["trigger"])] = ev["preview_ms"]
        active = presets_mod.load_active(self.data_dir) or {}
        cfg = presets_mod.runtime_settings(self.data_dir)
        s_cfg = cfg["safety"]
        if active.get("custom"):
            base = active.get("base_label") or "默认参数"
            source = f"自定义（基于 {base}）"
        else:
            source = str(active.get("label") or "默认阈值")
        defaults = presets_mod.default_hardware_settings()
        voice_options = voice_profiles_mod.voice_options()
        return {
            "channel": channel or None,
            "channels": channels,
            "device": device,
            "wake_preview": wake_ms,
            "voice": cfg["voice"],
            "voice_options": voice_options,
            "voice_examples": {
                mode: next(
                    (str(o.get("example_text") or "")
                     for o in voice_options.get(mode, [])
                     if o.get("id") == (cfg["voice"].get(mode) or {}).get("id")),
                    "")
                for mode in ("patrol", "recipe")
            },
            "safety": {
                "stove_hot_threshold": s_cfg["stove_hot_threshold"],
                "person_grace_sec": s_cfg["person_grace_sec"],
                "away_return_grace_sec": s_cfg["away_return_grace_sec"],
                "ack_sec": s_cfg["ack_sec"],
                "source": source,
            },
            "power": dict(cfg["power"]),
            "defaults": defaults,
            "custom": bool(active.get("custom")),
            "hot_reload": True,
            "hot_reload_note": "保存后板端 App 约 1–2 秒自动热更新安全阈值/省电；音色下次播报即生效，无需重启。",
            "feedback_spec": feedback_mod.spec_rows(),
            "feedback_note": "声光电屏规范由板端主进程执行并写入 audit_log 的 feedback 元数据；页面只展示规范与设备状态。",
        }

    def notify_test(self, channel: str | None = None) -> dict:
        """从管理台发一条真实测试消息（复用 notifier 同一通道逻辑，失败如实返回）。"""
        from kitchen import notifier
        ch = notifier.normalize_channel(channel or None)
        labels = {"feishu": "飞书机器人", "serverchan": "Server酱", "wxpusher": "WxPusher"}
        if not ch:
            return {"ok": False, "channel": None, "error": "未配置通知通道"}
        if ch not in labels:
            return {"ok": False, "channel": ch, "error": "不支持的通知通道"}
        if not notifier.channel_ready(ch):
            return {"ok": False, "channel": ch, "label": labels[ch],
                    "error": "通道凭据未配置，未发送"}
        ok = bool(notifier.send_wechat(
            channel=ch, title=f"{brand_mod.BRAND_TITLE} · 通知自检",
            content="管理台通知通道测试：当前通道已接通，告警推送将默认走这里。"))
        if ok:
            msg = ("测试消息已发送，请查看飞书私聊" if ch == "feishu"
                   else "测试消息已发送")
            return {"ok": True, "channel": ch, "label": labels[ch], "message": msg}
        err = "发送失败：请检查机器人凭据、机主 Open ID 或网络"
        return {"ok": False, "channel": ch, "label": labels[ch],
                "error": err, "message": err}

    def app_root(self) -> Path:
        return ROOT

    def export_csv_text(self) -> str:
        now = _now(self.now_fn)
        _, _, today = _day_bounds(now)
        diet_path = self.diet_log_path()
        try:
            dst = diet_path.stat()
            diet_key = (str(diet_path), int(dst.st_dev), int(dst.st_ino),
                        int(dst.st_size), int(dst.st_mtime_ns))
        except OSError:
            diet_key = None
        audit_key = self._audit_stat(self.audit_path())[0]
        cache_key = (audit_key, diet_key, today)
        with self._lock:
            if audit_key is not None and self._csv_cache.get("key") == cache_key:
                return str(self._csv_cache.get("text") or "")
        entries = self._audit_entries()
        with self._lock:
            hist = int(self._audit_cache.get("history_id") or 0)
        header = ",".join(["record_type", "date", "time", "ts", "kind", "action",
                           "title", "summary", "risk", "dish", "hash", "meta_json"]) + "\r\n"
        # 旧前缀 bytes 未变（仅在尾部追加）时，按 history_id 复用已编码行，
        # 避免巡检每 20s 追加一条就重新 json.dumps/csv 编码全部 2000+ 行。
        with self._lock:
            row_cache = self._csv_row_cache
            if int(row_cache.get("history_id") or 0) != hist:
                row_cache = {"history_id": hist, "rows": []}
                self._csv_row_cache = row_cache
            rows = list(row_cache.get("rows") or [])
        if len(rows) > len(entries):
            rows = rows[:len(entries)]
        if len(rows) < len(entries):
            buf = io.StringIO()
            w = csv.writer(buf)
            for e in entries[len(rows):]:
                meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
                ts_text = _fmt_time(e.get("ts"))
                buf.seek(0)
                buf.truncate(0)
                w.writerow([
                    "audit", ts_text[:10], ts_text,
                    e.get("ts") or "", e.get("kind") or "", e.get("action") or "",
                    e.get("title") or "", e.get("summary") or "",
                    meta.get("risk") or e.get("risk") or "",
                    meta.get("dish") or "", e.get("hash") or "",
                    json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                ])
                rows.append(buf.getvalue())
            with self._lock:
                row_cache["rows"] = list(rows)
        diet_entries = self._diet_entries()
        with self._lock:
            dcache = self._csv_diet_cache
            if dcache.get("key") == diet_key and len(dcache.get("lines") or []) == len(diet_entries):
                diet_lines = list(dcache.get("lines") or [])
            else:
                diet_lines = []
                dbuf = io.StringIO()
                dw = csv.writer(dbuf)
                for e in diet_entries:
                    nut = e.get("nutrition") if isinstance(e.get("nutrition"), dict) else {}
                    totals = nut.get("totals") if isinstance(nut.get("totals"), dict) else {}
                    dbuf.seek(0)
                    dbuf.truncate(0)
                    dw.writerow([
                        "diet", str(e.get("date") or today), _fmt_time(e.get("ts")),
                        e.get("ts") or "", "diet", "meal", e.get("dish") or "",
                        f"kcal≈{totals.get('kcal', 0)}", "", e.get("dish") or "",
                        e.get("hash") or "",
                        json.dumps({"totals": totals, "servings": e.get("servings")},
                                   ensure_ascii=False, separators=(",", ":")),
                    ])
                    diet_lines.append(dbuf.getvalue())
                self._csv_diet_cache = {"key": diet_key, "lines": list(diet_lines)}
        text = "\ufeff" + header + "".join(rows) + "".join(diet_lines)
        if audit_key is not None:
            with self._lock:
                self._csv_cache = {"key": cache_key, "text": text}
        return text

    def export_html_text(self, limit: int = 50, *, force_verify: bool = False) -> str:
        audit_file = self.audit_path()
        cache_key = (self._audit_stat(audit_file)[0],
                     self._audit_photos_dir_key(audit_file), int(limit))
        if not force_verify and cache_key[0] is not None:
            with self._lock:
                c = self._html_cache
                if c.get("key") == cache_key and c.get("limit") == int(limit):
                    return str(c.get("text") or "")
        try:
            from scripts import audit_report
        except Exception:  # noqa: BLE001 — 直接脚本运行时按路径加载
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "audit_report", ROOT / "scripts" / "audit_report.py")
            mod = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(mod)
            audit_report = mod
        entries = self._audit_entries()
        chain = self._audit_chain_cached(audit_file)
        photos = self._photo_verify_cached(audit_file, force=force_verify)
        doc, _ = audit_report.build_html(
            audit_file, limit=limit, title="灶灵 ZaoLing · 复盘报告",
            entries=entries, chain=chain, photos=photos)
        if cache_key[0] is not None:
            with self._lock:
                self._html_cache = {"key": cache_key, "limit": int(limit), "text": doc}
        return doc

    # ---- simulator ----
    def sim_action(self, action: str, payload: dict | None = None) -> dict:
        return self.simulator.action(action, payload or {})

    def sim_reset(self) -> dict:
        return self.simulator.reset()

    def sim_query(self) -> dict:
        return self.simulator.query()

    def authorize(self, path: str, headers) -> bool:
        if not self.token:
            return True
        if str(headers.get("X-Console-Token") or "") == self.token:
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        return (q.get("token") or [""])[0] == self.token


# ---------------------------------------------------------------------------
# Single-file HTML (inline CSS/JS, no external assets)
# ---------------------------------------------------------------------------
PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>灶灵 ZaoLing · 管理台</title>
<link rel="icon" id="favicon" type="image/png">
<style>
:root{
  --bg:#071c1b; --bg2:#0a2523; --panel:#0e302d; --panel2:#123a36;
  --line:#1d4d48; --line2:#28635c; --text:#eef8f5; --muted:#9cbcb6;
  --orange:#f29a4a; --orange2:#ffb56b; --teal:#35c2a8; --red:#ee5c64;
  --amber:#ffc14d; --blue:#7db8ff; --shadow:0 10px 30px rgba(0,0,0,.28);
  --radius:16px; --font:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans SC","Segoe UI",sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);font-family:var(--font);font-size:15px;line-height:1.5}
body{background:radial-gradient(1200px 600px at 85% -10%,#123b37 0%,var(--bg) 55%) fixed}
a{color:inherit}
button{font-family:inherit}
.wrap{max-width:1080px;margin:0 auto;padding:18px 14px 48px}
.top{display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:14px}
.brand{display:flex;gap:12px;align-items:center;min-width:0}
.logo{width:50px;height:50px;display:flex;align-items:center;justify-content:center;flex:0 0 auto;filter:drop-shadow(0 6px 14px rgba(242,154,74,.24))}
.logo img{width:50px;height:50px;display:block;object-fit:contain}
.brand h1{font-size:20px;line-height:1.2;margin:0;letter-spacing:.3px}
.brand h1 span{font-size:12px;font-weight:600;color:var(--orange2);border:1px solid rgba(242,154,74,.42);padding:2px 7px;border-radius:99px;vertical-align:2px;margin-left:4px}
.brand p{margin:4px 0 0;color:var(--muted);font-size:12.5px}
.pill{display:inline-flex;align-items:center;gap:7px;padding:7px 12px;border-radius:99px;background:var(--panel);border:1px solid var(--line2);font-size:12.5px;white-space:nowrap}
.pill i{width:8px;height:8px;border-radius:99px;background:var(--teal);box-shadow:0 0 0 3px rgba(53,194,168,.16);display:inline-block}
.pill.sleep i{background:var(--blue)} .pill.warn i{background:var(--amber)} .pill.bad i{background:var(--red)}
nav.tabs{display:flex;gap:8px;overflow-x:auto;padding:4px 2px 10px;scrollbar-width:none}
nav.tabs::-webkit-scrollbar{display:none}
.tab-btn{flex:0 0 auto;border:1px solid var(--line);background:rgba(14,48,45,.72);color:var(--muted);padding:10px 15px;border-radius:12px;font-size:14px;font-weight:600;cursor:pointer;transition:.15s}
.tab-btn:hover{border-color:var(--line2);color:var(--text)}
.tab-btn.active{background:linear-gradient(135deg,rgba(242,154,74,.2),rgba(53,194,168,.14));color:#fff;border-color:rgba(242,154,74,.55);box-shadow:inset 0 0 0 1px rgba(255,181,107,.1)}
section.tab{display:none;animation:fade .18s ease}
section.tab.active{display:block}
@keyframes fade{from{opacity:.4;transform:translateY(3px)}to{opacity:1;transform:none}}
h2.sec{font-size:15px;margin:18px 0 10px;display:flex;align-items:center;gap:8px;color:#dff4ef}
h2.sec small{font-size:12px;color:var(--muted);font-weight:500}
.grid{display:grid;gap:10px}
.grid.g6{grid-template-columns:repeat(6,minmax(0,1fr))}
.grid.g3{grid-template-columns:repeat(3,minmax(0,1fr))}
.grid.g2{grid-template-columns:repeat(2,minmax(0,1fr))}
@media (max-width:900px){.grid.g6{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:560px){.grid.g6{grid-template-columns:repeat(2,minmax(0,1fr))}.grid.g3,.grid.g2{grid-template-columns:1fr}.brand p{display:none}}
.card{background:linear-gradient(160deg,rgba(18,58,54,.94),rgba(14,48,45,.94));border:1px solid var(--line);border-radius:var(--radius);padding:14px;box-shadow:var(--shadow)}
.metric{min-height:106px;display:flex;flex-direction:column;justify-content:space-between;gap:6px}
.metric .k{color:var(--muted);font-size:12px;line-height:1.35}
.metric .v{font-size:25px;font-weight:800;letter-spacing:.2px;line-height:1.1;word-break:break-word}
.metric .v small{font-size:12px;font-weight:500;color:var(--muted);margin-left:3px}
.metric .sub{font-size:11.5px;color:var(--muted);line-height:1.35}
.metric.orange .v{color:var(--orange2)} .metric.teal .v{color:#5fe0c8} .metric.red .v{color:#ff8087}
.metric.amber .v{color:var(--amber)} .metric.blue .v{color:var(--blue)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.spread{justify-content:space-between}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:40px;padding:9px 14px;border-radius:11px;border:1px solid var(--line2);background:var(--panel2);color:var(--text);font-weight:650;font-size:13.5px;cursor:pointer;text-decoration:none;transition:.15s}
.btn:hover{filter:brightness(1.12);border-color:var(--teal)}
.btn.primary{background:linear-gradient(135deg,var(--orange),#dd772f);border-color:transparent;color:#0b2423}
.btn.ghost{background:transparent;color:var(--muted)}
.btn.danger{background:rgba(238,92,100,.13);border-color:rgba(238,92,100,.5);color:#ff9aa0}
.btn:disabled{opacity:.42;cursor:not-allowed;filter:none}
.btn.sm{min-height:34px;padding:6px 10px;font-size:12.5px;border-radius:9px}
.chip{display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:99px;background:rgba(53,194,168,.12);border:1px solid rgba(53,194,168,.3);font-size:11.5px;color:#9ee9db;white-space:nowrap}
.chip.orange{background:rgba(242,154,74,.13);border-color:rgba(242,154,74,.34);color:var(--orange2)}
.chip.red{background:rgba(238,92,100,.13);border-color:rgba(238,92,100,.4);color:#ff9fa4}
.chip.amber{background:rgba(255,193,77,.12);border-color:rgba(255,193,77,.38);color:var(--amber)}
.chip.muted{background:rgba(255,255,255,.05);border-color:var(--line);color:var(--muted)}
.chip.blue{background:rgba(125,184,255,.12);border-color:rgba(125,184,255,.35);color:var(--blue)}
.events{display:flex;flex-direction:column;gap:8px}
.event{display:grid;grid-template-columns:auto 1fr auto;gap:10px;align-items:start;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:rgba(7,28,27,.45)}
.event .et{font-size:11.5px;color:var(--muted);white-space:nowrap;padding-top:2px}
.event .etitle{font-weight:650;font-size:13.5px;margin:0 0 2px}
.event .esum{font-size:12.5px;color:var(--muted);margin:0;overflow-wrap:anywhere}
.empty{padding:22px 14px;text-align:center;color:var(--muted);border:1px dashed var(--line2);border-radius:12px;font-size:13px}
.chain-ok{color:#7fe8d6} .chain-bad{color:#ff9aa0}
.preset-card{display:flex;flex-direction:column;gap:10px;position:relative;overflow:hidden}
.preset-card.active{border-color:var(--orange);box-shadow:0 0 0 1px rgba(242,154,74,.25),var(--shadow)}
.preset-card .phead{display:flex;align-items:center;justify-content:space-between;gap:8px}
.preset-card h3{margin:0;font-size:17px}
.preset-card .tagline{color:var(--muted);font-size:12.5px;min-height:34px}
.kv{display:grid;grid-template-columns:86px 1fr;gap:5px 10px;font-size:12.5px}
.kv dt{color:var(--muted);margin:0} .kv dd{margin:0;overflow-wrap:anywhere}
.preview-box{margin-top:10px;border-color:rgba(242,154,74,.45)}
.preview-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
@media (max-width:560px){.preview-grid{grid-template-columns:1fr}}
.diff{font-size:12.5px;line-height:1.65;background:rgba(7,28,27,.5);border:1px solid var(--line);border-radius:10px;padding:9px 11px}
.diff b{color:var(--orange2);font-weight:650}
.diff .to{color:#8ce7d7}
.searchrow{display:flex;gap:8px;margin:10px 0}
input[type=text]{flex:1;min-width:0;background:rgba(7,28,27,.65);border:1px solid var(--line2);border-radius:11px;color:var(--text);padding:10px 12px;font-size:14px;outline:none}
input[type=text]:focus{border-color:var(--orange)}
.recipe-list{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
@media (max-width:620px){.recipe-list{grid-template-columns:1fr}}
.recipe{padding:12px;border:1px solid var(--line);border-radius:13px;background:rgba(7,28,27,.42)}
.recipe-open{display:flex;flex-direction:column;width:100%;font:inherit;color:inherit;text-align:left;cursor:pointer;transition:border-color .15s,transform .15s,background .15s}
.recipe-open:hover,.recipe-open:focus-visible{border-color:var(--orange);background:rgba(242,154,74,.08);outline:none;transform:translateY(-1px)}
.recipe-open:focus-visible{box-shadow:0 0 0 2px rgba(242,154,74,.35)}
.recipe .rname{font-weight:700;font-size:14.5px;margin-bottom:4px;display:flex;justify-content:space-between;gap:8px}
.recipe .rneed{color:var(--muted);font-size:12px;line-height:1.5}
.recipe .ropen{margin-top:8px;color:var(--orange2);font-size:12px;font-weight:650;display:flex;align-items:center;gap:4px}
.recipe-open:hover .ropen{color:#ffd0a0}
.rmodal{position:fixed;inset:0;background:rgba(3,12,11,.86);display:none;align-items:center;justify-content:center;padding:18px;z-index:45}
.rmodal.open{display:flex}
.rsheet{width:min(640px,100%);max-height:86vh;overflow:auto;background:#0b2826;border:1px solid var(--line2);border-radius:18px;box-shadow:var(--shadow);padding:16px 18px 18px}
.rhead{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:8px}
.rhead h2{margin:0;font-size:20px;line-height:1.3}
.rhead .rmeta{margin:6px 0 0;color:var(--muted);font-size:12.5px;display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.rclose{min-width:38px;min-height:38px;border-radius:50%;border:1px solid var(--line2);background:rgba(7,28,27,.6);color:var(--text);font-size:16px;cursor:pointer;flex:0 0 auto}
.rclose:hover{border-color:var(--orange);color:var(--orange2)}
.rblock{margin-top:12px}
.rblock h3{margin:0 0 6px;font-size:13px;color:var(--orange2);letter-spacing:.02em}
.rchips{display:flex;gap:6px;flex-wrap:wrap}
.rsteps{margin:0;padding-left:22px;display:flex;flex-direction:column;gap:8px;font-size:13.5px;line-height:1.6}
.rsteps li::marker{color:var(--orange);font-weight:700}
.rtimers{margin:0;padding-left:18px;font-size:12.5px;color:var(--muted);line-height:1.6}
.rnote{margin-top:12px;font-size:11.5px;color:var(--muted)}
@media (max-width:560px){.rmodal{padding:10px}.rsheet{padding:14px;max-height:90vh}.rhead h2{font-size:18px}}
.grid.g4{grid-template-columns:repeat(4,minmax(0,1fr))}
@media (max-width:900px){.grid.g4{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:560px){.grid.g4{grid-template-columns:1fr 1fr}}
.audit-head{display:flex;gap:12px 16px;flex-wrap:wrap;align-items:center;justify-content:space-between;margin:0 0 12px;min-width:0}
.audit-head h2.sec{flex:1 1 320px;min-width:0;flex-wrap:wrap;margin:0;line-height:1.45}
.audit-head h2.sec small{flex:1 1 100%;line-height:1.45}
.audit-actions-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:flex-end;min-width:0;max-width:100%}
.audit-actions-bar .btn{white-space:nowrap}
#tab-audit .audit-conclusion{margin-top:0}
@media (max-width:720px){
  .audit-head{align-items:stretch}
  .audit-head h2.sec{flex-basis:100%}
  .audit-actions-bar{width:100%;justify-content:flex-start}
}
@media (max-width:420px){
  .audit-actions-bar .btn{flex:1 1 calc(50% - 4px);padding-left:8px;padding-right:8px}
}
.audit-conclusion{border-width:1px;border-left-width:5px}
.audit-conclusion.ok{border-color:rgba(53,194,168,.55);border-left-color:var(--teal);background:linear-gradient(135deg,rgba(53,194,168,.13),rgba(14,48,45,.94))}
.audit-conclusion.warn{border-color:rgba(255,193,77,.55);border-left-color:var(--amber);background:linear-gradient(135deg,rgba(255,193,77,.12),rgba(14,48,45,.94))}
.audit-conclusion.bad{border-color:rgba(238,92,100,.6);border-left-color:var(--red);background:linear-gradient(135deg,rgba(238,92,100,.14),rgba(14,48,45,.94))}
.audit-conclusion.empty{border-left-color:var(--line2)}
.audit-conclusion .ac-title{font-size:16px;font-weight:800;margin-bottom:3px}
.audit-conclusion.ok .ac-title{color:#8cebe0}.audit-conclusion.warn .ac-title{color:var(--amber)}.audit-conclusion.bad .ac-title{color:#ff9aa0}
.audit-conclusion .ac-detail{font-size:12.5px;color:var(--muted);line-height:1.55}
.checklist{display:flex;flex-direction:column;gap:6px;margin-top:9px}
.check-row{display:grid;grid-template-columns:14px 120px 1fr auto;gap:8px;align-items:center;font-size:12.5px;padding:7px 9px;border:1px solid var(--line);border-radius:10px;background:rgba(7,28,27,.4)}
.check-row .check-dot{width:9px;height:9px;border-radius:50%;background:var(--teal);box-shadow:0 0 0 3px rgba(53,194,168,.14)}
.check-row.warn .check-dot{background:var(--amber);box-shadow:0 0 0 3px rgba(255,193,77,.14)}
.check-row.bad .check-dot{background:var(--red);box-shadow:0 0 0 3px rgba(238,92,100,.14)}
.check-row b{font-size:12.5px}
.check-row span:not(.check-dot):not(.chip){color:var(--muted);line-height:1.45}
@media (max-width:620px){.check-row{grid-template-columns:14px 1fr auto}.check-row span:not(.check-dot):not(.chip){grid-column:2 / -1}}
.audit-toolbar{display:flex;gap:10px 14px;flex-wrap:wrap;align-items:center;justify-content:space-between;margin:12px 0 10px}
.afilter{border:1px solid var(--line);background:rgba(14,48,45,.72);color:var(--muted);border-radius:99px;padding:6px 11px;font-size:12px;font-weight:650;cursor:pointer;min-height:34px}
.afilter:hover{border-color:var(--line2);color:var(--text)}
.afilter.active{background:rgba(242,154,74,.17);border-color:rgba(242,154,74,.6);color:#fff}
.afilter small{margin-left:4px;opacity:.8;font-weight:500}
.check-toggle{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;color:var(--muted);min-height:34px;cursor:pointer}
.check-toggle input{accent-color:var(--orange);width:16px;height:16px}
.audit-list{display:flex;flex-direction:column;gap:10px}
.audit-card{display:grid;grid-template-columns:220px 1fr;gap:14px;padding:12px;border:1px solid var(--line);border-radius:14px;background:linear-gradient(160deg,rgba(18,58,54,.86),rgba(14,48,45,.86))}
@media (max-width:680px){.audit-card{grid-template-columns:1fr}.audit-card .amedia{max-width:100%}.audit-card .amedia .audit-thumb,.audit-card .amedia .audit-ph{max-height:210px}}
.audit-card .amedia{position:relative;min-width:0}
.audit-thumb{display:block;width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:10px;background:#0a2523;cursor:zoom-in}
.audit-ph{width:100%;aspect-ratio:4/3;border-radius:10px;background:rgba(7,28,27,.55);border:1px dashed var(--line2);display:flex;align-items:center;justify-content:center;text-align:center;padding:8px;font-size:12px;color:var(--muted);line-height:1.4}
.audit-card .aline{position:absolute;left:6px;bottom:6px;background:rgba(3,12,11,.78);color:#dff4ef;font-size:10.5px;padding:2px 6px;border-radius:6px;pointer-events:none}
.audit-body{min-width:0;display:flex;flex-direction:column;gap:5px}
.audit-top{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.audit-top time{margin-left:auto;color:var(--muted);font-size:11.5px;white-space:nowrap}
.audit-title{font-size:15px;margin:2px 0 0;line-height:1.35}
.audit-summary{margin:0;color:var(--muted);font-size:12.5px;line-height:1.55;overflow-wrap:anywhere}
.audit-foot{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.audit-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:3px}
.audit-actions .btn{min-height:32px;padding:4px 9px;font-size:12px}
.review-box{margin-top:14px;padding:12px;border:1px solid var(--line2);border-radius:12px;background:rgba(7,28,27,.45)}
.review-box h3{margin:0 0 7px;font-size:13px;color:var(--orange2)}
.review-box textarea{width:100%;min-height:60px;resize:vertical;background:rgba(7,28,27,.7);border:1px solid var(--line2);border-radius:10px;color:var(--text);font:inherit;font-size:13px;padding:8px 10px;margin-bottom:7px}
.review-box textarea:focus{outline:none;border-color:var(--orange)}
.evi-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
@media (max-width:480px){.evi-grid{grid-template-columns:1fr}}
.evi-item{border:1px solid var(--line);border-radius:10px;padding:6px;background:rgba(7,28,27,.45);min-width:0}
.evi-item img{display:block;width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:8px;cursor:zoom-in;background:#0a2523}
.evi-ph{width:100%;aspect-ratio:4/3;border-radius:8px;background:rgba(7,28,27,.55);border:1px dashed var(--line2);display:flex;align-items:center;justify-content:center;font-size:11.5px;color:var(--muted)}
.evi-meta{font-size:11.5px;color:var(--muted);line-height:1.45;margin-top:4px;overflow-wrap:anywhere}
.evi-meta b{color:var(--text);font-weight:650}
.audit-sheet{width:min(720px,100%)}
.audit-detail-img{display:block;width:auto;max-width:100%;height:auto;max-height:40vh;object-fit:contain;border-radius:11px;background:#071c1b;cursor:zoom-in;margin:0 auto 10px}
.audit-detail-ph{width:100%;padding:26px 12px;text-align:center;border:1px dashed var(--line2);border-radius:11px;color:var(--muted);font-size:13px;margin-bottom:10px}
.audit-meta-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px 10px;margin:8px 0}
@media (max-width:560px){.audit-meta-grid{grid-template-columns:1fr}}
.audit-meta-grid .cell{background:rgba(7,28,27,.5);border:1px solid var(--line);border-radius:9px;padding:7px 9px;font-size:12px;color:var(--muted);overflow-wrap:anywhere}
.audit-meta-grid .cell b{display:block;color:var(--text);font-size:12px;margin-bottom:2px}
.audit-detail-summary{font-size:13.5px;line-height:1.6;margin:6px 0 10px;color:#dff4ef}
.audit-hash{font-family:ui-monospace,Menlo,monospace;font-size:11px;word-break:break-all;color:var(--muted)}
.audit-json{margin:6px 0 0;font-size:11.5px;line-height:1.45;white-space:pre-wrap;word-break:break-all;background:rgba(7,28,27,.6);border:1px solid var(--line);border-radius:9px;padding:8px;max-height:220px;overflow:auto}
details.audit-raw summary{cursor:pointer;color:var(--muted);font-size:12px;min-height:32px;display:flex;align-items:center}
.event{grid-template-columns:58px auto 1fr auto}
.event-thumb{width:58px;height:44px;border-radius:8px;object-fit:cover;background:#0a2523;cursor:zoom-in;display:block}
.event-thumb.none{display:flex;align-items:center;justify-content:center;border:1px dashed var(--line2);color:var(--muted);font-size:10px;background:rgba(7,28,27,.45);cursor:default}
.poolwrap{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:12px}
table{border-collapse:collapse;width:100%;font-size:12.5px;min-width:620px}
th,td{padding:9px 10px;text-align:left;border-bottom:1px solid rgba(29,77,72,.65);vertical-align:top}
th{color:var(--muted);font-weight:600;background:rgba(7,28,27,.45);position:sticky;top:0}
tr:last-child td{border-bottom:0}
.sim-wrap{display:grid;grid-template-columns:1.05fr .95fr;gap:12px}
@media (max-width:760px){.sim-wrap{grid-template-columns:1fr}}
.sim-buttons{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:10px}
@media (max-width:480px){.sim-buttons{grid-template-columns:1fr}}
.sim-buttons .btn{min-height:48px;font-size:14px}
.sim-status{display:flex;gap:7px;flex-wrap:wrap;margin:9px 0}
.sim-reply{background:rgba(7,28,27,.65);border:1px solid var(--line2);border-left:4px solid var(--orange);border-radius:12px;padding:12px;font-size:13.5px;min-height:64px}
.sim-state{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:10px}
.sim-state .cell{background:rgba(7,28,27,.5);border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:12px}
.sim-state .cell b{display:block;font-size:15px;margin-top:2px}
.sim-log{display:flex;flex-direction:column;gap:6px;margin-top:8px;max-height:270px;overflow:auto}
.sim-log .lrow{font-size:12px;border-bottom:1px dashed rgba(29,77,72,.7);padding:6px 0;color:var(--muted)}
.sim-log .lrow b{color:var(--text);font-weight:650}
.notice{font-size:12px;color:var(--muted);background:rgba(7,28,27,.5);border:1px solid var(--line);border-radius:11px;padding:10px 12px;margin-top:10px}
.toast{position:fixed;left:50%;bottom:22px;transform:translate(-50%,18px);background:#123a36;border:1px solid var(--orange);color:#fff;padding:11px 16px;border-radius:12px;font-size:13px;opacity:0;pointer-events:none;transition:.2s;z-index:20;max-width:90vw;box-shadow:var(--shadow)}
.toast.show{opacity:1;transform:translate(-50%,0)}
footer{margin-top:22px;color:#7fa29c;font-size:11.5px;line-height:1.6;text-align:center}

/* 统一站：手机补拍（与板端 App 同一套深青 + 暖橙视觉语言） */
.top-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
.tab-btn{min-height:44px}
.quick-capture{min-height:40px;white-space:nowrap}
.capture-wrap{max-width:680px;margin:0 auto}
.cap-hero{padding:14px 16px}
.cap-hero b{font-size:14px}
.cap-hero p{margin:4px 0 0;color:var(--muted);font-size:12.5px;line-height:1.55}
.share-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:9px}
#captureLink{flex:1;min-width:180px;font-size:12px;color:var(--orange2);word-break:break-all;background:rgba(7,28,27,.55);border:1px solid var(--line);border-radius:9px;padding:8px 10px;min-height:40px;display:flex;align-items:center}
.steps{display:flex;gap:8px;list-style:none;padding:0;margin:12px 0 0;font-size:12px;color:var(--muted)}
.steps li{flex:1;background:rgba(7,28,27,.5);border:1px solid var(--line);border-radius:11px;padding:8px 6px;text-align:center;line-height:1.35;min-height:44px;display:flex;align-items:center;justify-content:center;gap:5px}
.steps li b{display:inline-flex;align-items:center;justify-content:center;width:19px;height:19px;border-radius:50%;background:var(--line2);color:#fff;font-size:11px;flex:0 0 auto}
.steps li.on{background:rgba(242,154,74,.14);border-color:rgba(242,154,74,.55);color:#fff;font-weight:700}
.steps li.on b{background:var(--orange);color:#0b2423}
.steps li.done{background:rgba(53,194,168,.12);border-color:rgba(53,194,168,.42);color:#9ee9db}
.steps li.done b{background:var(--teal);color:#04211e}
#f{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none}
.shot{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;width:100%;min-height:128px;border:2px dashed var(--line2);border-radius:14px;background:rgba(7,28,27,.45);color:var(--text);cursor:pointer;text-align:center;padding:16px;user-select:none;transition:.15s}
.shot:hover{border-color:var(--orange);background:rgba(242,154,74,.07)}
.shot:active{transform:scale(.995)}
.shot svg{width:36px;height:36px;stroke:var(--orange2);fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.shot .t{font-size:17px;font-weight:750}
.shot .s{font-size:12px;color:var(--muted)}
.tip{font-size:12px;color:var(--muted);margin:9px 2px 0;line-height:1.5}
#prevWrap{display:none;gap:12px;align-items:center;margin-top:12px;background:rgba(7,28,27,.55);border:1px solid var(--line);border-radius:12px;padding:9px}
#prev{width:88px;height:88px;object-fit:cover;border-radius:10px;background:#0a2523;flex:0 0 auto}
.fmeta{flex:1;min-width:0;font-size:12px;color:var(--muted);word-break:break-all}
.fmeta b{display:block;color:var(--text);font-size:13px;margin-bottom:2px}
.mini{background:var(--panel2);border:1px solid var(--line2);border-radius:10px;padding:8px 10px;font-size:12px;color:var(--text);min-height:44px;cursor:pointer}
.cap-upload{width:100%;min-height:54px;font-size:16px;margin-top:12px;border-radius:13px}
#msg{font-size:14px;margin-top:10px;min-height:22px;line-height:1.45;font-weight:600}
#msg.ok{color:#7fe8d6} #msg.err{color:#ff9aa0}
#done{display:none;margin-top:12px;background:rgba(53,194,168,.09);border:1px solid rgba(53,194,168,.42);border-radius:12px;padding:12px}
#done .hd{font-size:16px;font-weight:750;color:#9ee9db;margin-bottom:4px}
#done p{margin:0 0 10px;font-size:13px;color:var(--muted)}
#again{width:100%;min-height:46px;border:1px solid rgba(53,194,168,.45);background:rgba(14,48,45,.8);color:#dff4ef;border-radius:10px;font-size:14px;font-weight:650;cursor:pointer}
.status-main{font-size:16px;font-weight:700;margin:0 0 4px}
.status-sub{font-size:13px;color:var(--muted);margin:0}
.wait-cap{font-size:12px;color:var(--muted);margin:0 0 7px}
#waitWrap{margin-top:10px}
#waitRows{display:flex;flex-direction:column;gap:8px;padding:2px 0}
.hist-row img,.hist-ph{width:64px;height:64px;border-radius:9px;object-fit:cover;background:#0a2523;flex:0 0 auto}
.hist-row img{cursor:zoom-in}
.hist-body{min-width:0;flex:1}
.hist-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:5px}
.hist-actions .btn{min-height:32px;padding:4px 8px;font-size:11.5px}
.pantry-panel .shot{min-height:104px}
.pantry-panel .steps{margin-top:10px}
#pantryPanel details{margin-top:10px;font-size:12px;color:var(--muted)}
#pantryPanel summary{cursor:pointer;min-height:36px;display:flex;align-items:center}
.pantry-panel{margin-top:18px;scroll-margin-top:12px}
.pantry-panel h3{font-size:13.5px;margin:12px 0 8px;color:#dff4ef;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.pantry-panel h3 small{font-weight:500;color:var(--muted);font-size:11.5px}
.pantry-panel .status-main,.pantry-panel .status-sub{margin:2px 0 0}
.pantry-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:12px}
@media (max-width:760px){.pantry-grid{grid-template-columns:1fr}.pantry-panel .pantry-col-capture{order:-1}}
.pantry-col{min-width:0;background:rgba(7,28,27,.28);border:1px solid var(--line);border-radius:13px;padding:12px}
.pantry-add{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:9px}
.pantry-add input{flex:1;min-width:160px;min-height:44px}
.pantry-add .btn{min-height:44px}
.pantry-list{display:flex;gap:7px;flex-wrap:wrap;min-height:36px;align-content:flex-start}
.pantry-item{display:inline-flex;align-items:center;gap:5px;padding:4px 5px 4px 10px;border-radius:99px;background:rgba(53,194,168,.1);border:1px solid rgba(53,194,168,.28);font-size:12.5px;color:#9ee9db;max-width:100%}
.pantry-item .nm{font-weight:650;word-break:break-all}
.pantry-item button{border:0;background:transparent;color:var(--muted);cursor:pointer;min-width:30px;min-height:30px;border-radius:99px;font-size:12px;padding:0 6px}
.pantry-item button:hover{color:#fff;background:rgba(255,255,255,.08)}
.pantry-item button.rm{color:#ff9aa0}
.pantry-detail,.photo-detail{margin-top:9px;padding:10px;border:1px solid var(--line2);border-radius:11px;background:rgba(7,28,27,.55);font-size:12.5px;color:var(--muted);line-height:1.55;overflow-wrap:anywhere}
.pantry-detail b,.photo-detail b{color:var(--text)}
.pantry-detail input{width:100%;min-height:40px;margin:6px 0}
.photo-detail img{max-width:100%;max-height:180px;border-radius:9px;display:block;margin-bottom:6px;cursor:zoom-in}
.photo-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:5px}
.photo-actions .btn{min-height:34px;padding:5px 9px}
.pantry-highlight{outline:2px solid var(--orange);outline-offset:3px}
#hist{display:flex;flex-direction:column;gap:8px}
.hist-row{display:flex;gap:10px;align-items:center;padding:8px;border-radius:12px;background:rgba(7,28,27,.5);border:1px solid var(--line)}
.hist-row img,.hist-ph{width:64px;height:64px;border-radius:9px;object-fit:cover;background:#0a2523;flex:0 0 auto}
.hist-row img{cursor:zoom-in}
.hist-ph{display:flex;align-items:center;justify-content:center;font-size:11px;color:var(--muted)}
.hist-body{min-width:0;flex:1}
.hist-name{font-size:13px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hist-meta{font-size:12px;color:var(--muted);margin-top:2px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.cap-empty{font-size:13px;color:var(--muted);margin:0;padding:6px 0;text-align:center}
#viewer{position:fixed;inset:0;background:rgba(3,12,11,.92);display:none;align-items:center;justify-content:center;padding:20px;z-index:50}
#viewer img{max-width:100%;max-height:80vh;border-radius:12px}
#viewer button{position:absolute;top:max(14px,env(safe-area-inset-top));right:14px;min-width:48px;min-height:48px;border:0;border-radius:50%;background:var(--orange);color:#0b2423;font-size:18px;font-weight:800;cursor:pointer}
@media (max-width:560px){
  .steps{font-size:11.5px;gap:6px}.steps li{padding:7px 4px}
  .top-actions{width:100%;justify-content:space-between}
  .cap-hero .row.spread{align-items:flex-start}
}
.hw-edit{margin-top:10px;display:flex;flex-direction:column;gap:12px}
.hw-block{border:1px solid var(--line);border-radius:12px;padding:11px 12px;background:rgba(7,28,27,.35)}
.hw-blockhead{display:flex;justify-content:space-between;gap:8px;align-items:center;margin-bottom:4px}
.hw-hint{font-size:11.5px;color:var(--muted);line-height:1.6;margin:0 0 8px}
.hw-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 10px}
@media (max-width:560px){.hw-grid{grid-template-columns:1fr}}
.hw-field{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--text);min-width:0}
.hw-field small{font-size:10.5px;color:var(--muted);line-height:1.45}
.hw-field input[type=number],.hw-field select{width:100%;box-sizing:border-box;background:rgba(7,28,27,.65);border:1px solid var(--line2);border-radius:9px;color:var(--text);padding:8px 10px;font-size:13px;outline:none}
.hw-field input[type=number]:focus,.hw-field select:focus{border-color:var(--orange)}
.hw-example{font-style:normal;font-size:11.5px;color:var(--orange2);background:rgba(242,154,74,.08);border-left:2px solid var(--orange);padding:5px 8px;border-radius:0 7px 7px 0;line-height:1.5}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <div class="logo"><img id="brandLogo" src="__ZAOLING_LOGO_DATA_URI__" alt="灶灵 ZaoLing"></div>
      <div>
        <h1>灶灵 ZaoLing <span>管理台</span></h1>
        <p>巡检模式（灶台哨兵）+ 烹饪模式（灶台私厨）+ 语音模式（带上下文的 AI 自由问答） & 后台 / 接口 / 数据 / 多端页面（手机补拍）· 同一个入口</p>
      </div>
    </div>
    <div class="top-actions">
      <div id="statusPill" class="pill"><i></i><span>连接中…</span></div>
    </div>
  </header>

  <nav class="tabs" id="tabs" role="tablist" aria-label="灶灵管理台">
    <button class="tab-btn active" data-tab="dashboard" role="tab" aria-selected="true">今日看板</button>
    <button class="tab-btn" data-tab="audit" role="tab" aria-selected="false">记录与报告</button>
    <button class="tab-btn" data-tab="recipes" role="tab" aria-selected="false">菜谱与食材</button>
    <button class="tab-btn" data-tab="presets" role="tab" aria-selected="false">场景预设</button>
    <button class="tab-btn" data-tab="notify" role="tab" aria-selected="false">通知与硬件</button>
    <button class="tab-btn" data-tab="sim" role="tab" aria-selected="false">模拟灶灵</button>
  </nav>

  <section class="tab active" id="tab-dashboard">
    <div class="row spread">
      <h2 class="sec" style="margin:0">今日看板 <small id="dashDate"></small></h2>
      <div class="row">
        <button class="btn sm ghost" id="btnRefresh">刷新数据</button>
        <a class="btn sm" id="btnCsv" href="/api/export.csv">导出复盘 CSV</a>
        <a class="btn sm" id="btnHtml" href="/api/export.html?limit=50">导出复盘 HTML</a>
      </div>
    </div>
    <div class="grid g6" id="metrics" style="margin-top:12px"></div>
    <div class="card" id="chainBar" style="margin-top:10px"></div>
    <h2 class="sec">最近事件 <small>哈希链证据（最新在前）</small></h2>
    <div class="events" id="recentEvents"></div>
  </section>

  <section class="tab" id="tab-audit">
    <div class="audit-head">
      <h2 class="sec">记录与报告 <small>巡检 / 烹饪截图证据 · 哈希链复核 · 可导出报告</small></h2>
      <div class="audit-actions-bar">
        <button class="btn sm" id="btnAuditRefresh" type="button">刷新复核</button>
        <a class="btn sm" id="btnAuditHtml" href="/api/export.html?limit=50">导出复盘 HTML</a>
        <a class="btn sm" id="btnAuditDaily" href="/api/report/daily.md">今日日报 MD</a>
        <a class="btn sm ghost" id="btnAuditCsv" href="/api/export.csv">复盘 CSV</a>
      </div>
    </div>
    <div id="auditConclusion" class="audit-conclusion card" role="status" aria-live="polite">正在复核证据链…</div>
    <div class="grid g4" id="auditMetrics" style="margin-top:10px"></div>
    <div class="card" style="margin-top:10px">
      <div class="row spread"><b style="font-size:13.5px">复核清单</b><span class="chip muted" id="auditGenerated"></span></div>
      <div class="checklist" id="auditChecks"></div>
    </div>
    <div class="audit-toolbar">
      <div class="row" id="auditKindFilters" role="group" aria-label="按事件类型筛选"></div>
      <div class="row" id="auditReviewFilters" role="group" aria-label="按复核状态筛选"></div>
      <label class="check-toggle"><input type="checkbox" id="auditOnlyPhoto"> 仅看带有效截图</label>
    </div>
    <div class="audit-list" id="auditList"><div class="empty">正在读取记录…</div></div>
    <div class="row" style="justify-content:center;margin-top:12px">
      <button class="btn sm ghost" id="btnAuditMore" type="button" hidden>加载更多</button>
    </div>
    <div class="notice">复核标记只写入管理台 <code>audit_reviews.json</code>，不修改 <code>audit.jsonl</code> 与哈希链；导出 HTML / CSV 始终按原始审计证据生成。截图来自设备 <code>audit_photos/</code>，按 SHA-256 校验。</div>
  </section>

  <section class="tab" id="tab-presets">
    <div class="row spread">
      <h2 class="sec" style="margin:0">场景预设 <small>一键换家庭：营养成员 / 忌口 / 音色 / 安全宽限 / 休眠</small></h2>
      <button class="btn sm ghost" id="btnRestorePreset">恢复上一套</button>
    </div>
    <div class="grid g3" id="presetCards" style="margin-top:12px"></div>
    <div id="presetPreview"></div>
    <div class="notice" id="presetCurrent"></div>
  </section>

  <section class="tab" id="tab-recipes">
    <h2 class="sec" style="margin-top:0">菜谱与食材 <small>本地真值库 · 不靠大模型自由发挥步骤</small></h2>
    <div class="grid g3" id="recipeStats"></div>
    <section class="card pantry-panel" id="pantryPanel" role="region" aria-label="家里的食材本管理">
      <div class="row spread pantry-head">
        <div>
          <h2 class="sec" style="margin:0">家里的食材本 <small id="stBadge"></small></h2>
          <p class="status-sub" id="st">读取中…</p>
          <p class="status-sub" id="ev">正在读取上传记录…</p>
        </div>
        <div class="row">
          <button type="button" class="btn sm" onclick="copyCaptureLink(this)">复制手机上传链接</button>
          <button type="button" class="btn sm ghost" onclick="refreshPantryPanel()">刷新</button>
        </div>
      </div>
      <div class="share-row"><a id="captureLink" href="/capture" target="_blank" rel="noopener" aria-label="手机补拍链接">/capture</a></div>
      <p class="tip">手机补拍是独立页面（与管理员同一套品牌/上传界面，不在管理台里）：复制上面的链接在手机打开，或电脑上直接打开；本页右侧也可选图导入。照片只在家里局域网流转。这份食材本与灶灵烹饪模式共用：进入/切回烹饪模式会自动载入，随口说增删和手机补图收下识别也会回写到这里。</p>
      <div class="pantry-grid">
        <div class="pantry-col">
          <h3>食材本 · 现有食材 <small id="pantryMeta"></small></h3>
          <div class="pantry-add">
            <input type="text" id="pantryInput" placeholder="输入食材，如：西红柿、鸡蛋（逗号可一次加多个）" aria-label="添加食材到食材本">
            <button class="btn primary" id="btnPantryAdd" type="button">加入食材本</button>
          </div>
          <div id="pantryList" class="pantry-list"></div>
          <div id="pantryDetail" class="pantry-detail" hidden></div>
          <div id="pantrySuggestWrap" hidden>
            <p class="tip" style="margin-top:10px">点常见食材快速加入：</p>
            <div class="poolwrap" id="pantrySuggest"></div>
          </div>
        </div>
        <div class="pantry-col pantry-col-capture">
          <h3>拍照入本 · 电脑端导入 <small>手机请打开上方独立补拍页</small></h3>
          <ol class="steps" aria-label="补拍步骤">
            <li id="s1" class="on"><b>1</b>准备照片</li>
            <li id="s2"><b>2</b>传给灶灵</li>
            <li id="s3"><b>3</b>回屏收下</li>
          </ol>
          <input id="f" type="file" accept="image/*" capture="environment" onchange="pick(this)">
          <label for="f" class="shot" id="shot">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8.5A2.5 2.5 0 0 1 5.5 6h2l1.2-1.6h6.6L16.5 6h2A2.5 2.5 0 0 1 21 8.5v8A2.5 2.5 0 0 1 18.5 19h-13A2.5 2.5 0 0 1 3 16.5z"/><circle cx="12" cy="12.5" r="3.3"/></svg>
            <span class="t" id="shotTitle">导入照片 / 调用相机</span>
            <span class="s">电脑点这里选图；手机可直接拍照</span>
          </label>
          <div id="prevWrap">
            <img id="prev" alt="待上传照片预览">
            <div class="fmeta"><b id="fname">照片</b><span id="fsize"></span></div>
            <button type="button" class="mini" onclick="resetShot()">重选</button>
          </div>
          <p class="tip">怎么拍更准：冰箱开门拍整层；橱柜拉开门拍一层，避开反光和手指。</p>
          <button id="b" class="btn primary cap-upload" onclick="up()" disabled>上传照片</button>
          <div id="msg" role="status" aria-live="polite"></div>
          <div id="done" role="status">
            <div class="hd">✓ 收到啦，谢谢你</div>
            <p>回到灶灵屏幕点「收补图」，我就把照片记进今天的食材本。</p>
            <button type="button" id="again" onclick="resetShot()">再选一张（冰箱 / 橱柜）</button>
          </div>
          <div id="waitWrap" style="display:none">
            <p class="wait-cap">这些已经收到啦，等灶灵点「收补图」就记进食材本（可看详情 / 删除）：</p>
            <div id="waitRows"></div>
          </div>
          <div id="photoDetail" class="photo-detail" hidden></div>
          <details><summary>技术计数（排障用）</summary><div id="raw" style="margin-top:6px"></div></details>
          <h3>已经记进食材本的照片 <small>最近 30 张 · 可查看详情 / 删除</small></h3>
          <div id="hist"><p class="cap-empty">加载中…</p></div>
        </div>
      </div>
    </section>

    <div class="searchrow">
      <input type="text" id="recipeSearch" placeholder="搜菜名 / 食材 / 标签，如：西红柿、鸡蛋、辣">
      <button class="btn primary" id="btnRecipeSearch">搜索</button>
    </div>
    <div class="recipe-list" id="recipeList"></div>
    <h2 class="sec">食材池 <small id="poolMeta"></small></h2>
    <div class="card"><div class="poolwrap" id="poolWrap"></div></div>

  </section>

  <section class="tab" id="tab-notify">
    <h2 class="sec" style="margin-top:0">通知与硬件</h2>
    <div class="grid g2">
      <div class="card">
        <h2 class="sec" style="margin-top:0">通知通道 <small id="notifyChannel"></small></h2>
        <div id="notifyChannels" class="grid" style="gap:8px"></div>
        <div class="row" style="margin-top:10px;gap:8px;flex-wrap:wrap">
          <button class="btn primary" id="btnNotifyTest" onclick="sendNotifyTest()">发送通知测试</button>
          <span class="chip muted" id="notifyTestState">飞书为默认推送通道</span>
        </div>
        <div class="notice">密钥只从环境变量读取（FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_OPEN_ID 或旧的 WX_* 凭据），管理台不回显明文；未配置的通道如实标灰，不冒充已接通。</div>
      </div>
      <div class="card">
        <h2 class="sec" style="margin-top:0">硬件状态与参数 <small>状态只读 · 参数可调</small></h2>
        <div id="hardwareInfo"></div>
        <div class="hw-edit" id="hardwareEditor">
          <div class="hw-block">
            <div class="hw-blockhead"><b>安全阈值</b><span class="chip muted" id="hwSource">—</span></div>
            <p class="hw-hint">默认示例：灶热 0.5 · 在家 60 秒 · 离开厨房 30 秒 · 确认 90 秒。数值越小越敏感；演示场景可用 0.5 / 30 / 15 / 90 更快看到升级链。</p>
            <div class="hw-grid">
              <label class="hw-field"><span>灶热阈值</span><input type="number" id="hwStoveHot" min="0.05" max="1" step="0.05" inputmode="decimal"><small>0.05–1.0，默认 0.5；越低越早判「灶还热」</small></label>
              <label class="hw-field"><span>在家宽限（秒）</span><input type="number" id="hwPersonGrace" min="5" max="600" step="5" inputmode="numeric"><small>5–600，默认 60；人在家但暂离灶台的宽限</small></label>
              <label class="hw-field"><span>离开厨房宽限（秒）</span><input type="number" id="hwAwayGrace" min="5" max="600" step="5" inputmode="numeric"><small>5–600，默认 30；演示常用 15</small></label>
              <label class="hw-field"><span>确认时长（秒）</span><input type="number" id="hwAck" min="15" max="600" step="5" inputmode="numeric"><small>15–600，默认 90；「我在这里」后静默多久</small></label>
            </div>
          </div>
          <div class="hw-block">
            <div class="hw-blockhead"><b>闲时省电</b><span class="chip muted" id="hwPowerNow">—</span></div>
            <p class="hw-hint">默认示例：降亮 30 秒 · 熄屏 90 秒；演示常用 15 / 45 秒。熄屏填 0 = 关闭闲时省电（降亮一并关闭）；仅安全巡检正常且无未确认告警时才休眠。</p>
            <div class="hw-grid">
              <label class="hw-field"><span>降亮（秒）</span><input type="number" id="hwIdleDim" min="0" max="600" step="5" inputmode="numeric"><small>0–600，默认 30；不能晚于熄屏</small></label>
              <label class="hw-field"><span>熄屏（秒）</span><input type="number" id="hwIdleSleep" min="0" max="1800" step="5" inputmode="numeric"><small>0–1800，默认 90；0 = 关闭省电休眠</small></label>
            </div>
          </div>
          <div class="hw-block">
            <div class="hw-blockhead"><b>音色</b><span class="chip muted" id="hwVoiceNow">—</span></div>
            <p class="hw-hint">默认：巡检/告警用沉稳男声，做菜/菜谱用亲切女声；下面每种音色都带默认使用示例句，可直接换选，保存后下一次播报生效。</p>
            <div class="hw-grid">
              <label class="hw-field"><span>巡检 / 告警音色（默认：沉稳男声）</span><select id="hwVoicePatrol" onchange="updateVoiceHint()"></select><small id="hwVoicePatrolDesc"></small><em class="hw-example" id="hwVoicePatrolEg"></em></label>
              <label class="hw-field"><span>菜谱 / 做菜音色（默认：亲切女声）</span><select id="hwVoiceRecipe" onchange="updateVoiceHint()"></select><small id="hwVoiceRecipeDesc"></small><em class="hw-example" id="hwVoiceRecipeEg"></em></label>
            </div>
          </div>
          <div class="row" style="gap:8px;flex-wrap:wrap;margin-top:2px">
            <button type="button" class="btn primary" id="btnHwSave" onclick="saveHardwareSettings()">保存并生效</button>
            <button type="button" class="btn ghost" id="btnHwDefaults" onclick="fillHardwareDefaults()">填入默认示例</button>
            <span class="chip muted" id="hwSaveState">保存后板端约 1–2 秒自动生效</span>
          </div>
          <div class="notice" id="notifyVoice"></div>
        </div>
      </div>
    </div>
    <h2 class="sec">声 · 光 · 电 · 屏 反馈规范 <small>统一编码，触发写入 audit_log</small></h2>
    <div class="tablewrap"><table id="feedbackTable">
      <thead><tr><th>事件</th><th>补光灯</th><th>屏幕</th><th>提示音</th><th>语音提示</th></tr></thead>
      <tbody></tbody>
    </table></div>
    <div class="notice" id="feedbackNote"></div>
  </section>

  <section class="tab" id="tab-sim">
    <h2 class="sec" style="margin-top:0">模拟灶灵 <small>不接硬件，点按钮看状态机与回答</small></h2>
    <div class="sim-wrap">
      <div class="card">
        <div class="row spread">
          <div class="sim-status" id="simStatus"></div>
          <span class="chip blue" id="simPreset">默认参数</span>
        </div>
        <div class="sim-buttons">
          <button class="btn primary" data-sim="leave">离开厨房（我出门了）</button>
          <button class="btn" data-sim="stove_on">灶台开火</button>
          <button class="btn" data-sim="what_to_eat">今天吃什么</button>
          <button class="btn" data-sim="ack">我在这里</button>
          <button class="btn ghost" data-sim="return">回到厨房</button>
          <button class="btn ghost" data-sim="stove_off">关火</button>
          <button class="btn ghost" data-sim="advance" data-seconds="30">等 30 秒</button>
          <button class="btn ghost" data-sim="advance" data-seconds="60">等 60 秒</button>
        </div>
        <div class="searchrow">
          <input type="text" id="simIngredients" value="西红柿,鸡蛋,土豆" aria-label="模拟食材">
          <button class="btn sm ghost" data-sim="what_to_eat">按这些食材推荐</button>
          <button class="btn sm ghost" data-sim="reset">重置</button>
        </div>
        <div class="sim-reply" id="simReply"></div>
        <div class="sim-state" id="simState"></div>
        <div class="notice" id="simNote"></div>
      </div>
      <div class="card">
        <h2 class="sec" style="margin-top:0">状态机记录 <small>最近 8 步</small></h2>
        <div class="sim-log" id="simLog"></div>
      </div>
    </div>
  </section>

  <footer>
    灶灵 ZaoLing · 管理台（后台 / 接口 / 数据 / 多端页面（手机补拍），一个入口、一套鉴权、单文件前端）<br>
    营养数据为日常粗估（±30%），非医疗诊断或营养处方；模拟器不写入真实审计链。
  </footer>
</div>
<div class="toast" id="toast"></div>
<div id="viewer" onclick="if(event.target===this)closeView()">
  <button type="button" onclick="closeView()" aria-label="关闭">✕</button>
  <img id="viewerImg" alt="已并入照片大图">
</div>
<div id="recipeModal" class="rmodal" onclick="if(event.target===this)closeRecipe()">
  <div class="rsheet" role="dialog" aria-modal="true" aria-labelledby="recipeTitle">
    <div class="rhead">
      <div><h2 id="recipeTitle">菜谱详情</h2><p class="rmeta" id="recipeMeta"></p></div>
      <button type="button" class="rclose" id="recipeClose" onclick="closeRecipe()" aria-label="关闭菜谱详情">✕</button>
    </div>
    <div id="recipeBody"></div>
  </div>
</div>
<div id="auditModal" class="rmodal" onclick="if(event.target===this)closeAuditDetail()">
  <div class="rsheet audit-sheet" role="dialog" aria-modal="true" aria-labelledby="auditTitle">
    <div class="rhead">
      <div><h2 id="auditTitle">复核详情</h2><p class="rmeta" id="auditDetailMeta"></p></div>
      <button type="button" class="rclose" id="auditClose" onclick="closeAuditDetail()" aria-label="关闭复核详情">✕</button>
    </div>
    <div id="auditDetailBody"></div>
    <div class="review-box" id="auditReviewBox">
      <h3>人工复核</h3>
      <textarea id="auditReviewNote" rows="2" maxlength="300" placeholder="复核备注（可选）：例如「已确认是误报 / 已处理」"></textarea>
      <div class="row">
        <button type="button" class="btn sm primary" onclick="submitAuditReview('reviewed')">标记已复核</button>
        <button type="button" class="btn sm danger" onclick="submitAuditReview('flagged')">标记需跟进</button>
        <button type="button" class="btn sm ghost" onclick="submitAuditReview('unmark')">取消标记</button>
      </div>
      <p class="tip" id="auditReviewCurrent"></p>
    </div>
  </div>
</div>
<script>
const S = {tab:'dashboard', dashboard:null, presets:null, recipes:null, poolNames:[], pantry:null, pantryDetail:null, photoDetail:null, notify:null, sim:null, photoinbox:null, status:null, audit:null, auditItems:[], auditFilter:{kind:'all', review:'all', only_photo:false}, auditDetail:null, link:{ok:false, rtt:null, syncedAt:0, err:false}};
function token(){ return new URLSearchParams(location.search).get('token') || ''; }
function apiUrl(path){
  const u = new URL(path, location.origin);
  const t = token(); if(t) u.searchParams.set('token', t);
  return u.toString();
}
function tokenQuery(){ const t = token(); return t ? ('?token=' + encodeURIComponent(t)) : ''; }
function captureUrl(){ return location.origin + '/capture' + tokenQuery(); }
function tabUrl(name){
  return '/' + tokenQuery();
}
function esc(v){
  return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function toast(msg){
  const el = document.getElementById('toast'); el.textContent = msg; el.classList.add('show');
  clearTimeout(window.__toastT); window.__toastT = setTimeout(()=>el.classList.remove('show'), 2600);
}
async function api(path, opts, timeoutMs){
  const method = String((opts && opts.method) || 'GET').toUpperCase();
  const headers = Object.assign({'Accept':'application/json'}, (opts && opts.headers) || {});
  const t = token(); if(t) headers['X-Console-Token'] = t;
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  let lastErr = null;
  for(let attempt = 0; attempt < 3; attempt++){
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs || 12000);
    let r;
    try{
      r = await fetch(apiUrl(path), Object.assign({}, opts || {}, {headers, signal: ctrl.signal}));
    }catch(err){
      clearTimeout(timer);
      lastErr = (err && err.name === 'AbortError') ? new Error('请求超时，请稍后重试') : new Error('连接中断，正在自动重试…');
      if(method === 'GET' && attempt < 2){ await wait(attempt === 0 ? 500 : 1200); continue; }
      throw lastErr;
    }
    clearTimeout(timer);
    const ct = r.headers.get('content-type') || '';
    const data = ct.includes('application/json') ? await r.json().catch(() => null) : await r.text();
    if(r.ok) return data;
    if(method === 'GET' && [502,503,504].includes(r.status) && attempt < 2){
      await wait(attempt === 0 ? 500 : 1200); continue;
    }
    throw new Error((data && data.error) || '请求没成功，请稍后再试');
  }
  throw lastErr || new Error('请求失败');
}
async function downloadReport(path, filename, el){
  const old = el ? el.textContent : '';
  if(el){ el.textContent = '导出中…'; el.setAttribute('aria-busy', 'true'); }
  try{
    const data = await api(path, undefined, 30000);
    const text = typeof data === 'string' ? data : JSON.stringify(data);
    const ctype = path.includes('daily') ? 'text/markdown;charset=utf-8'
      : (path.includes('.csv') ? 'text/csv;charset=utf-8' : 'text/html;charset=utf-8');
    const url = URL.createObjectURL(new Blob([text], {type: ctype}));
    const a = document.createElement('a');
    a.href = url; a.download = filename; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    toast('已开始下载 ' + filename);
  }catch(err){
    toast('导出失败：' + err.message + '（已自动重试，请稍后再点一次）');
  }finally{
    if(el){ el.textContent = old; el.removeAttribute('aria-busy'); }
  }
}
function setTab(name, opts){
  const allowed = ['dashboard','audit','recipes','presets','notify','sim'];
  if(!allowed.includes(name)) name = 'dashboard';
  S.tab = name;
  document.querySelectorAll('.tab-btn').forEach(b => {
    const on = b.dataset.tab === name;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
    if(on && b.scrollIntoView){ try{ b.scrollIntoView({block:'nearest', inline:'center'}); }catch(e){} }
  });
  document.querySelectorAll('section.tab').forEach(s => s.classList.toggle('active', s.id === 'tab-' + name));
  if(!opts || !opts.noUrl){ try{ history.replaceState(null, '', tabUrl(name)); }catch(e){} }
  if(name === 'dashboard') loadDashboard();
  else if(name === 'audit') loadAudit(false);
  else if(name === 'recipes'){ loadRecipes(); loadPantry(); loadPhotoStatus(); loadPhotoHistory(); }
  else if(name === 'presets') loadPresets();
  else if(name === 'notify') loadNotify();
  else if(name === 'sim') loadSim();
}
function initialTab(){
  const q = new URLSearchParams(location.search).get('tab');
  return ['dashboard','audit','recipes','presets','notify','sim'].includes(q) ? q : 'dashboard';
}
function refreshPantryPanel(){
  loadRecipes(); loadPantry(); loadPhotoStatus(); loadPhotoHistory(); toast('已刷新食材本');
}
document.querySelectorAll('.tab-btn').forEach(b => b.addEventListener('click', () => setTab(b.dataset.tab)));
document.getElementById('btnRefresh').addEventListener('click', loadDashboard);
document.getElementById('btnCsv').href = apiUrl('/api/export.csv');
document.getElementById('btnHtml').href = apiUrl('/api/export.html?limit=50');
document.getElementById('btnAuditHtml').href = apiUrl('/api/export.html?limit=50');
document.getElementById('btnAuditDaily').href = apiUrl('/api/report/daily.md');
document.getElementById('btnAuditCsv').href = apiUrl('/api/export.csv');
[['btnAuditHtml', '/api/export.html?limit=50', 'zaoling_review.html'],
 ['btnAuditDaily', '/api/report/daily.md', 'zaoling_daily.md'],
 ['btnAuditCsv', '/api/export.csv', 'zaoling_review.csv'],
 ['btnCsv', '/api/export.csv', 'zaoling_review.csv'],
 ['btnHtml', '/api/export.html?limit=50', 'zaoling_review.html']].forEach(([id, path, fname]) => {
  const el = document.getElementById(id);
  if(el) el.addEventListener('click', ev => { ev.preventDefault(); downloadReport(path, fname, el); });
});
document.getElementById('btnAuditRefresh').addEventListener('click', () => loadAudit(false, {force:true}));
document.getElementById('btnAuditMore').addEventListener('click', () => loadAudit(true));
document.getElementById('auditOnlyPhoto').addEventListener('change', e => {
  S.auditFilter.only_photo = !!e.target.checked; loadAudit(false);
});

function metric(k, v, unit, sub, cls, id){
  return '<div class="card metric ' + (cls || '') + '"' + (id ? ' id="' + esc(id) + '"' : '') + '><div class="k">' + esc(k) + '</div>' +
    '<div class="v">' + esc(v) + (unit ? '<small>' + esc(unit) + '</small>' : '') + '</div>' +
    '<div class="sub">' + esc(sub || '') + '</div></div>';
}
function riskChip(risk){
  const map = {safe:['安全','teal'], warn:['留意','amber'], danger:['危险','red'], unknown:['待判定','amber']};
  const [lbl, cls] = map[risk] || [risk || '—','muted'];
  return '<span class="chip ' + cls + '">' + esc(lbl) + '</span>';
}
function fmtClock(ms){
  const d = ms ? new Date(ms) : new Date();
  return d.toTimeString().slice(0, 8);
}
function renderConnectionPill(){
  const pill = document.getElementById('statusPill');
  if(!pill) return;
  if(typeof navigator !== 'undefined' && navigator.onLine === false){
    pill.className = 'pill bad';
    pill.innerHTML = '<i></i><span>本机网络离线</span>';
    pill.title = '浏览器报告当前离线，恢复后会自动重连';
    return;
  }
  if(!S.link.ok){
    pill.className = 'pill ' + (S.link.err ? 'bad' : '');
    pill.innerHTML = '<i></i><span>' + (S.link.err ? '连接中断 · 重试中…' : '连接中…') + '</span>';
    pill.title = S.link.err ? '无法连接板端管理台 API，正在自动重试' : '正在连接板端管理台 API';
    return;
  }
  const age = Math.max(0, Math.round((Date.now() - S.link.syncedAt) / 1000));
  const stale = age > 15;
  pill.className = 'pill ' + (stale ? 'warn' : 'live');
  pill.innerHTML = '<i></i><span>' + (stale ? '同步延迟 ' + age + 's' : '实时在线') + ' · ' + fmtClock() + ' · ' + S.link.rtt + 'ms</span>';
  pill.title = '管理台 API 实时连接：最近同步 ' + fmtClock(S.link.syncedAt) + '，往返 ' + S.link.rtt + 'ms（每 2 秒自动刷新）';
}
function deviceCardHtml(st){
  st = st || {};
  const online = st.online === true;
  const waiting = st.online == null;
  const cls = online ? 'teal' : waiting ? 'amber' : 'red';
  const val = online ? '在线' : waiting ? '等待心跳' : '离线';
  let sub;
  if(online){
    const mode = String(st.label || '在线').replace(/^在线\s*·\s*/, '') || '运行中';
    const age = st.heartbeat_age_sec;
    const ageTxt = age == null ? '' : (age < 1 ? ' · 心跳 刚刚' : ' · 心跳 ' + Math.round(age) + ' 秒前');
    sub = mode + ageTxt;
  } else if(waiting){
    sub = '尚无实时心跳（board_state / audit）';
  } else {
    sub = '最后心跳 ' + (st.heartbeat_time || '—') + (st.heartbeat_age_sec != null ? '（' + Math.round(st.heartbeat_age_sec) + ' 秒前）' : '');
  }
  return metric('设备状态', val, '', sub, cls, 'deviceMetric');
}
async function loadDashboard(){
  const t0 = performance.now();
  try{
    const d = await api('/api/dashboard'); S.dashboard = d;
    S.link = {ok:true, rtt:Math.max(0, Math.round(performance.now() - t0)), syncedAt:Date.now(), err:false};
    renderConnectionPill();
    document.getElementById('dashDate').textContent = d.date || '';
    const pf = d.prefilter || {};
    const diet = d.diet || {};
    document.getElementById('metrics').innerHTML =
      metric('今日巡检', d.patrol_rounds, '轮', 'audit_log 今日 round 记录', 'teal') +
      metric('风险 / 确认', d.risk_events + ' / ' + d.ack_count, '次', 'warn ' + (d.risk_by_level?.warn || 0) + ' · danger ' + (d.risk_by_level?.danger || 0) + ' · unknown ' + (d.risk_by_level?.unknown || 0), d.risk_events ? 'amber' : '') +
      metric('VLM 调用', d.vlm_calls, '次', '预筛跳过 ' + (pf.skipped || 0) + ' 次 · 省 ' + (pf.skip_pct || 0) + '%', 'blue') +
      metric('今日做菜', d.cook_started, '道', '完成 ' + d.cook_done + ' 道' + (d.dishes_today.length ? ' · ' + d.dishes_today.join('、') : ''), 'orange') +
      metric('营养粗估', (diet.meals || 0) + ' 餐', (diet.kcal || 0) + ' 千卡', (diet.gap_labels && diet.gap_labels.length ? '缺口：' + diet.gap_labels.join('、') : '按已记录餐次统计 · ±30%粗估'), '') +
      deviceCardHtml(d.device);
    const chainOk = d.chain && d.chain.ok;
    document.getElementById('chainBar').innerHTML =
      '<div class="row spread"><div><b class="' + (chainOk ? 'chain-ok' : 'chain-bad') + '">' +
      (chainOk ? '哈希链 OK' : '哈希链异常') + '</b> · ' + (d.chain?.count || 0) +
      ' 条记录' + (d.chain?.reason ? ' · ' + esc(d.chain.reason) : '') +
      '</div><span class="chip muted">数据源 data/audit.jsonl</span></div>' +
      (d.has_audit ? '' : '<div class="notice"><b>还没有审计记录</b>：在灶灵屏幕完成一轮巡检或做菜后这里会出现证据链。' +
        '<div class="row" style="margin-top:8px">' +
        '<button class="btn sm primary" onclick="setTab(\'recipes\')">先拍一张补食材</button>' +
        '<button class="btn sm" onclick="setTab(\'sim\')">去模拟灶灵体验</button></div></div>');
    const rec = d.recent_events || [];
    const evThumb = (e) => {
      if(e.photo_ok && e.photo_name){
        const src = apiUrl('/api/audit/photo/' + encodeURIComponent(e.photo_name));
        return '<img class="event-thumb" loading="lazy" src="' + esc(src) + '" onclick="openView(this.src)" alt="事件证据截图">';
      }
      const why = e.photo_status === 'missing' ? '缺图' : (e.photo_status === 'mismatch' ? '校验异常' : '无图');
      return '<div class="event-thumb none" title="这条事件没有通过校验的截图证据">' + why + '</div>';
    };
    document.getElementById('recentEvents').innerHTML = rec.length ? rec.map(e =>
      '<div class="event">' + evThumb(e) + '<div class="et">' + esc((e.time || '').slice(5)) + '</div>' +
      '<div><p class="etitle">' + esc(e.title) + ' <span class="chip muted">' + esc(e.kind_label) + '</span> ' +
      (e.risk ? riskChip(e.risk) : '') + (e.cue ? ' <span class="chip orange">' + esc(e.cue) + '</span>' : '') +
      '</p><p class="esum">' + esc(e.summary) + '</p></div>' +
      '<div class="et" title="' + esc(e.hash) + '">#' + esc(e.hash) + '</div></div>'
    ).join('') : '<div class="empty">今日暂无事件记录</div>';
  }catch(err){
    S.link = {ok:false, rtt:null, syncedAt:S.link.syncedAt || 0, err:true};
    renderConnectionPill();
    document.getElementById('metrics').innerHTML = '<div class="empty" style="grid-column:1/-1">读取失败：' + esc(err.message) + '</div>';
  }
}
let _statusBusy = false;
async function refreshStatus(){
  if(_statusBusy) return;
  _statusBusy = true;
  const t0 = performance.now();
  try{
    const st = await api('/api/status');
    if(!st || !st.ok) throw new Error('status not ok');
    S.status = st;
    if(S.dashboard && st.device) S.dashboard.device = st.device;
    S.link = {ok:true, rtt:Math.max(0, Math.round(performance.now() - t0)), syncedAt:Date.now(), err:false};
    renderConnectionPill();
    const dm = document.getElementById('deviceMetric');
    if(dm && st.device) dm.outerHTML = deviceCardHtml(st.device);
  }catch(err){
    S.link = {ok:false, rtt:null, syncedAt:S.link.syncedAt || 0, err:true};
    renderConnectionPill();
  }finally{
    _statusBusy = false;
  }
}

async function loadPresets(){
  try{
    const p = await api('/api/presets'); S.presets = p;
    const cur = p.current || {};
    const activeId = (cur.active || {}).id || '';
    document.getElementById('btnRestorePreset').disabled = !cur.has_backup;
    document.getElementById('presetCards').innerHTML = (p.presets || []).map(x => {
      const active = x.id === activeId;
      return '<div class="card preset-card ' + (active ? 'active' : '') + '">' +
        '<div class="phead"><h3>' + esc(x.label) + '</h3>' + (active ? '<span class="chip orange">当前生效</span>' : '<span class="chip muted">' + esc(x.id) + '</span>') + '</div>' +
        '<div class="tagline">' + esc(x.tagline) + '</div>' +
        '<dl class="kv"><dt>营养成员</dt><dd>' + esc((x.member_labels || []).join('、')) + '</dd>' +
        '<dt>忌口</dt><dd>' + esc((x.avoid_tags || []).concat(x.avoid_ingredients || []).join('、') || '无默认忌口') + '</dd>' +
        '<dt>音色</dt><dd>巡检 ' + esc(x.voice_labels?.patrol || '') + ' / 菜谱 ' + esc(x.voice_labels?.recipe || '') + '</dd>' +
        '<dt>安全宽限</dt><dd>在家 ' + esc(x.safety.person_grace_sec) + 's · 离开厨房 ' + esc(x.safety.away_return_grace_sec) + 's</dd>' +
        '<dt>休眠</dt><dd>降亮 ' + esc(x.power.idle_dim_sec) + 's · 熄屏 ' + esc(x.power.idle_sleep_sec) + 's</dd></dl>' +
        '<div class="row"><button class="btn sm" onclick="previewPreset(\'' + esc(x.id) + '\')">预览</button>' +
        '<button class="btn sm primary" onclick="applyPreset(\'' + esc(x.id) + '\')">应用这套</button></div></div>';
    }).join('');
    const active = cur.active;
    document.getElementById('presetCurrent').innerHTML = active
      ? '当前生效：<b>' + esc(active.label) + '</b> · 成员 ' + esc((cur.member_labels || []).join('、')) +
        ' · 忌口 ' + esc((active.avoid_tags || []).concat(active.avoid_ingredients || []).join('、') || '无') +
        ' · 应用时间 ' + esc(active.applied_at ? new Date(active.applied_at * 1000).toLocaleString() : '-')
      : '尚未应用场景预设：当前使用板端默认参数（巡检男声 / 烹饪女声，家 60s / 离开厨房 30s，降亮 30s / 休眠 90s）。';
  }catch(err){ toast('读取预设失败：' + err.message); }
}
async function previewPreset(id){
  try{
    const r = await api('/api/presets/preview', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({preset:id})});
    const c = r.changes || {};
    const row = (k, from, to) => '<div><b>' + esc(k) + '</b>：' + esc(from || '—') + ' → <span class="to">' + esc(to || '—') + '</span></div>';
    document.getElementById('presetPreview').innerHTML =
      '<div class="card preview-box"><div class="row spread"><h3 style="margin:0;font-size:15px">预览：' + esc(r.preset.label) + '</h3>' +
      '<button class="btn sm primary" onclick="applyPreset(\'' + esc(r.preset.id) + '\')">应用这套</button></div>' +
      '<div class="preview-grid" style="margin-top:10px"><div class="diff">' +
      row('营养成员', (c.members?.from_labels || []).join('、'), (c.members?.to_labels || []).join('、')) +
      row('忌口标签', (c.avoid_tags?.from || []).join('、'), (c.avoid_tags?.to || []).join('、')) +
      row('忌口食材', (c.avoid_ingredients?.from || []).join('、'), (c.avoid_ingredients?.to || []).join('、')) +
      '</div><div class="diff">' +
      row('音色', c.voice?.from ? ('巡检 ' + (c.voice.from.patrol?.label || '默认') + ' / 菜谱 ' + (c.voice.from.recipe?.label || '默认')) : '默认：沉稳男声 / 亲切女声', '巡检 ' + (c.voice?.to?.patrol?.label || '') + ' / 菜谱 ' + (c.voice?.to?.recipe?.label || '')) +
      row('安全宽限（在家/离开厨房/确认）', c.safety?.from ? [c.safety.from.person_grace_sec, c.safety.from.away_return_grace_sec, c.safety.from.ack_sec].join('/') + 's' : '默认 60/30/90s', [c.safety.to.person_grace_sec, c.safety.to.away_return_grace_sec, c.safety.to.ack_sec].join('/') + 's') +
      row('休眠（降亮/熄屏）', c.power?.from ? c.power.from.idle_dim_sec + 's/' + c.power.from.idle_sleep_sec + 's' : '默认 30/90s', c.power.to.idle_dim_sec + 's/' + c.power.to.idle_sleep_sec + 's') +
      '</div></div><div class="notice">预览不改盘；点「应用这套」会先保存上一套快照，可随时「恢复上一套」。</div></div>';
  }catch(err){ toast('预览失败：' + err.message); }
}
async function applyPreset(id){
  try{
    await api('/api/presets/apply', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({preset:id})});
    toast('已应用场景预设'); await loadPresets();
  }catch(err){ toast('应用失败：' + err.message); }
}
document.getElementById('btnRestorePreset').addEventListener('click', async () => {
  try{ await api('/api/presets/restore', {method:'POST'}); toast('已恢复上一套'); await loadPresets(); }
  catch(err){ toast('恢复失败：' + err.message); }
});

async function loadRecipes(q){
  try{
    const query = q != null ? q : (document.getElementById('recipeSearch').value || '');
    const r = await api('/api/recipes?q=' + encodeURIComponent(query)); S.recipes = r;
    const cov = (r.coverage_ratio != null) ? (r.covered + '/' + r.pool + ' · ' + Math.round(r.coverage_ratio * 100) + '%') : (r.pool ? r.covered + '/' + r.pool : '—');
    document.getElementById('recipeStats').innerHTML =
      metric('菜谱总数', r.total, '道', '本地 recipes.json 真值库', 'orange') +
      metric('食材池覆盖', cov, '', r.metrics_source, 'teal') +
      metric('菜谱库体积', r.file_kb, 'KB', '单文件 JSON，无外部数据库', 'blue');
    document.getElementById('recipeList').innerHTML = (r.items || []).length ? r.items.map(x =>
      '<button type="button" class="recipe recipe-open" data-name="' + esc(x.name) + '" onclick="openRecipeDetail(this.dataset.name)" aria-label="查看菜谱 ' + esc(x.name) + ' 的完整做法">' +
      '<div class="rname"><span>' + esc(x.name) + '</span><span class="chip muted">' + esc(x.mins) + ' 分钟 · ' + esc(x.steps_count) + ' 步</span></div>' +
      '<div class="rneed">' + ((x.primary_ingredients || []).length ? ('主料：' + esc(x.primary_ingredients.join('、')) + '<br>') : '') + '食材：' + esc((x.needs || []).join('、')) + '</div>' +
      '<div class="poolwrap">' + (x.tags || []).map(t => '<span class="chip muted">' + esc(t) + '</span>').join('') + '</div>' +
      '<div class="ropen">查看做法 <span aria-hidden="true">→</span></div></button>'
    ).join('') : '<div class="empty" style="grid-column:1/-1">没有匹配「' + esc(query) + '」的菜谱</div>';
    document.getElementById('poolMeta').textContent = r.pool ? (r.pool_names.length + ' 种常见食材，当前匹配 ' + r.matched + ' 道') : '';
    document.getElementById('poolWrap').innerHTML = (r.pool_names || []).map(n => '<span class="chip">' + esc(n) + '</span>').join('') || '<span class="chip muted">暂无食材池</span>';
    S.poolNames = r.pool_names || [];
    renderPantrySuggest();
  }catch(err){ toast('读取菜谱失败：' + err.message); }
}
document.getElementById('btnRecipeSearch').addEventListener('click', () => loadRecipes());
document.getElementById('recipeSearch').addEventListener('keydown', e => { if(e.key === 'Enter') loadRecipes(); });

let __recipeTrigger = null;
async function openRecipeDetail(name){
  const modal = document.getElementById('recipeModal');
  if(!modal || !name) return;
  __recipeTrigger = document.activeElement;
  document.getElementById('recipeTitle').textContent = name;
  document.getElementById('recipeMeta').innerHTML = '<span class="chip muted">读取做法中…</span>';
  document.getElementById('recipeBody').innerHTML = '';
  modal.classList.add('open');
  document.body.style.overflow = 'hidden';
  try{
    const r = await api('/api/recipes/detail?name=' + encodeURIComponent(name));
    if(!modal.classList.contains('open')) return;
    document.getElementById('recipeTitle').textContent = r.name || name;
    const tags = (r.tags || []).map(t => '<span class="chip muted">' + esc(t) + '</span>').join('');
    document.getElementById('recipeMeta').innerHTML =
      '<span class="chip orange">' + esc(r.mins || 0) + ' 分钟</span>' +
      '<span class="chip">' + esc(r.steps_count || (r.steps || []).length) + ' 步</span>' + tags;
    const chips = (arr) => arr && arr.length ? arr.map(x => '<span class="chip">' + esc(x) + '</span>').join('') : '<span class="chip muted">—</span>';
    let body = '';
    if((r.primary_ingredients || []).length){
      body += '<div class="rblock"><h3>主料</h3><div class="rchips">' + chips(r.primary_ingredients) + '</div></div>';
    }
    body += '<div class="rblock"><h3>食材</h3><div class="rchips">' + chips(r.needs) + '</div></div>';
    if((r.extra_needs || []).length){
      body += '<div class="rblock"><h3>另需</h3><div class="rchips">' + chips(r.extra_needs) + '</div></div>';
    }
    body += '<div class="rblock"><h3>做法</h3><ol class="rsteps">' +
      ((r.steps || []).length ? r.steps.map(st => '<li>' + esc(st) + '</li>').join('') : '<li>暂无步骤</li>') + '</ol></div>';
    if((r.timers || []).length){
      body += '<div class="rblock"><h3>灶灵定时提醒</h3><ul class="rtimers">' + r.timers.map(t =>
        '<li>第 ' + esc(Number(t.at) + 1) + ' 步后 · ' + esc(t.sec) + ' 秒' + (t.say ? '：' + esc(t.say) : '') + '</li>').join('') + '</ul></div>';
    }
    const ev = r.evidence || {};
    if(ev.total){
      body += '<div class="rblock"><h3>做菜实拍复核 <small style="color:var(--muted);font-weight:500">共 ' + esc(ev.total) + ' 条 · 带截图 ' + esc(ev.with_photo || 0) + ' 条</small></h3>';
      if((ev.rows || []).length){
        body += '<div class="evi-grid">' + ev.rows.map(x => {
          const img = x.photo_ok
            ? '<img loading="lazy" src="' + esc(apiUrl('/api/audit/photo/' + encodeURIComponent(x.photo_name))) + '" onclick="openView(this.src)" alt="' + esc(r.name) + ' 做菜步骤截图">'
            : '<div class="evi-ph">' + (x.photo_status === 'missing' ? '截图缺失' : (x.photo_status === 'mismatch' ? '截图校验不一致' : '无截图')) + '</div>';
          const stepTxt = (x.step != null && x.step !== '') ? (' · 第 ' + esc(x.step) + (x.steps_total ? ('/' + esc(x.steps_total)) : '') + ' 步') : '';
          return '<div class="evi-item">' + img + '<div class="evi-meta"><b>' + esc(x.title || x.action || '做菜事件') + '</b><br>' +
            esc((x.time || '').slice(5)) + stepTxt + '</div></div>';
        }).join('') + '</div>';
      }else{
        body += '<p class="tip">这道菜有做菜审计记录，但还没有带图步骤。</p>';
      }
      body += '</div>';
    }
    body += '<div class="rnote">来自本地 kitchen/recipes.json 真值库' + (r.source ? (' · 来源：' + esc(r.source)) : '') + '；灶灵只按真值步骤教学，不自由编步骤。</div>';
    document.getElementById('recipeBody').innerHTML = body;
    const closeBtn = document.getElementById('recipeClose');
    if(closeBtn) closeBtn.focus();
  }catch(err){
    document.getElementById('recipeMeta').innerHTML = '';
    document.getElementById('recipeBody').innerHTML = '<div class="empty">读取菜谱失败：' + esc(err.message) + '</div>';
  }
}
function closeRecipe(){
  const modal = document.getElementById('recipeModal');
  if(!modal) return;
  modal.classList.remove('open');
  document.body.style.overflow = '';
  if(__recipeTrigger && __recipeTrigger.focus){ try{ __recipeTrigger.focus(); }catch(e){} }
  __recipeTrigger = null;
}
document.addEventListener('keydown', e => {
  if(e.key !== 'Escape') return;
  if(document.getElementById('auditModal')?.classList.contains('open')) closeAuditDetail();
  else if(document.getElementById('recipeModal')?.classList.contains('open')) closeRecipe();
});

/* ---------- 记录与报告：巡检/烹饪截图证据 + 哈希链复核 + 报告导出 ---------- */
function auditPhotoUrl(name){ return apiUrl('/api/audit/photo/' + encodeURIComponent(name)); }
function reviewChip(x){
  const rv = x.review;
  if(rv && rv.status === 'reviewed') return '<span class="chip" title="' + esc((rv.note || '') + ' · ' + (rv.time || '')) + '">已复核</span>';
  if(rv && rv.status === 'flagged') return '<span class="chip amber" title="' + esc((rv.note || '') + ' · ' + (rv.time || '')) + '">需跟进</span>';
  return '<span class="chip muted">待复核</span>';
}
function auditKindChip(x){
  return '<span class="chip orange">' + esc(x.kind_label || '事件') + '</span>';
}
function auditMedia(x, big){
  const cls = big ? 'audit-detail-img' : 'audit-thumb';
  if(x.photo_ok || x.photo_status === 'mismatch'){
    if(!x.photo_name) return '<div class="' + (big ? 'audit-detail-ph' : 'audit-ph') + '">截图文件名缺失</div>';
    return '<img class="' + cls + '" loading="lazy" src="' + esc(auditPhotoUrl(x.photo_name)) + '" onclick="openView(this.src)" alt="' + esc((x.kind_label || '') + '证据截图') + '">';
  }
  const why = x.photo_status === 'missing' ? '截图文件缺失（审计记录有声明但归档找不到）' : '这条事件没有截图证据';
  return '<div class="' + (big ? 'audit-detail-ph' : 'audit-ph') + '">' + why + '</div>';
}
function renderAuditFilters(d){
  const f = S.auditFilter;
  const kc = d.counts || {};
  const kinds = [
    ['all', '全部', d.total],
    ['patrol', '巡检', kc.patrol || 0],
    ['recipe', '烹饪（食材池/选菜/做菜）', (kc.pool || 0) + (kc.select || 0) + (kc.cook || 0)],
    ['diet', '饮食', kc.diet || 0],
  ];
  document.getElementById('auditKindFilters').innerHTML = kinds.map(([k, label, n]) =>
    '<button type="button" class="afilter' + (f.kind === k ? ' active' : '') + '" data-kind="' + k + '" onclick="setAuditFilter(\'kind\',\'' + k + '\')">' + esc(label) + '<small>' + esc(n) + '</small></button>'
  ).join('');
  const rc = d.review_counts || {};
  const reviews = [
    ['all', '全部状态', rc.total || 0],
    ['pending', '待复核', rc.pending || 0],
    ['reviewed', '已复核', rc.reviewed || 0],
    ['flagged', '需跟进', rc.flagged || 0],
  ];
  document.getElementById('auditReviewFilters').innerHTML = reviews.map(([k, label, n]) =>
    '<button type="button" class="afilter' + (f.review === k ? ' active' : '') + '" data-review="' + k + '" onclick="setAuditFilter(\'review\',\'' + k + '\')">' + esc(label) + '<small>' + esc(n) + '</small></button>'
  ).join('');
  document.getElementById('auditOnlyPhoto').checked = !!f.only_photo;
}
function renderAuditSummary(d){
  const c = d.conclusion || {};
  const box = document.getElementById('auditConclusion');
  box.className = 'audit-conclusion card ' + esc(c.level || 'empty');
  box.innerHTML = '<div class="ac-title">' + esc(c.label || '复核结果') + '</div><div class="ac-detail">' + esc(c.detail || '') + '</div>';
  const ph = d.photos || {};
  const rc = d.review_counts || {};
  const chain = d.chain || {};
  document.getElementById('auditMetrics').innerHTML =
    metric('审计记录', d.total, '条', '巡检 ' + (d.counts.patrol || 0) + ' · 食材池 ' + (d.counts.pool || 0) + ' · 选菜 ' + (d.counts.select || 0) + ' · 做菜 ' + (d.counts.cook || 0), 'teal') +
    metric('带截图证据', (d.with_photo || 0) + '/' + (d.total || 0), '', '照片校验 ' + (ph.ok_count || 0) + '/' + (ph.total || 0) + ' · 缺失 ' + (ph.missing || 0) + ' · 不一致 ' + (ph.mismatch || 0), ph.ok ? 'blue' : 'amber') +
    metric('复核进度', rc.reviewed || 0, '条', '待复核 ' + (rc.pending || 0) + ' · 需跟进 ' + (rc.flagged || 0), rc.flagged ? 'amber' : 'orange') +
    metric('今日证据', (d.today || {}).total || 0, '条', (d.today || {}).date + ' · 带截图 ' + ((d.today || {}).with_photo || 0) + ' 条', '');
  document.getElementById('auditGenerated').textContent = '复核时间 ' + (d.generated_time || '—') + ' · 链 ' + (chain.count || 0) + ' 条' + (chain.ok ? ' OK' : ' 异常');
  document.getElementById('auditChecks').innerHTML = (d.checks || []).map(c => {
    const tag = c.level === 'ok' ? '通过' : (c.level === 'warn' ? '需留意' : '未通过');
    const cls = c.level === 'ok' ? '' : (c.level === 'warn' ? ' amber' : ' red');
    return '<div class="check-row ' + esc(c.level) + '"><span class="check-dot"></span><b>' + esc(c.label) + '</b><span>' + esc(c.detail) + '</span><span class="chip' + cls + '">' + tag + '</span></div>';
  }).join('');
  renderAuditFilters(d);
}
function auditCardHtml(x, idx){
  const media = auditMedia(x, false) + '<div class="aline">#' + esc(x.line) + ' · ' + esc((x.time || '').slice(5)) + '</div>';
  const dishTxt = x.dish ? '<span class="chip">' + esc(x.dish) + '</span>' : '';
  return '<article class="audit-card" data-line="' + esc(x.line) + '">' +
    '<div class="amedia">' + media + '</div>' +
    '<div class="audit-body">' +
      '<div class="audit-top">' + auditKindChip(x) + (x.risk ? riskChip(x.risk) : '') + reviewChip(x) + dishTxt + '<time>' + esc(x.time || '') + '</time></div>' +
      '<h3 class="audit-title">' + esc(x.title || '事件') + '</h3>' +
      '<p class="audit-summary">' + esc(x.summary || '') + '</p>' +
      '<div class="audit-foot"><span class="chip muted" title="' + esc(x.hash) + '">#' + esc(x.hash_short) + '</span>' +
        (x.photo_status === 'mismatch' ? '<span class="chip red">截图校验不一致</span>' : (x.photo_status === 'missing' ? '<span class="chip red">截图缺失</span>' : '')) +
      '</div>' +
      '<div class="audit-actions">' +
        '<button type="button" class="btn sm primary" onclick="openAuditDetail(' + idx + ')">复核详情</button>' +
        ((x.photo_ok || x.photo_status === 'mismatch') && x.photo_name ? '<button type="button" class="btn sm ghost" data-src="' + esc(auditPhotoUrl(x.photo_name)) + '" onclick="openView(this.dataset.src)">看大图</button>' : '') +
      '</div>' +
    '</div></article>';
}
function renderAuditList(){
  const box = document.getElementById('auditList');
  const items = S.auditItems || [];
  if(!items.length){
    box.innerHTML = '<div class="empty">当前筛选条件下没有记录。完成巡检或做菜后，这里会出现带截图的证据记录。</div>';
    return;
  }
  box.innerHTML = items.map((x, i) => auditCardHtml(x, i)).join('');
}
async function loadAudit(append, opts){
  const force = !!(opts && opts.force);
  const seq = (S.auditSeq = (S.auditSeq || 0) + 1);
  S.auditBusy = (S.auditBusy || 0) + 1;
  const refreshBtn = document.getElementById('btnAuditRefresh');
  const moreBtn = document.getElementById('btnAuditMore');
  if(refreshBtn){
    refreshBtn.disabled = true;
    if(force){ refreshBtn.setAttribute('aria-busy', 'true'); refreshBtn.textContent = '复核中…'; }
  }
  if(moreBtn) moreBtn.disabled = true;
  const f = S.auditFilter;
  const offset = append ? (S.auditItems || []).length : 0;
  const qs = 'kind=' + encodeURIComponent(f.kind) + '&review=' + encodeURIComponent(f.review) +
    '&only_photo=' + (f.only_photo ? '1' : '0') + '&limit=24&offset=' + offset +
    (force ? '&verify=1' : '');
  try{
    const d = await api('/api/audit?' + qs);
    if(seq !== S.auditSeq) return;
    S.audit = d;
    S.auditItems = append ? (S.auditItems || []).concat(d.items || []) : (d.items || []);
    renderAuditSummary(d);
    renderAuditList();
    document.getElementById('btnAuditMore').hidden = !d.has_more;
    if(force) toast('已重新复核证据链与截图');
  }catch(err){
    if(seq !== S.auditSeq) return;
    document.getElementById('auditConclusion').className = 'audit-conclusion card bad';
    document.getElementById('auditConclusion').innerHTML = '<div class="ac-title">读取记录失败</div><div class="ac-detail">' + esc(err.message) + '</div>';
    document.getElementById('auditList').innerHTML = '<div class="empty">读取失败：' + esc(err.message) + '</div>';
  }finally{
    S.auditBusy = Math.max(0, (S.auditBusy || 1) - 1);
    const busy = S.auditBusy > 0;
    if(refreshBtn){
      refreshBtn.disabled = busy;
      refreshBtn.removeAttribute('aria-busy');
      if(!busy) refreshBtn.textContent = '刷新复核';
    }
    if(moreBtn) moreBtn.disabled = busy;
  }
}
function setAuditFilter(key, value){
  S.auditFilter[key] = value;
  loadAudit(false);
}
function auditMetaCells(x){
  const m = x.meta || {};
  const cells = [];
  const add = (k, v) => { if(v !== undefined && v !== null && v !== '' && !(Array.isArray(v) && !v.length)) cells.push('<div class="cell"><b>' + esc(k) + '</b>' + esc(typeof v === 'object' ? JSON.stringify(v) : String(v)) + '</div>'); };
  if(x.kind === 'patrol'){
    if(x.risk) add('风险判定', (x.risk_label || x.risk) + '（' + x.risk + '）');
    add('巡检方式', m.via || m.trigger || x.action);
    if(m.points) add('巡检点位', m.points);
    if(Array.isArray(m.detail) && m.detail.length){
      add('点位明细', m.detail.map(p => (p.name || p.point || '点位') + '：' + (p.normal ? '正常' : '异常') + (p.summary ? ' · ' + p.summary : '') + (Array.isArray(p.hazards) && p.hazards.length ? ' · 隐患：' + p.hazards.join('、') : '')).join('；'));
    }
    if(Array.isArray(m.abnormal)) add('异常点位', m.abnormal.join('、'));
  }else if(x.kind === 'cook'){
    if(x.dish) add('菜名', x.dish);
    if(m.step != null || m.idx != null) add('步骤', (m.idx != null ? m.idx : m.step) + (m.total ? ' / ' + m.total : ''));
    if(m.via) add('触发方式', m.via);
    if(m.text) add('灶灵回复', m.text);
    if(m.done != null) add('本轮完成', m.done ? '是' : '否');
    if(m.screen) add('屏幕', m.screen);
  }else{
    if(m.ingredients) add('食材', Array.isArray(m.ingredients) ? m.ingredients.join('、') : m.ingredients);
    if(m.dishes) add('结果', Array.isArray(m.dishes) ? m.dishes.join('、') : m.dishes);
    if(m.via) add('触发方式', m.via);
  }
  add('动作', x.action);
  if(x.cue) add('反馈 cue', x.cue);
  return cells.length ? '<div class="audit-meta-grid">' + cells.join('') + '</div>' : '';
}
function openAuditDetail(idx){
  const x = S.auditItems[idx];
  if(!x) return;
  S.auditDetail = x;
  document.getElementById('auditTitle').textContent = x.title || '复核详情';
  const rv = x.review;
  document.getElementById('auditDetailMeta').innerHTML =
    auditKindChip(x) + (x.risk ? riskChip(x.risk) : '') + reviewChip(x) +
    '<span class="chip muted">#' + esc(x.line) + '</span><span class="chip muted">' + esc(x.time || '') + '</span>';
  const photoState = x.photo_status === 'ok' ? '✅ SHA-256 校验通过' : (x.photo_status === 'mismatch' ? '❌ 截图内容哈希与审计声明不一致' : (x.photo_status === 'missing' ? '❌ 截图文件缺失' : '无截图证据'));
  let body = auditMedia(x, true);
  body += '<p class="audit-detail-summary">' + esc(x.summary || '（无摘要）') + '</p>';
  body += '<div class="audit-meta-grid">' +
    '<div class="cell"><b>证据截图</b>' + photoState + '</div>' +
    '<div class="cell"><b>事件类型</b>' + esc(x.kind_label || x.kind) + ' · ' + esc(x.action || '') + '</div>' +
    (x.dish ? '<div class="cell"><b>菜名</b>' + esc(x.dish) + '</div>' : '') +
    '</div>';
  body += auditMetaCells(x);
  body += '<div class="audit-meta-grid">' +
    '<div class="cell"><b>记录哈希（SHA-256 链）</b><span class="audit-hash">' + esc(x.hash || '—') + '</span></div>' +
    '<div class="cell"><b>前一条哈希</b><span class="audit-hash">' + esc(x.prev_hash || '—') + '</span></div>' +
    '<div class="cell" style="grid-column:1/-1"><b>截图声明哈希</b><span class="audit-hash">' + esc(x.photo_sha256 || '—') + '</span></div>' +
    '</div>';
  body += '<details class="audit-raw"><summary>查看原始元数据 JSON</summary><pre class="audit-json">' + esc(JSON.stringify(x.meta || {}, null, 2)) + '</pre></details>';
  document.getElementById('auditDetailBody').innerHTML = body;
  document.getElementById('auditReviewNote').value = (rv && rv.note) || '';
  document.getElementById('auditReviewCurrent').textContent = rv
    ? ('当前：' + (rv.status === 'reviewed' ? '已复核' : '需跟进') + (rv.note ? ' · 备注：' + rv.note : '') + (rv.time ? ' · ' + rv.time : ''))
    : '当前：待复核。复核标记保存在 audit_reviews.json，不修改原始审计链。';
  const modal = document.getElementById('auditModal');
  modal.classList.add('open');
  document.body.style.overflow = 'hidden';
  const cb = document.getElementById('auditClose'); if(cb) cb.focus();
}
function closeAuditDetail(){
  const modal = document.getElementById('auditModal');
  if(!modal) return;
  modal.classList.remove('open');
  if(!document.getElementById('recipeModal')?.classList.contains('open') && document.getElementById('viewer').style.display !== 'flex') document.body.style.overflow = '';
  S.auditDetail = null;
}
async function submitAuditReview(status){
  const x = S.auditDetail;
  if(!x) return;
  const note = document.getElementById('auditReviewNote').value || '';
  try{
    const r = await api('/api/review/mark', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({hash:x.hash, status:status, note:note})});
    toast(r.review ? (r.review.status === 'reviewed' ? '已标记为已复核' : '已标记为需跟进') : '已取消复核标记');
    closeAuditDetail();
    await loadAudit(false);
  }catch(err){ toast('复核标记失败：' + err.message); }
}

/* ---------- 家里的食材本：PC 管理 + 手机补拍链接 ---------- */
function pantrySourceLabel(src){
  const map = {manual:'手动添加', pool:'常见食材', photo:'照片导入', phone:'手机补拍', voice:'随口说', camera:'相机识别', board:'设备确认'};
  return String(src || 'manual').split('+').map(x => map[x] || x).join(' + ');
}
function pantryFind(name){
  return ((S.pantry && S.pantry.items) || []).find(x => x.name === name) || null;
}
async function loadPantry(){
  try{
    const p = await api('/api/pantry'); S.pantry = p;
    renderPantry();
  }catch(err){
    const box = document.getElementById('pantryList');
    if(box){ box.innerHTML = ''; const e = document.createElement('p'); e.className='cap-empty'; e.textContent='食材本读取失败：' + err.message; box.appendChild(e); }
  }
}
function renderPantry(){
  const box = document.getElementById('pantryList'), meta = document.getElementById('pantryMeta');
  if(!box) return;
  const items = (S.pantry && S.pantry.items) || [];
  if(meta) meta.textContent = items.length ? ('共 ' + items.length + ' 样 · 点「详情」改备注或移除') : '还没有食材';
  box.innerHTML = '';
  if(!items.length){
    const e = document.createElement('p'); e.className='cap-empty';
    e.textContent = '食材本还是空的：在左边输入食材加入，或在右边导入冰箱/橱柜照片。';
    box.appendChild(e);
  }else{
    items.forEach(it => {
      const chip = document.createElement('span'); chip.className='pantry-item';
      const nm = document.createElement('span'); nm.className='nm'; nm.textContent=it.name; chip.appendChild(nm);
      const bd = document.createElement('button'); bd.type='button'; bd.textContent='详情'; bd.title='查看食材详情';
      bd.setAttribute('aria-label', '查看 ' + it.name + ' 详情');
      bd.onclick = () => showPantryDetail(it.name); chip.appendChild(bd);
      const rm = document.createElement('button'); rm.type='button'; rm.className='rm'; rm.textContent='×'; rm.title='移除 ' + it.name;
      rm.setAttribute('aria-label', '移除 ' + it.name);
      rm.onclick = () => removePantryItem(it.name); chip.appendChild(rm);
      box.appendChild(chip);
    });
  }
  if(S.pantryDetail && !items.some(x => x.name === S.pantryDetail)){ S.pantryDetail = null; const d=document.getElementById('pantryDetail'); if(d){ d.hidden=true; d.innerHTML=''; } }
  if(S.pantryDetail && items.some(x => x.name === S.pantryDetail)) showPantryDetail(S.pantryDetail, true);
  renderPantrySuggest();
}
function renderPantrySuggest(){
  const wrap = document.getElementById('pantrySuggestWrap'), box = document.getElementById('pantrySuggest');
  if(!wrap || !box) return;
  const inBook = new Set(((S.pantry && S.pantry.items) || []).map(x => x.name));
  const names = (S.poolNames || []).filter(n => !inBook.has(n)).slice(0, 36);
  box.innerHTML = '';
  wrap.hidden = !names.length;
  names.forEach(n => {
    const b = document.createElement('button'); b.type='button'; b.className='chip'; b.style.cursor='pointer'; b.style.minHeight='32px';
    b.textContent = '+ ' + n; b.title = '把 ' + n + ' 加入食材本';
    b.onclick = () => addPantryNames([n], 'pool');
    box.appendChild(b);
  });
}
async function addPantryNames(names, source){
  try{
    const out = await api('/api/pantry/items', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({names:names, source:source || 'manual'})});
    toast(out.added && out.added.length ? ('已加入：' + out.added.join('、')) : '食材本已更新');
    await loadPantry();
  }catch(err){ toast('加入失败：' + err.message); }
}
function addPantryFromInput(){
  const inp = document.getElementById('pantryInput'); if(!inp) return;
  const raw = inp.value.trim(); if(!raw){ toast('先输入食材名，如：西红柿、鸡蛋'); inp.focus(); return; }
  addPantryNames([raw], 'manual').then(() => { inp.value = ''; });
}
function showPantryDetail(name, silent){
  const item = pantryFind(name); const box = document.getElementById('pantryDetail'); if(!box) return;
  if(!item){ box.hidden = true; box.innerHTML=''; return; }
  S.pantryDetail = name;
  box.hidden = false;
  box.innerHTML = '<div><b>' + esc(item.name) + '</b> <span class="chip muted">' + esc(pantrySourceLabel(item.source)) + '</span></div>' +
    '<div>加入：' + esc(fmtPhotoTime(item.added_at)) + (item.updated_at && item.updated_at !== item.added_at ? ' · 更新：' + esc(fmtPhotoTime(item.updated_at)) : '') + '</div>' +
    '<label for="pantryNote" style="display:block;margin-top:6px">备注（如：2 个、快用完）</label>' +
    '<input type="text" id="pantryNote" maxlength="160" placeholder="写点备注，方便下次盘点" value="' + esc(item.note || '') + '">' +
    '<div class="photo-actions"><button type="button" class="btn sm primary" id="btnPantrySave">保存备注</button>' +
    '<button type="button" class="btn sm" id="btnPantryClose">收起</button>' +
    '<button type="button" class="btn sm danger" id="btnPantryRemove2">从食材本移除</button></div>';
  document.getElementById('btnPantrySave').onclick = () => savePantryNote(item.name);
  document.getElementById('btnPantryClose').onclick = () => { S.pantryDetail=null; box.hidden=true; box.innerHTML=''; };
  document.getElementById('btnPantryRemove2').onclick = () => removePantryItem(item.name);
  if(!silent) { try{ box.scrollIntoView({block:'nearest'}); }catch(e){} }
}
async function savePantryNote(name){
  const inp = document.getElementById('pantryNote'); if(!inp) return;
  try{
    await api('/api/pantry/update', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name, note:inp.value})});
    toast('备注已保存'); await loadPantry();
  }catch(err){ toast('保存失败：' + err.message); }
}
async function removePantryItem(name){
  try{
    await api('/api/pantry/remove', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name})});
    if(S.pantryDetail === name) S.pantryDetail = null;
    toast('已从食材本移除「' + name + '」'); await loadPantry();
  }catch(err){ toast('移除失败：' + err.message); }
}
(function initPantry(){
  const btn = document.getElementById('btnPantryAdd'); if(btn) btn.addEventListener('click', addPantryFromInput);
  const inp = document.getElementById('pantryInput'); if(inp) inp.addEventListener('keydown', e => { if(e.key === 'Enter'){ e.preventDefault(); addPantryFromInput(); } });
})();

function renderNotify(n){
  S.notify = n;
  const labelOf = id => ({feishu:'飞书机器人', serverchan:'Server酱', wxpusher:'WxPusher', wecom:'企业微信', hardware:'屏幕+语音+补光灯'}[id] || id || '');
  document.getElementById('notifyChannel').textContent = n.channel ? '当前通道：' + labelOf(n.channel) + '（默认）' : '当前未配置通道';
  document.getElementById('notifyChannels').innerHTML = (n.channels || []).map(c =>
    '<div class="row spread" style="padding:9px 10px;border:1px solid var(--line);border-radius:11px;background:rgba(7,28,27,.4)">' +
    '<div><b>' + esc(c.label) + '</b>' + (c.default ? ' <span class="chip amber">默认</span>' : '') +
    '<div style="font-size:11.5px;color:var(--muted)">' + esc(c.detail) + '</div></div>' +
    '<span class="chip ' + (c.ready ? 'teal' : 'muted') + '">' + (c.ready ? '已就绪' : '未配置/预留') + '</span></div>'
  ).join('');
  const activeCh = (n.channels || []).find(c => c.id === n.channel);
  const testBtn = document.getElementById('btnNotifyTest');
  if(testBtn){
    testBtn.disabled = !(activeCh && activeCh.ready);
    testBtn.textContent = activeCh && activeCh.id === 'feishu' ? '发送飞书测试' : '发送通知测试';
  }
  const testState = document.getElementById('notifyTestState');
  if(testState) testState.textContent = activeCh
    ? (activeCh.ready ? '默认通道：' + activeCh.label + ' · 已就绪' : activeCh.label + ' 未配置，无法测试')
    : '当前未配置通知通道';
  const st = n.device || {}, wake = n.wake_preview || {}, safe = n.safety || {}, pw = n.power || {};
  const wakeTxt = Object.keys(wake).length ? Object.entries(wake).map(([k,v]) => k + ' ' + v + 'ms').join(' · ') : '见板端测试数据';
  document.getElementById('hardwareInfo').innerHTML =
    '<dl class="kv"><dt>设备状态</dt><dd>' + esc(st.label || '未知') + '</dd>' +
    '<dt>实时心跳</dt><dd>' + esc(st.heartbeat_time && st.heartbeat_time !== '-' ? st.heartbeat_time + (st.heartbeat_age_sec != null ? '（' + Math.round(st.heartbeat_age_sec) + ' 秒前）' : '') : '尚无实时心跳') + (st.heartbeat_source ? ' · ' + esc(st.heartbeat_source) : '') + '</dd>' +
    '<dt>最近上电事件</dt><dd>' + esc(st.time && st.time !== '-' ? st.time : '无') + '</dd>' +
    '<dt>背光</dt><dd>' + esc(st.backlight == null ? '—' : st.backlight) + '</dd>' +
    '<dt>唤醒预览</dt><dd>' + esc(wakeTxt) + '</dd>' +
    '<dt>安全阈值</dt><dd>灶热 ' + esc(safe.stove_hot_threshold) + ' · 在家 ' + esc(safe.person_grace_sec) + 's · 离开厨房 ' + esc(safe.away_return_grace_sec) + 's · 确认 ' + esc(safe.ack_sec) + 's（' + esc(safe.source || '默认阈值') + '）</dd>' +
    '<dt>闲时省电</dt><dd>降亮 ' + esc(pw.idle_dim_sec) + 's · 熄屏 ' + esc(pw.idle_sleep_sec) + 's</dd></dl>';
  const setVal = (id, v) => { const el = document.getElementById(id); if(el) el.value = (v == null ? '' : v); };
  setVal('hwStoveHot', safe.stove_hot_threshold);
  setVal('hwPersonGrace', safe.person_grace_sec);
  setVal('hwAwayGrace', safe.away_return_grace_sec);
  setVal('hwAck', safe.ack_sec);
  setVal('hwIdleDim', pw.idle_dim_sec);
  setVal('hwIdleSleep', pw.idle_sleep_sec);
  const srcEl = document.getElementById('hwSource'); if(srcEl) srcEl.textContent = safe.source || '默认阈值';
  const pwNow = document.getElementById('hwPowerNow'); if(pwNow) pwNow.textContent = '当前 ' + esc(pw.idle_dim_sec) + ' / ' + esc(pw.idle_sleep_sec) + ' 秒';
  const opts = n.voice_options || {}, voice = n.voice || {};
  const fillVoice = (mode, selId) => {
    const el = document.getElementById(selId); if(!el) return;
    const list = opts[mode] || [];
    const cur = (voice[mode] && voice[mode].id) || '';
    el.innerHTML = list.map(o => '<option value="' + esc(o.id) + '">' + esc(o.label) + '</option>').join('');
    const want = (list.some(o => o.id === cur) ? cur : ((list[0] && list[0].id) || ''));
    if(want) el.value = want;
  };
  fillVoice('patrol', 'hwVoicePatrol');
  fillVoice('recipe', 'hwVoiceRecipe');
  updateVoiceHint();
  const s = document.getElementById('hwSaveState');
  if(s && !s.textContent) s.textContent = '保存后板端约 1–2 秒自动生效';
  const vNow = document.getElementById('hwVoiceNow');
  if(vNow) vNow.textContent = '当前 巡检 ' + esc((voice.patrol && voice.patrol.label) || '沉稳男声') + ' / 菜谱 ' + esc((voice.recipe && voice.recipe.label) || '亲切女声');
  document.getElementById('notifyVoice').textContent = '当前音色：巡检 ' + ((voice.patrol && voice.patrol.label) || '沉稳男声') + ' / 菜谱 ' + ((voice.recipe && voice.recipe.label) || '亲切女声') + (n.hot_reload_note ? ' · ' + n.hot_reload_note : '');
  document.querySelector('#feedbackTable tbody').innerHTML = (n.feedback_spec || []).map(r =>
    '<tr><td><b>' + esc(r.label) + '</b><br><span style="color:var(--muted)">' + esc(r.key) + '</span></td>' +
    '<td>' + esc(r.light) + '</td><td><span class="chip" style="background:' + esc(r.screen) + '22;border-color:' + esc(r.screen) + '">' + esc(r.screen) + ' · ' + esc(r.screen_ms) + 'ms</span></td>' +
    '<td>' + esc(r.sound) + '</td><td>' + esc(r.voice) + '</td></tr>'
  ).join('');
  document.getElementById('feedbackNote').textContent = n.feedback_note || '';
}
function updateVoiceHint(){
  const n = S.notify || {}, opts = n.voice_options || {};
  const hint = (mode, selId, descId, egId) => {
    const el = document.getElementById(selId); if(!el) return;
    const opt = (opts[mode] || []).find(o => o.id === el.value) || ((opts[mode] || [])[0] || {});
    const desc = document.getElementById(descId);
    if(desc) desc.textContent = opt.description || '默认 ' + (opt.label || '');
    const eg = document.getElementById(egId);
    if(eg) eg.textContent = '示例：' + (opt.example_text || '');
  };
  hint('patrol', 'hwVoicePatrol', 'hwVoicePatrolDesc', 'hwVoicePatrolEg');
  hint('recipe', 'hwVoiceRecipe', 'hwVoiceRecipeDesc', 'hwVoiceRecipeEg');
}
function fillHardwareDefaults(){
  const n = S.notify || {}, d = n.defaults || {}, safe = d.safety || {}, pw = d.power || {}, v = d.voice || {};
  const setVal = (id, val) => { const el = document.getElementById(id); if(el) el.value = (val == null ? '' : val); };
  setVal('hwStoveHot', safe.stove_hot_threshold);
  setVal('hwPersonGrace', safe.person_grace_sec);
  setVal('hwAwayGrace', safe.away_return_grace_sec);
  setVal('hwAck', safe.ack_sec);
  setVal('hwIdleDim', pw.idle_dim_sec);
  setVal('hwIdleSleep', pw.idle_sleep_sec);
  const sel = (id, val) => { const el = document.getElementById(id); if(el && val) el.value = val; };
  sel('hwVoicePatrol', (v.patrol && v.patrol.id) || 'patrol_male_steady');
  sel('hwVoiceRecipe', (v.recipe && v.recipe.id) || 'recipe_female_warm');
  updateVoiceHint();
  const st = document.getElementById('hwSaveState'); if(st) st.textContent = '已填入默认示例（尚未保存，点「保存并生效」）';
}
async function saveHardwareSettings(){
  const btn = document.getElementById('btnHwSave');
  const state = document.getElementById('hwSaveState');
  const val = id => { const el = document.getElementById(id); return el ? String(el.value).trim() : ''; };
  const payload = {
    safety: {stove_hot_threshold: val('hwStoveHot'), person_grace_sec: val('hwPersonGrace'), away_return_grace_sec: val('hwAwayGrace'), ack_sec: val('hwAck')},
    power: {idle_dim_sec: val('hwIdleDim'), idle_sleep_sec: val('hwIdleSleep')},
    voice: {patrol_id: val('hwVoicePatrol'), recipe_id: val('hwVoiceRecipe')}
  };
  if(btn) btn.disabled = true;
  if(state) state.textContent = '正在保存…';
  try{
    const r = await api('/api/hardware/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
    if(r && r.report) renderNotify(r.report); else await loadNotify();
    if(state) state.textContent = '已保存，板端约 1–2 秒自动生效';
    toast('硬件参数已保存并生效');
    if(S.tab === 'sim') loadSim();
  }catch(err){
    if(state) state.textContent = '保存失败：' + err.message;
    toast('保存失败：' + err.message);
  }finally{ if(btn) btn.disabled = false; }
}
async function loadNotify(){
  try{ renderNotify(await api('/api/notify')); }
  catch(err){ toast('读取通知与硬件失败：' + err.message); }
}

async function sendNotifyTest(){
  const n = S.notify || {};
  const ch = n.channel || 'feishu';
  const btn = document.getElementById('btnNotifyTest');
  const state = document.getElementById('notifyTestState');
  if(btn) btn.disabled = true;
  if(state) state.textContent = '正在发送测试消息…';
  try{
    const r = await api('/api/notify/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({channel: ch})});
    if(state) state.textContent = r.message || (r.ok ? '测试消息已发送' : (r.error || '发送失败'));
    toast(r.ok ? '测试消息已发送，请查看飞书私聊' : (r.error || r.message || '发送失败'));
  }catch(err){
    if(state) state.textContent = '发送失败：' + err.message;
    toast('发送失败：' + err.message);
  }finally{ if(btn) btn.disabled = false; }
}

async function loadSim(){
  try{ renderSim(await api('/api/sim')); }catch(err){ toast('读取模拟器失败：' + err.message); }
}
function renderSim(s){
  S.sim = s;
  const riskCls = s.risk === 'danger' ? 'red' : s.risk === 'warn' || s.risk === 'unknown' ? 'amber' : 'teal';
  document.getElementById('simStatus').innerHTML =
    '<span class="chip ' + riskCls + '">' + esc(s.risk_label) + '</span>' +
    '<span class="chip ' + (s.mode === 'away' ? 'blue' : '') + '">' + esc(s.mode_label) + '</span>';
  document.getElementById('simPreset').textContent = '预设：' + (s.preset?.label || '默认参数');
  document.getElementById('simReply').textContent = s.reply || '';
  document.getElementById('simState').innerHTML =
    '<div class="cell">灶台热度<b>' + esc(s.stove_hot) + '</b></div>' +
    '<div class="cell">人在灶台边<b>' + (s.person_present ? '是' : '否') + '</b></div>' +
    '<div class="cell">确认窗<b>' + (s.acked ? '有效' : '无') + '</b></div>' +
    '<div class="cell">逻辑时间<b>' + esc((s.time || '').slice(11)) + '</b></div>' +
    '<div class="cell" style="grid-column:1/-1">将触发动作<b>' + esc((s.actions || []).join(' → ') || '—') + '</b></div>' +
    '<div class="cell" style="grid-column:1/-1">生效阈值<b>在家 ' + esc(s.limits?.person_grace_sec) + 's · 离开厨房 ' + esc(s.limits?.away_return_grace_sec) + 's · 确认 ' + esc(s.limits?.ack_sec) + 's · 灶热 ' + esc(s.limits?.stove_hot_threshold) + '</b></div>';
  document.getElementById('simNote').textContent = s.note || '';
  document.getElementById('simLog').innerHTML = (s.history || []).slice().reverse().map(h =>
    '<div class="lrow"><b>' + esc((h.time || '').slice(11)) + ' · ' + esc(h.action) + '</b> ' + riskChip(h.risk) +
    ' <span>' + esc(h.reply) + '</span></div>'
  ).join('') || '<div class="empty">还没有操作</div>';
}
document.querySelectorAll('[data-sim]').forEach(b => b.addEventListener('click', async () => {
  const act = b.dataset.sim;
  if(act === 'reset'){ await simSend('reset', {}); return; }
  const payload = {};
  if(act === 'advance') payload.seconds = Number(b.dataset.seconds || 30);
  if(act === 'what_to_eat') payload.ingredients = document.getElementById('simIngredients').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
  await simSend(act, payload);
}));
async function simSend(action, payload){
  try{
    const s = await api('/api/sim/action', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(Object.assign({action}, payload || {}))});
    renderSim(s); if(action === 'reset') toast('模拟器已重置');
  }catch(err){ toast('模拟失败：' + err.message); }
}

/* ---------- 统一站：手机补拍（同一页面 / 同一鉴权 / 同一品牌） ---------- */
let photoChosen=null, photoPreviewUrl=null, photoPickSeq=0;
const PHOTO_MAX_EDGE=1600, PHOTO_COMPRESS_OVER=2500000, PHOTO_LIMIT=12000000;
function capEl(id){ return document.getElementById(id); }
function photoHeaders(){
  const h = {}; const t = token(); if(t) h['X-Console-Token'] = t; return h;
}
function photoFetch(path, opts){
  const ctl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
  const to = ctl ? setTimeout(() => { try{ ctl.abort(); }catch(e){} }, 6000) : null;
  const init = Object.assign({}, opts || {}, {headers: Object.assign({}, (opts && opts.headers) || {}, photoHeaders())});
  if(ctl) init.signal = ctl.signal;
  return fetch(apiUrl(path), init).catch(() => { throw new Error('连接中断，请稍后再试'); }).finally(() => { if(to) clearTimeout(to); });
}
function capShow(t,c){ const m=capEl('msg'); if(!m) return; m.textContent=t; m.className=c||''; }
function fmtSize(n){
  if(!n) return '';
  if(n<1024) return n+' B';
  if(n<1048576) return Math.round(n/1024)+' KB';
  return (n/1048576).toFixed(1)+' MB';
}
function fmtPhotoTime(ts){
  if(!ts) return '时间未知';
  const d = new Date(ts*1000); if(isNaN(d.getTime())) return '时间未知';
  const hm = ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2);
  if(d.toDateString()===new Date().toDateString()) return '今天 '+hm;
  return (d.getMonth()+1)+'月'+d.getDate()+'日 '+hm;
}
function photoCompress(file){
  return new Promise((resolve,reject) => {
    const img = new Image();
    img.onload = () => {
      try{
        const w = img.naturalWidth || img.width, h = img.naturalHeight || img.height;
        if(!w || !h){ reject(new Error('empty')); return; }
        const sc = Math.min(1, PHOTO_MAX_EDGE / Math.max(w,h));
        const cw = Math.max(1, Math.round(w*sc)), ch = Math.max(1, Math.round(h*sc));
        const cv = document.createElement('canvas'); cv.width = cw; cv.height = ch;
        const ctx = cv.getContext('2d'); if(!ctx){ reject(new Error('no ctx')); return; }
        ctx.fillStyle = '#fff'; ctx.fillRect(0,0,cw,ch);
        ctx.drawImage(img,0,0,cw,ch);
        cv.toBlob(blob => {
          if(!blob){ reject(new Error('no blob')); return; }
          const nm = String(file.name || 'photo').replace(/[.][^.]+$/,'') + '.jpg';
          resolve(new File([blob], nm, {type:'image/jpeg', lastModified:Date.now()}));
        }, 'image/jpeg', 0.82);
      }catch(e){ reject(e); }
    };
    img.onerror = () => reject(new Error('decode'));
    img.src = URL.createObjectURL(file);
  });
}
async function preparePhotoShot(f, seq){
  let use = f;
  try{
    if(f.size > PHOTO_COMPRESS_OVER){
      const small = await photoCompress(f);
      if(small && small.size < f.size && small.size <= PHOTO_LIMIT) use = small;
    }
  }catch(e){}
  if(seq !== photoPickSeq || !photoChosen) return;
  if(use !== f){
    photoChosen = use;
    if(photoPreviewUrl){ try{ URL.revokeObjectURL(photoPreviewUrl); }catch(e){} }
    photoPreviewUrl = URL.createObjectURL(use);
    capEl('prev').src = photoPreviewUrl;
    capEl('fname').textContent = use.name;
    capEl('fsize').textContent = '已优化 ' + fmtSize(use.size) + '（原 ' + fmtSize(f.size) + '）· 待上传';
  }
  if(use.size > PHOTO_LIMIT){
    capEl('b').disabled = true;
    capShow('这张照片超过 12MB，自动压缩未成功，请重拍或换小点的图','err'); return;
  }
  capEl('b').disabled = false;
  capShow(use !== f ? ('已压缩到 ' + fmtSize(use.size) + '，点「上传照片」') : '已选好照片，点「上传照片」','');
}
function setPhotoStep(n){
  ['s1','s2','s3'].forEach((id,i) => {
    const el = capEl(id); if(!el) return;
    el.className = (i+1 < n) ? 'done' : ((i+1 === n) ? 'on' : '');
  });
}
function pick(input){
  const f = input.files && input.files[0]; if(!f) return;
  const seq = ++photoPickSeq;
  photoChosen = f;
  if(photoPreviewUrl){ try{ URL.revokeObjectURL(photoPreviewUrl); }catch(e){} }
  photoPreviewUrl = URL.createObjectURL(f);
  capEl('prev').src = photoPreviewUrl;
  capEl('fname').textContent = f.name || '照片';
  capEl('fsize').textContent = (f.type || '图片') + ' · ' + fmtSize(f.size) + ' · 处理中…';
  capEl('prevWrap').style.display = 'flex';
  capEl('done').style.display = 'none';
  capEl('shot').style.display = 'none';
  capEl('b').style.display = 'block';
  capEl('b').disabled = true;
  capEl('b').textContent = '上传照片';
  setPhotoStep(2);
  capShow(f.size > PHOTO_COMPRESS_OVER ? '正在压缩大图，稍等…' : '正在检查照片…','');
  preparePhotoShot(f, seq);
}
function resetShot(){
  const inp = capEl('f'); try{ inp.value = ''; }catch(e){}
  photoPickSeq++; photoChosen = null;
  if(photoPreviewUrl){ try{ URL.revokeObjectURL(photoPreviewUrl); }catch(e){} photoPreviewUrl = null; }
  capEl('prevWrap').style.display = 'none';
  try{ capEl('prev').removeAttribute('src'); }catch(e){}
  capEl('shot').style.display = 'flex';
  capEl('b').style.display = 'block';
  capEl('b').disabled = true;
  capEl('b').textContent = '上传照片';
  capEl('done').style.display = 'none';
  setPhotoStep(1); capShow('','');
  const p = document.getElementById('pantryPanel'); if(p){ try{ p.scrollIntoView({block:'nearest'}); }catch(e){} }
}
function renderPending(rows){
  const wrap = capEl('waitWrap'), box = capEl('waitRows'); if(!wrap || !box) return;
  box.innerHTML = '';
  (rows || []).forEach(x => {
    if(!x || !(x.photo || x.name)) return;
    box.appendChild(makePhotoRow(x, '待收'));
  });
  wrap.style.display = box.children.length ? 'block' : 'none';
}
function makePhotoRow(x, status){
  const row = document.createElement('div'); row.className = 'hist-row';
  const shows = x.photo || '';
  if(shows){
    const img = document.createElement('img'); img.loading = 'lazy'; img.alt = status === '待收' ? '等灶灵收下的照片' : '已并入照片';
    img.src = apiUrl('/api/photo/photo/' + encodeURIComponent(shows));
    img.onclick = (function(src){ return function(){ openView(src); }; })(img.src);
    row.appendChild(img);
  }else{
    const ph = document.createElement('div'); ph.className = 'hist-ph'; ph.textContent = '无缩略图';
    row.appendChild(ph);
  }
  const body = document.createElement('div'); body.className = 'hist-body';
  const nm = String(x.name || x.photo || '照片').replace(/^[0-9a-f]{16}_/i,'');
  const name = document.createElement('div'); name.className = 'hist-name'; name.textContent = nm;
  body.appendChild(name);
  const meta = document.createElement('div'); meta.className = 'hist-meta';
  const when = document.createElement('span'); when.textContent = fmtPhotoTime(x.ts); meta.appendChild(when);
  if(x.bytes) { const sz = document.createElement('span'); sz.textContent = fmtSize(x.bytes); meta.appendChild(sz); }
  const pill = document.createElement('span'); pill.className = 'chip ' + (status === '待收' ? 'orange' : 'teal'); pill.textContent = status;
  meta.appendChild(pill); body.appendChild(meta);
  const actions = document.createElement('div'); actions.className = 'hist-actions';
  const actual = x.name || x.photo;
  const bd = document.createElement('button'); bd.type='button'; bd.className='btn sm ghost'; bd.textContent='详情';
  bd.onclick = () => showPhotoDetail(actual); actions.appendChild(bd);
  if(shows){
    const bv = document.createElement('button'); bv.type='button'; bv.className='btn sm ghost'; bv.textContent='大图';
    bv.onclick = () => openView(imgSrcFor(shows)); actions.appendChild(bv);
  }
  const br = document.createElement('button'); br.type='button'; br.className='btn sm danger'; br.textContent='删除';
  br.onclick = () => deletePhoto(actual); actions.appendChild(br);
  body.appendChild(actions);
  row.appendChild(body);
  return row;
}
function imgSrcFor(photo){ return apiUrl('/api/photo/photo/' + encodeURIComponent(photo)); }
function hidePhotoDetail(){
  S.photoDetail = null; const b = capEl('photoDetail'); if(b){ b.hidden = true; b.innerHTML = ''; }
}
function loadPhotoStatus(){
  photoFetch('/api/photo/status')
    .then(r => { if(!r.ok) throw new Error(r.status); return r.json(); })
    .then(j => {
      S.photoinbox = j;
      const waiting = Number((j.waiting !== undefined ? j.waiting : j.pending) || 0);
      const pending = waiting, merged = Number(j.merged || j.consumed || 0);
      const req = Number(j.upload_requests || 0), rec = Number(j.received || 0);
      const dup = Number(j.duplicates || 0), rej = Number(j.rejected || 0);
      const st = capEl('st'), ev = capEl('ev'), badge = capEl('stBadge');
      if(pending > 0){
        st.textContent = '已收到 ' + pending + ' 张，等灶灵点「收补图」';
        ev.textContent = '回到灶灵屏幕点「收补图」，我就把这些照片记进食材本。';
        badge.textContent = '待收 ' + pending + ' 张';
        renderPending(j.waiting_rows || []);
      }else if(merged > 0){
        st.textContent = '已记进食材本 ' + merged + ' 张';
        ev.textContent = '灶灵已经记下这些食材啦，下一顿缺什么再拍给我。';
        badge.textContent = '已同步';
        renderPending([]);
      }else{
        st.textContent = '食材本里还没有新照片';
        ev.textContent = '拍一张冰箱或橱柜里面的照片，传回来再回灶灵屏幕点「收补图」。';
        badge.textContent = '';
        renderPending([]);
      }
      if(rej > 0) ev.textContent += ' 有 ' + rej + ' 张没认出来，展开下面的技术计数看原因。';
      capEl('raw').textContent = '请求 ' + req + ' · 收到 ' + rec + ' · 重复 ' + dup + ' · 拒绝 ' + rej + ' · 合并 ' + merged;
    })
    .catch(() => {
      capEl('st').textContent = '暂时没读到状态，不影响你传照片';
      capEl('ev').textContent = '传好后回灶灵屏幕点「收补图」就行。';
      capEl('stBadge').textContent = '';
      renderPending([]);
    });
}
function openView(src){ capEl('viewerImg').src = src; capEl('viewer').style.display = 'flex'; }
function closeView(){ capEl('viewer').style.display = 'none'; try{ capEl('viewerImg').removeAttribute('src'); }catch(e){} }
function loadPhotoHistory(){
  photoFetch('/api/photo/history')
    .then(r => { if(!r.ok) throw new Error(r.status); return r.json(); })
    .then(j => {
      const h = capEl('hist'); h.innerHTML = '';
      const rows = Array.isArray(j.rows) ? j.rows : [];
      if(!rows.length){
        const p = document.createElement('p'); p.className = 'cap-empty';
        p.textContent = '食材本里还没有照片'; h.appendChild(p); return;
      }
      rows.forEach(x => h.appendChild(makePhotoRow(x, '已并入')));
    })
    .catch(() => {
      const h = capEl('hist'); h.innerHTML = '';
      const p = document.createElement('p'); p.className = 'cap-empty';
      p.textContent = '历史读取失败，不影响上传'; h.appendChild(p);
    });
}
async function showPhotoDetail(name){
  try{
    const d = await api('/api/photo/detail?name=' + encodeURIComponent(name));
    S.photoDetail = d.name || name;
    const box = capEl('photoDetail'); if(!box) return;
    box.hidden = false; box.innerHTML = '';
    const img = document.createElement('img'); img.alt = '照片详情大图';
    img.src = imgSrcFor(d.name || name); img.onclick = () => openView(img.src);
    box.appendChild(img);
    const info = document.createElement('div');
    info.innerHTML = '<b>' + esc(d.name || name) + '</b><br>状态：' + (d.merged ? '已并入食材本' : '待收（等灶灵点「收补图」）') +
      ' · 大小：' + esc(fmtSize(d.bytes || 0)) + '<br>时间：' + esc(fmtPhotoTime(d.ts)) +
      '<br>SHA-256：<code style="word-break:break-all">' + esc(d.sha256 || '') + '</code>';
    box.appendChild(info);
    const actions = document.createElement('div'); actions.className = 'photo-actions';
    const bv = document.createElement('button'); bv.type='button'; bv.className='btn sm primary'; bv.textContent='查看大图';
    bv.onclick = () => openView(img.src); actions.appendChild(bv);
    const bc = document.createElement('button'); bc.type='button'; bc.className='btn sm ghost'; bc.textContent='收起';
    bc.onclick = hidePhotoDetail; actions.appendChild(bc);
    const bd = document.createElement('button'); bd.type='button'; bd.className='btn sm danger'; bd.textContent='删除这张照片';
    bd.onclick = () => deletePhoto(d.name || name); actions.appendChild(bd);
    box.appendChild(actions);
    try{ box.scrollIntoView({block:'nearest'}); }catch(e){}
  }catch(err){ toast('照片详情读取失败：' + err.message); }
}
async function deletePhoto(name){
  try{
    await api('/api/photo/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name})});
    toast('已删除照片');
    if(S.photoDetail === name) hidePhotoDetail();
    loadPhotoStatus(); loadPhotoHistory();
  }catch(err){ toast('删除失败：' + err.message); }
}
async function up(){
  const inp = capEl('f');
  const f = photoChosen || (inp && inp.files && inp.files[0]);
  if(!f){ capShow('先选一张照片','err'); return; }
  if(f.size > PHOTO_LIMIT){
    capShow('照片太大（超过 12MB），自动压缩未成功，请换张小点的或重拍','err'); return;
  }
  photoChosen = f;
  const b = capEl('b'); b.disabled = true; b.textContent = '上传中…'; capShow('上传中…','');
  try{
    const buf = await f.arrayBuffer();
    const hdr = Object.assign({'Content-Type': f.type || 'application/octet-stream'}, photoHeaders());
    const r = await fetch(apiUrl('/api/photo/upload?name=' + encodeURIComponent(f.name || 'fridge.jpg')),
      {method:'POST', headers:hdr, body:buf});
    const j = await r.json();
    if(j.ok){
      capShow(j.duplicate ? '这张已经收到啦，回灶灵屏幕点「收补图」' : '上传成功，回灶灵屏幕点「收补图」','ok');
      setPhotoStep(3);
      capEl('done').style.display = 'block';
      capEl('shot').style.display = 'none';
      capEl('b').style.display = 'none';
      capEl('fsize').textContent = '已传好 · 回灶灵屏幕点「收补图」';
      loadPhotoStatus(); loadPhotoHistory();
    }else{
      capEl('b').style.display = 'block';
      capEl('b').textContent = '重新上传';
      capShow('上传失败：' + (j.message || '请再试一次'),'err');
    }
  }catch(e){
    capEl('b').style.display = 'block';
    capEl('b').textContent = '重新上传';
    capShow('上传没成功，请检查网络后再试','err');
  }finally{
    b.disabled = !(photoChosen || (inp && inp.files && inp.files[0]));
  }
}
function fallbackCopy(text){
  try{
    const ta = document.createElement('textarea'); ta.value = text;
    ta.style.position = 'fixed'; ta.style.opacity = '0'; document.body.appendChild(ta);
    ta.select(); document.execCommand('copy'); ta.remove();
  }catch(e){}
}
function copyCaptureLink(btn){
  const url = captureUrl();
  const done = () => {
    if(btn){ const old = btn.textContent; btn.textContent = '已复制'; setTimeout(() => { btn.textContent = old; }, 1600); }
    toast('手机补拍链接已复制');
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(url).then(done).catch(() => { fallbackCopy(url); done(); });
  }else{ fallbackCopy(url); done(); }
}
document.addEventListener('keydown', e => { if(e.key === 'Escape') closeView(); });

const _fav = document.getElementById('favicon');
const _logoImg = document.getElementById('brandLogo');
if(_fav && _logoImg) _fav.href = _logoImg.src;
const _capLink = document.getElementById('captureLink');
if(_capLink){ _capLink.textContent = captureUrl(); _capLink.href = captureUrl(); }
window.addEventListener('offline', () => { S.link.err = true; renderConnectionPill(); });
window.addEventListener('online', () => { refreshStatus(); });
setTab(initialTab(), {noUrl:true});
refreshStatus();
setInterval(refreshStatus, 2000);
setInterval(renderConnectionPill, 1000);
setInterval(() => { if(S.tab === 'dashboard') loadDashboard(); }, 12000);
setInterval(() => { if(S.tab === 'recipes'){ loadPhotoStatus(); loadPhotoHistory(); } }, 6000);
</script>
</body>
</html>
""".replace("__ZAOLING_LOGO_DATA_URI__", _logo_data_uri())

# ---------------------------------------------------------------------------
# 手机补拍独立页（/capture）——不在管理台里，只保留上传与照片记录；
# 与管理台共用同一品牌、同一套上传 UI 语言与同一 /api/photo/* 接口。
# ---------------------------------------------------------------------------
CAPTURE_PHONE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>灶灵 ZaoLing · 手机补拍</title>
<link rel="icon" id="favicon" type="image/png">
<style>
:root{
  --bg:#071c1b; --bg2:#0a2523; --panel:#0e302d; --panel2:#123a36;
  --line:#1d4d48; --line2:#28635c; --text:#eef8f5; --muted:#9cbcb6;
  --orange:#f29a4a; --orange2:#ffb56b; --teal:#35c2a8; --red:#ee5c64;
  --shadow:0 10px 30px rgba(0,0,0,.28); --radius:16px;
  --font:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans SC","Segoe UI",sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);font-family:var(--font);font-size:15px;line-height:1.5}
body{background:radial-gradient(900px 520px at 85% -10%,#123b37 0%,var(--bg) 58%) fixed}
button{font-family:inherit}
.wrap{max-width:600px;margin:0 auto;padding:16px 14px 44px}
.top{display:flex;gap:12px;align-items:center;justify-content:space-between;margin-bottom:14px}
.brand{display:flex;gap:12px;align-items:center;min-width:0}
.logo{width:50px;height:50px;display:flex;align-items:center;justify-content:center;flex:0 0 auto;filter:drop-shadow(0 6px 14px rgba(242,154,74,.24))}
.logo img{width:50px;height:50px;display:block;object-fit:contain}
.brand h1{font-size:20px;line-height:1.2;margin:0;letter-spacing:.3px}
.brand h1 span{font-size:12px;font-weight:600;color:var(--orange2);border:1px solid rgba(242,154,74,.42);padding:2px 7px;border-radius:99px;vertical-align:2px;margin-left:4px}
.brand p{margin:4px 0 0;color:var(--muted);font-size:12.5px}
.card{background:linear-gradient(160deg,rgba(18,58,54,.94),rgba(14,48,45,.94));border:1px solid var(--line);border-radius:var(--radius);padding:14px;box-shadow:var(--shadow)}
.phone-section{margin-top:16px}
.phone-section h3{font-size:13.5px;margin:0 0 8px;color:#dff4ef;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.phone-section h3 small{font-weight:500;color:var(--muted);font-size:11.5px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.spread{justify-content:space-between}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:40px;padding:9px 14px;border-radius:11px;border:1px solid var(--line2);background:var(--panel2);color:var(--text);font-weight:650;font-size:13.5px;cursor:pointer;text-decoration:none}
.btn.primary{background:linear-gradient(135deg,var(--orange),#dd772f);border-color:transparent;color:#0b2423}
.btn.ghost{background:transparent;color:var(--muted)}
.btn.danger{background:rgba(238,92,100,.13);border-color:rgba(238,92,100,.5);color:#ff9aa0}
.btn.sm{min-height:34px;padding:6px 10px;font-size:12.5px;border-radius:9px}
.btn:disabled{opacity:.42;cursor:not-allowed;filter:none}
.chip{display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:99px;background:rgba(53,194,168,.12);border:1px solid rgba(53,194,168,.3);font-size:11.5px;color:#9ee9db;white-space:nowrap}
.chip.orange{background:rgba(242,154,74,.13);border-color:rgba(242,154,74,.34);color:var(--orange2)}
.hd-row h2{font-size:16px;margin:0;display:flex;align-items:center;gap:7px;color:#dff4ef}
.hd-row h2 small{font-size:12px;color:var(--muted);font-weight:500}
.status-main{font-size:16px;font-weight:700;margin:6px 0 4px}
.status-sub{font-size:13px;color:var(--muted);margin:0}
.steps{display:flex;gap:8px;list-style:none;padding:0;margin:12px 0 0;font-size:12.5px;color:var(--muted)}
.steps li{flex:1;background:rgba(7,28,27,.5);border:1px solid var(--line);border-radius:11px;padding:8px 6px;text-align:center;line-height:1.35;min-height:46px;display:flex;align-items:center;justify-content:center;gap:5px}
.steps li b{display:inline-flex;align-items:center;justify-content:center;width:19px;height:19px;border-radius:50%;background:var(--line2);color:#fff;font-size:11px;flex:0 0 auto}
.steps li.on{background:rgba(242,154,74,.14);border-color:rgba(242,154,74,.55);color:#fff;font-weight:700}
.steps li.on b{background:var(--orange);color:#0b2423}
.steps li.done{background:rgba(53,194,168,.12);border-color:rgba(53,194,168,.42);color:#9ee9db}
.steps li.done b{background:var(--teal);color:#04211e}
.tip{font-size:12.5px;color:var(--muted);margin:9px 2px 0;line-height:1.55}
#f{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none}
.shot{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;width:100%;min-height:138px;border:2px dashed var(--line2);border-radius:14px;background:rgba(7,28,27,.45);color:var(--text);cursor:pointer;text-align:center;padding:16px;user-select:none;transition:.15s;margin-top:12px}
.shot:hover,.shot:active{border-color:var(--orange);background:rgba(242,154,74,.07)}
.shot svg{width:38px;height:38px;stroke:var(--orange2);fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.shot .t{font-size:18px;font-weight:750}
.shot .s{font-size:12.5px;color:var(--muted)}
#prevWrap{display:none;gap:12px;align-items:center;margin-top:12px;background:rgba(7,28,27,.55);border:1px solid var(--line);border-radius:12px;padding:9px}
#prev{width:88px;height:88px;object-fit:cover;border-radius:10px;background:#0a2523;flex:0 0 auto}
.fmeta{flex:1;min-width:0;font-size:12px;color:var(--muted);word-break:break-all}
.fmeta b{display:block;color:var(--text);font-size:13px;margin-bottom:2px}
.mini{background:var(--panel2);border:1px solid var(--line2);border-radius:10px;padding:8px 10px;font-size:12px;color:var(--text);min-height:44px;cursor:pointer}
.cap-upload{width:100%;min-height:54px;font-size:16px;margin-top:12px;border-radius:13px}
#msg{font-size:14px;margin-top:10px;min-height:22px;line-height:1.45;font-weight:600}
#msg.ok{color:#7fe8d6} #msg.err{color:#ff9aa0}
#done{display:none;margin-top:12px;background:rgba(53,194,168,.09);border:1px solid rgba(53,194,168,.42);border-radius:12px;padding:12px}
#done .hd{font-size:16px;font-weight:750;color:#9ee9db;margin-bottom:4px}
#done p{margin:0 0 10px;font-size:13px;color:var(--muted)}
#again{width:100%;min-height:46px;border:1px solid rgba(53,194,168,.45);background:rgba(14,48,45,.8);color:#dff4ef;border-radius:10px;font-size:14px;font-weight:650;cursor:pointer}
.wait-cap{font-size:12px;color:var(--muted);margin:0 0 7px}
#waitWrap{margin-top:12px}
#waitRows{display:flex;flex-direction:column;gap:8px;padding:2px 0}
#hist{display:flex;flex-direction:column;gap:8px}
.hist-row{display:flex;gap:10px;align-items:center;padding:8px;border-radius:12px;background:rgba(7,28,27,.5);border:1px solid var(--line)}
.hist-row img,.hist-ph{width:64px;height:64px;border-radius:9px;object-fit:cover;background:#0a2523;flex:0 0 auto}
.hist-row img{cursor:zoom-in}
.hist-ph{display:flex;align-items:center;justify-content:center;font-size:11px;color:var(--muted)}
.hist-body{min-width:0;flex:1}
.hist-name{font-size:13px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hist-meta{font-size:12px;color:var(--muted);margin-top:2px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.hist-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:5px}
.hist-actions .btn{min-height:34px;padding:4px 9px;font-size:12px}
.cap-empty{font-size:13px;color:var(--muted);margin:0;padding:10px 0;text-align:center}
.photo-detail{margin-top:10px;padding:10px;border:1px solid var(--line2);border-radius:11px;background:rgba(7,28,27,.55);font-size:12.5px;color:var(--muted);line-height:1.55;overflow-wrap:anywhere}
.photo-detail b{color:var(--text)}
.photo-detail img{max-width:100%;max-height:180px;border-radius:9px;display:block;margin-bottom:6px;cursor:zoom-in}
.photo-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:5px}
.photo-actions .btn{min-height:36px;padding:5px 9px}
#viewer{position:fixed;inset:0;background:rgba(3,12,11,.92);display:none;align-items:center;justify-content:center;padding:20px;z-index:50}
#viewer img{max-width:100%;max-height:80vh;border-radius:12px}
#viewer button{position:absolute;top:max(14px,env(safe-area-inset-top));right:14px;min-width:48px;min-height:48px;border:0;border-radius:50%;background:var(--orange);color:#0b2423;font-size:18px;font-weight:800;cursor:pointer}
details{margin-top:14px;font-size:12px;color:var(--muted)}
summary{cursor:pointer;min-height:36px;display:flex;align-items:center}
.toast{position:fixed;left:50%;bottom:22px;transform:translate(-50%,18px);background:#123a36;border:1px solid var(--orange);color:#fff;padding:11px 16px;border-radius:12px;font-size:13px;opacity:0;pointer-events:none;transition:.2s;z-index:20;max-width:90vw;box-shadow:var(--shadow)}
.toast.show{opacity:1;transform:translate(-50%,0)}
footer{margin-top:18px;color:#7fa29c;font-size:11.5px;line-height:1.6;text-align:center}
@media (max-width:420px){.wrap{padding:12px 10px 36px}.card{padding:12px}.steps{font-size:11.5px;gap:6px}.steps li{padding:7px 4px}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <div class="logo"><img id="brandLogo" src="__ZAOLING_LOGO_DATA_URI__" alt="灶灵 ZaoLing"></div>
      <div>
        <h1>灶灵 ZaoLing <span>手机补拍</span></h1>
        <p>拍冰箱 / 橱柜，传回灶灵记进食材本</p>
      </div>
    </div>
  </header>

  <main class="card phone-card" aria-label="拍照入本 · 手机补拍上传">
    <div class="hd-row">
      <h2>家里的食材本 <small id="stBadge"></small></h2>
      <p class="status-main" id="st">读取中…</p>
      <p class="status-sub" id="ev">正在读取上传状态…</p>
    </div>
    <ol class="steps" aria-label="补拍步骤">
      <li id="s1" class="on"><b>1</b>拍一张</li>
      <li id="s2"><b>2</b>传给灶灵</li>
      <li id="s3"><b>3</b>回屏收下</li>
    </ol>
    <p class="tip">拍冰箱或橱柜里面：开门拍整层，避开反光和手指。传好后回到灶灵屏幕点「收补图」，我就把照片记进今天的食材本。</p>
    <input id="f" type="file" accept="image/*" capture="environment" onchange="pick(this)">
    <label for="f" class="shot" id="shot">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8.5A2.5 2.5 0 0 1 5.5 6h2l1.2-1.6h6.6L16.5 6h2A2.5 2.5 0 0 1 21 8.5v8A2.5 2.5 0 0 1 18.5 19h-13A2.5 2.5 0 0 1 3 16.5z"/><circle cx="12" cy="12.5" r="3.3"/></svg>
      <span class="t" id="shotTitle">拍照 / 选择照片</span>
      <span class="s">拍冰箱 / 橱柜，传给灶灵</span>
    </label>
    <div id="prevWrap">
      <img id="prev" alt="待上传照片预览">
      <div class="fmeta"><b id="fname">照片</b><span id="fsize"></span></div>
      <button type="button" class="mini" onclick="resetShot()">重选</button>
    </div>
    <button id="b" class="btn primary cap-upload" onclick="up()" disabled>上传照片</button>
    <div id="msg" role="status" aria-live="polite"></div>
    <div id="done" role="status">
      <div class="hd">✓ 收到啦，谢谢你</div>
      <p>回到灶灵屏幕点「收补图」，我就把照片记进今天的食材本。</p>
      <button type="button" id="again" onclick="resetShot()">再选一张（冰箱 / 橱柜）</button>
    </div>
    <div id="waitWrap" style="display:none">
      <p class="wait-cap">这些已经收到啦，等灶灵点「收补图」就记进食材本（可看详情 / 删除）：</p>
      <div id="waitRows"></div>
    </div>
    <div id="photoDetail" class="photo-detail" hidden></div>
  </main>

  <section class="phone-section" aria-label="照片记录">
    <h3>已经记进食材本的照片 <small>最近 30 张 · 可查看详情 / 删除</small></h3>
    <div id="hist"><p class="cap-empty">加载中…</p></div>
    <details><summary>技术计数（排障用）</summary><div id="raw" style="margin-top:6px"></div></details>
  </section>
  <footer>灶灵 ZaoLing · 手机补拍独立页 · 与管理台同一套鉴权、品牌与上传界面</footer>
</div>
<div id="viewer" onclick="if(event.target===this)closeView()">
  <button type="button" aria-label="关闭大图" onclick="closeView()">✕</button>
  <img id="viewerImg" alt="照片大图">
</div>
<div id="toast" class="toast" role="status" aria-live="polite"></div>
<script>
const S = {photoinbox:null, photoDetail:null};
function token(){ return new URLSearchParams(location.search).get('token') || ''; }
function apiUrl(path){
  const u = new URL(path, location.origin);
  const t = token(); if(t) u.searchParams.set('token', t);
  return u.toString();
}
function esc(v){
  return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function toast(msg){
  const el = document.getElementById('toast'); el.textContent = msg; el.classList.add('show');
  clearTimeout(window.__toastT); window.__toastT = setTimeout(()=>el.classList.remove('show'), 2600);
}
let photoChosen=null, photoPreviewUrl=null, photoPickSeq=0;
const PHOTO_MAX_EDGE=1600, PHOTO_COMPRESS_OVER=2500000, PHOTO_LIMIT=12000000;
function capEl(id){ return document.getElementById(id); }
function photoHeaders(){
  const h = {}; const t = token(); if(t) h['X-Console-Token'] = t; return h;
}
function photoFetch(path, opts){
  const ctl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
  const to = ctl ? setTimeout(() => { try{ ctl.abort(); }catch(e){} }, 6000) : null;
  const init = Object.assign({}, opts || {}, {headers: Object.assign({}, (opts && opts.headers) || {}, photoHeaders())});
  if(ctl) init.signal = ctl.signal;
  return fetch(apiUrl(path), init).catch(() => { throw new Error('连接中断，请稍后再试'); }).finally(() => { if(to) clearTimeout(to); });
}
function capShow(t,c){ const m=capEl('msg'); if(!m) return; m.textContent=t; m.className=c||''; }
function fmtSize(n){
  if(!n) return '';
  if(n<1024) return n+' B';
  if(n<1048576) return Math.round(n/1024)+' KB';
  return (n/1048576).toFixed(1)+' MB';
}
function fmtPhotoTime(ts){
  if(!ts) return '时间未知';
  const d = new Date(ts*1000); if(isNaN(d.getTime())) return '时间未知';
  const hm = ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2);
  if(d.toDateString()===new Date().toDateString()) return '今天 '+hm;
  return (d.getMonth()+1)+'月'+d.getDate()+'日 '+hm;
}
function photoCompress(file){
  return new Promise((resolve,reject) => {
    const img = new Image();
    img.onload = () => {
      try{
        const w = img.naturalWidth || img.width, h = img.naturalHeight || img.height;
        if(!w || !h){ reject(new Error('empty')); return; }
        const sc = Math.min(1, PHOTO_MAX_EDGE / Math.max(w,h));
        const cw = Math.max(1, Math.round(w*sc)), ch = Math.max(1, Math.round(h*sc));
        const cv = document.createElement('canvas'); cv.width = cw; cv.height = ch;
        const ctx = cv.getContext('2d'); if(!ctx){ reject(new Error('no ctx')); return; }
        ctx.fillStyle = '#fff'; ctx.fillRect(0,0,cw,ch);
        ctx.drawImage(img,0,0,cw,ch);
        cv.toBlob(blob => {
          if(!blob){ reject(new Error('no blob')); return; }
          const nm = String(file.name || 'photo').replace(/[.][^.]+$/,'') + '.jpg';
          resolve(new File([blob], nm, {type:'image/jpeg', lastModified:Date.now()}));
        }, 'image/jpeg', 0.82);
      }catch(e){ reject(e); }
    };
    img.onerror = () => reject(new Error('decode'));
    img.src = URL.createObjectURL(file);
  });
}
async function preparePhotoShot(f, seq){
  let use = f;
  try{
    if(f.size > PHOTO_COMPRESS_OVER){
      const small = await photoCompress(f);
      if(small && small.size < f.size && small.size <= PHOTO_LIMIT) use = small;
    }
  }catch(e){}
  if(seq !== photoPickSeq || !photoChosen) return;
  if(use !== f){
    photoChosen = use;
    if(photoPreviewUrl){ try{ URL.revokeObjectURL(photoPreviewUrl); }catch(e){} }
    photoPreviewUrl = URL.createObjectURL(use);
    capEl('prev').src = photoPreviewUrl;
    capEl('fname').textContent = use.name;
    capEl('fsize').textContent = '已优化 ' + fmtSize(use.size) + '（原 ' + fmtSize(f.size) + '）· 待上传';
  }
  if(use.size > PHOTO_LIMIT){
    capEl('b').disabled = true;
    capShow('这张照片超过 12MB，自动压缩未成功，请重拍或换小点的图','err'); return;
  }
  capEl('b').disabled = false;
  capShow(use !== f ? ('已压缩到 ' + fmtSize(use.size) + '，点「上传照片」') : '已选好照片，点「上传照片」','');
}
function setPhotoStep(n){
  ['s1','s2','s3'].forEach((id,i) => {
    const el = capEl(id); if(!el) return;
    el.className = (i+1 < n) ? 'done' : ((i+1 === n) ? 'on' : '');
  });
}
function pick(input){
  const f = input.files && input.files[0]; if(!f) return;
  const seq = ++photoPickSeq;
  photoChosen = f;
  if(photoPreviewUrl){ try{ URL.revokeObjectURL(photoPreviewUrl); }catch(e){} }
  photoPreviewUrl = URL.createObjectURL(f);
  capEl('prev').src = photoPreviewUrl;
  capEl('fname').textContent = f.name || '照片';
  capEl('fsize').textContent = (f.type || '图片') + ' · ' + fmtSize(f.size) + ' · 处理中…';
  capEl('prevWrap').style.display = 'flex';
  capEl('done').style.display = 'none';
  capEl('shot').style.display = 'none';
  capEl('b').style.display = 'block';
  capEl('b').disabled = true;
  capEl('b').textContent = '上传照片';
  setPhotoStep(2);
  capShow(f.size > PHOTO_COMPRESS_OVER ? '正在压缩大图，稍等…' : '正在检查照片…','');
  preparePhotoShot(f, seq);
}
function resetShot(){
  const inp = capEl('f'); try{ inp.value = ''; }catch(e){}
  photoPickSeq++; photoChosen = null;
  if(photoPreviewUrl){ try{ URL.revokeObjectURL(photoPreviewUrl); }catch(e){} photoPreviewUrl = null; }
  capEl('prevWrap').style.display = 'none';
  try{ capEl('prev').removeAttribute('src'); }catch(e){}
  capEl('shot').style.display = 'flex';
  capEl('b').style.display = 'block';
  capEl('b').disabled = true;
  capEl('b').textContent = '上传照片';
  capEl('done').style.display = 'none';
  setPhotoStep(1); capShow('','');
  const p = document.querySelector('.phone-card'); if(p){ try{ p.scrollIntoView({block:'start'}); }catch(e){} }
}
function imgSrcFor(photo){ return apiUrl('/api/photo/photo/' + encodeURIComponent(photo)); }
function openView(src){ capEl('viewerImg').src = src; capEl('viewer').style.display = 'flex'; }
function closeView(){ capEl('viewer').style.display = 'none'; try{ capEl('viewerImg').removeAttribute('src'); }catch(e){} }
function hidePhotoDetail(){
  S.photoDetail = null; const b = capEl('photoDetail'); if(b){ b.hidden = true; b.innerHTML = ''; }
}
function renderPending(rows){
  const wrap = capEl('waitWrap'), box = capEl('waitRows'); if(!wrap || !box) return;
  box.innerHTML = '';
  (rows || []).forEach(x => {
    if(!x || !(x.photo || x.name)) return;
    box.appendChild(makePhotoRow(x, '待收'));
  });
  wrap.style.display = box.children.length ? 'block' : 'none';
}
function makePhotoRow(x, status){
  const row = document.createElement('div'); row.className = 'hist-row';
  const shows = x.photo || '';
  if(shows){
    const img = document.createElement('img'); img.loading = 'lazy'; img.alt = status === '待收' ? '等灶灵收下的照片' : '已并入照片';
    img.src = imgSrcFor(shows);
    img.onclick = (function(src){ return function(){ openView(src); }; })(img.src);
    row.appendChild(img);
  }else{
    const ph = document.createElement('div'); ph.className = 'hist-ph'; ph.textContent = '无缩略图';
    row.appendChild(ph);
  }
  const body = document.createElement('div'); body.className = 'hist-body';
  const nm = String(x.name || x.photo || '照片').replace(/^[0-9a-f]{16}_/i,'');
  const name = document.createElement('div'); name.className = 'hist-name'; name.textContent = nm;
  body.appendChild(name);
  const meta = document.createElement('div'); meta.className = 'hist-meta';
  const when = document.createElement('span'); when.textContent = fmtPhotoTime(x.ts); meta.appendChild(when);
  if(x.bytes) { const sz = document.createElement('span'); sz.textContent = fmtSize(x.bytes); meta.appendChild(sz); }
  const pill = document.createElement('span'); pill.className = 'chip ' + (status === '待收' ? 'orange' : ''); pill.textContent = status;
  meta.appendChild(pill); body.appendChild(meta);
  const actions = document.createElement('div'); actions.className = 'hist-actions';
  const actual = x.name || x.photo;
  const bd = document.createElement('button'); bd.type='button'; bd.className='btn sm ghost'; bd.textContent='详情';
  bd.onclick = () => showPhotoDetail(actual); actions.appendChild(bd);
  if(shows){
    const bv = document.createElement('button'); bv.type='button'; bv.className='btn sm ghost'; bv.textContent='大图';
    bv.onclick = () => openView(imgSrcFor(shows)); actions.appendChild(bv);
  }
  const br = document.createElement('button'); br.type='button'; br.className='btn sm danger'; br.textContent='删除';
  br.onclick = () => deletePhoto(actual); actions.appendChild(br);
  body.appendChild(actions);
  row.appendChild(body);
  return row;
}
function loadPhotoStatus(){
  photoFetch('/api/photo/status')
    .then(r => { if(!r.ok) throw new Error(r.status); return r.json(); })
    .then(j => {
      S.photoinbox = j;
      const waiting = Number((j.waiting !== undefined ? j.waiting : j.pending) || 0);
      const pending = waiting, merged = Number(j.merged || j.consumed || 0);
      const req = Number(j.upload_requests || 0), rec = Number(j.received || 0);
      const dup = Number(j.duplicates || 0), rej = Number(j.rejected || 0);
      const st = capEl('st'), ev = capEl('ev'), badge = capEl('stBadge');
      if(pending > 0){
        st.textContent = '已收到 ' + pending + ' 张，等灶灵点「收补图」';
        ev.textContent = '回到灶灵屏幕点「收补图」，我就把这些照片记进食材本。';
        badge.textContent = '待收 ' + pending + ' 张';
        renderPending(j.waiting_rows || []);
      }else if(merged > 0){
        st.textContent = '已记进食材本 ' + merged + ' 张';
        ev.textContent = '灶灵已经记下这些食材啦，下一顿缺什么再拍给我。';
        badge.textContent = '已同步';
        renderPending([]);
      }else{
        st.textContent = '食材本里还没有新照片';
        ev.textContent = '拍一张冰箱或橱柜里面的照片，传回来再回灶灵屏幕点「收补图」。';
        badge.textContent = '';
        renderPending([]);
      }
      if(rej > 0) ev.textContent += ' 有 ' + rej + ' 张没认出来，展开下面的技术计数看原因。';
      capEl('raw').textContent = '请求 ' + req + ' · 收到 ' + rec + ' · 重复 ' + dup + ' · 拒绝 ' + rej + ' · 合并 ' + merged;
    })
    .catch(() => {
      capEl('st').textContent = '暂时没读到状态，不影响你传照片';
      capEl('ev').textContent = '传好后回灶灵屏幕点「收补图」就行。';
      capEl('stBadge').textContent = '';
      renderPending([]);
    });
}
function loadPhotoHistory(){
  photoFetch('/api/photo/history')
    .then(r => { if(!r.ok) throw new Error(r.status); return r.json(); })
    .then(j => {
      const h = capEl('hist'); h.innerHTML = '';
      const rows = Array.isArray(j.rows) ? j.rows : [];
      if(!rows.length){
        const p = document.createElement('p'); p.className = 'cap-empty';
        p.textContent = '食材本里还没有照片'; h.appendChild(p); return;
      }
      rows.forEach(x => h.appendChild(makePhotoRow(x, '已并入')));
    })
    .catch(() => {
      const h = capEl('hist'); h.innerHTML = '';
      const p = document.createElement('p'); p.className = 'cap-empty';
      p.textContent = '历史读取失败，不影响上传'; h.appendChild(p);
    });
}
async function showPhotoDetail(name){
  try{
    const r = await photoFetch('/api/photo/detail?name=' + encodeURIComponent(name));
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || '请求没成功，请稍后再试');
    S.photoDetail = d.name || name;
    const box = capEl('photoDetail'); if(!box) return;
    box.hidden = false; box.innerHTML = '';
    const img = document.createElement('img'); img.alt = '照片详情大图';
    img.src = imgSrcFor(d.name || name); img.onclick = () => openView(img.src);
    box.appendChild(img);
    const info = document.createElement('div');
    info.innerHTML = '<b>' + esc(d.name || name) + '</b><br>状态：' + (d.merged ? '已并入食材本' : '待收（等灶灵点「收补图」）') +
      ' · 大小：' + esc(fmtSize(d.bytes || 0)) + '<br>时间：' + esc(fmtPhotoTime(d.ts)) +
      '<br>SHA-256：<code style="word-break:break-all">' + esc(d.sha256 || '') + '</code>';
    box.appendChild(info);
    const actions = document.createElement('div'); actions.className = 'photo-actions';
    const bv = document.createElement('button'); bv.type='button'; bv.className='btn sm primary'; bv.textContent='查看大图';
    bv.onclick = () => openView(img.src); actions.appendChild(bv);
    const bc = document.createElement('button'); bc.type='button'; bc.className='btn sm ghost'; bc.textContent='收起';
    bc.onclick = hidePhotoDetail; actions.appendChild(bc);
    const bd = document.createElement('button'); bd.type='button'; bd.className='btn sm danger'; bd.textContent='删除这张照片';
    bd.onclick = () => deletePhoto(d.name || name); actions.appendChild(bd);
    box.appendChild(actions);
    try{ box.scrollIntoView({block:'nearest'}); }catch(e){}
  }catch(err){ toast('照片详情读取失败：' + err.message); }
}
async function deletePhoto(name){
  try{
    const r = await photoFetch('/api/photo/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({name:name})});
    const j = await r.json();
    if(!r.ok) throw new Error(j.error || j.message || '请求没成功，请稍后再试');
    toast('已删除照片');
    if(S.photoDetail === name) hidePhotoDetail();
    loadPhotoStatus(); loadPhotoHistory();
  }catch(err){ toast('删除失败：' + err.message); }
}
async function up(){
  const inp = capEl('f');
  const f = photoChosen || (inp && inp.files && inp.files[0]);
  if(!f){ capShow('先选一张照片','err'); return; }
  if(f.size > PHOTO_LIMIT){
    capShow('照片太大（超过 12MB），自动压缩未成功，请换张小点的或重拍','err'); return;
  }
  photoChosen = f;
  const b = capEl('b'); b.disabled = true; b.textContent = '上传中…'; capShow('上传中…','');
  try{
    const buf = await f.arrayBuffer();
    const hdr = Object.assign({'Content-Type': f.type || 'application/octet-stream'}, photoHeaders());
    const r = await fetch(apiUrl('/api/photo/upload?name=' + encodeURIComponent(f.name || 'fridge.jpg')),
      {method:'POST', headers:hdr, body:buf});
    const j = await r.json();
    if(j.ok){
      capShow(j.duplicate ? '这张已经收到啦，回灶灵屏幕点「收补图」' : '上传成功，回灶灵屏幕点「收补图」','ok');
      setPhotoStep(3);
      capEl('done').style.display = 'block';
      capEl('shot').style.display = 'none';
      capEl('b').style.display = 'none';
      capEl('fsize').textContent = '已传好 · 回灶灵屏幕点「收补图」';
      loadPhotoStatus(); loadPhotoHistory();
    }else{
      capEl('b').style.display = 'block';
      capEl('b').textContent = '重新上传';
      capShow('上传失败：' + (j.message || '请再试一次'),'err');
    }
  }catch(e){
    capEl('b').style.display = 'block';
    capEl('b').textContent = '重新上传';
    capShow('上传没成功，请检查网络后再试','err');
  }finally{
    b.disabled = !(photoChosen || (inp && inp.files && inp.files[0]));
  }
}
document.addEventListener('keydown', e => { if(e.key === 'Escape') closeView(); });
const _fav = document.getElementById('favicon');
const _logoImg = document.getElementById('brandLogo');
if(_fav && _logoImg) _fav.href = _logoImg.src;
loadPhotoStatus();
loadPhotoHistory();
setInterval(loadPhotoStatus, 6000);
setInterval(loadPhotoHistory, 6000);
</script>
</body>
</html>
""".replace("__ZAOLING_LOGO_DATA_URI__", _logo_data_uri())


# ---------------------------------------------------------------------------
# HTTP server (stdlib only)
# ---------------------------------------------------------------------------
class ConsoleHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, app: ConsoleApp):
        self.app = app
        super().__init__(server_address, ConsoleHandler)


class ConsoleHandler(BaseHTTPRequestHandler):
    server_version = "ZaoLingConsole/2.0"

    @property
    def app(self) -> ConsoleApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # 静默/简洁：默认写到 stderr 即可
        sys.stderr.write("[console] " + (fmt % args) + "\n")

    # ---- helpers ----
    def _send(self, code: int, body: bytes, ctype: str, extra_headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, data, "application/json; charset=utf-8")

    def _err(self, code: int, msg: str):
        self._json(code, {"ok": False, "error": msg})

    def _authorized(self) -> bool:
        if self.app.authorize(self.path, self.headers):
            return True
        page_paths = ("/", "/index.html", "/capture", "/capture/")
        if self.command == "GET" and urllib.parse.urlsplit(self.path).path in page_paths:
            body = ("<!DOCTYPE html><meta charset=utf-8><title>灶灵 ZaoLing 管理台</title>"
                    "<body style='font-family:sans-serif;padding:24px;background:#071c1b;color:#eef8f5'>"
                    "<h2>需要访问令牌</h2><p>这是灶灵 ZaoLing 管理台（管理台与手机补拍共用一个令牌）。"
                    "请在地址后加 <code style='color:#ffb56b'>?token=你的令牌</code> 重新打开。</p>"
                    "</body>").encode("utf-8")
            self._send(401, body, "text/html; charset=utf-8")
        else:
            self._err(401, "需要访问令牌：请在 URL 加 ?token=... 或带 X-Console-Token")
        return False

    def _read_json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("请求体不是合法 JSON")
        if not isinstance(obj, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return obj

    def _photo_status(self) -> dict:
        return dict(self.app.photo_inbox.status())

    def _serve_photo(self, raw_name: str):
        """只读补拍缩略图/原图：basename 穿越防护 + 仅允许已支持的图片后缀。"""
        from kitchen.photo_inbox import VALID_SUFFIX
        name = os.path.basename(urllib.parse.unquote(raw_name).replace("\\", "/"))
        inbox = self.app.photo_inbox
        f = inbox.inbox_dir / name
        if (not name or name in (".", "..") or not f.is_file()
                or f.suffix.lower() not in VALID_SUFFIX):
            self._err(404, "照片不存在")
            return
        raw = f.read_bytes()
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._send(200, raw, ctype)

    def _serve_audit_photo(self, raw_name: str):
        """只读审计证据截图：basename 穿越防护 + 仅允许图片后缀。"""
        from kitchen.audit_log import VALID_PHOTO_SUFFIX
        name = os.path.basename(urllib.parse.unquote(raw_name).replace("\\", "/"))
        f = self.app.audit_path().parent / "audit_photos" / name
        if (not name or name in (".", "..") or not f.is_file()
                or f.suffix.lower() not in VALID_PHOTO_SUFFIX):
            self._err(404, "证据截图不存在")
            return
        raw = f.read_bytes()
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._send(200, raw, ctype)

    def _handle_photo_upload(self):
        """统一站手机补拍上传：raw body POST 到 /api/photo/upload?name=...（兼容 /upload）。"""
        from kitchen.photo_inbox import REASON_ZH
        split = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(split.query)
        name = (q.get("name") or [self.headers.get("X-File-Name", "upload.jpg")])[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._json(400, {"ok": False, "reason": "bad_request"})
            return
        if length <= 0:
            self._json(400, {"ok": False, "reason": "empty",
                             "message": REASON_ZH.get("empty", "空数据")})
            return
        inbox = self.app.photo_inbox
        if length > inbox.max_bytes:
            # 先把大包读完再回 413，避免客户端还在写 → broken pipe 看不到提示
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._json(413, {"ok": False, "reason": "too_large",
                             "message": REASON_ZH.get("too_large", "图片过大")})
            return
        data = self.rfile.read(length)
        result = inbox.receive(data, name)
        self._json(200 if result.get("ok") else 400, result)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._authorized():
            return
        split = urllib.parse.urlsplit(self.path)
        path = split.path
        q = urllib.parse.parse_qs(split.query)
        first = lambda k: (q.get(k) or [""])[0]
        try:
            if path in ("/capture", "/capture/"):
                self._send(200, CAPTURE_PHONE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path in ("/", "/index.html"):
                self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/photo/status":
                self._json(200, {"ok": True, **self._photo_status()})
            elif path == "/api/photo/history":
                self._json(200, {"ok": True, "rows": self.app.photo_inbox.history()})
            elif path == "/api/photo/detail":
                det = self.app.photo_inbox.detail(first("name"))
                if det is None:
                    self._err(404, "照片不存在")
                else:
                    self._json(200, {"ok": True, **det})
            elif path == "/api/photo/health":
                st = self._photo_status()
                self._json(200, {"ok": True, **self.app.photo_inbox.stats(),
                                 "waiting": st.get("waiting", 0),
                                 "merged": st.get("merged", 0)})
            elif path.startswith("/api/photo/photo/"):
                self._serve_photo(path[len("/api/photo/photo/"):])
            elif path == "/api/dashboard":
                payload = self.app.dashboard()
                self._json(200, payload)
            elif path == "/api/audit":
                def _int_arg(key, default):
                    try:
                        return int(first(key) or default)
                    except (TypeError, ValueError):
                        return default
                only_photo = str(first("only_photo") or "").lower() in ("1", "true", "yes", "on")
                force_verify = str(first("verify") or "").lower() in ("1", "true", "yes", "on")
                payload = self.app.review_payload(
                    kind=first("kind") or "all",
                    review=first("review") or "all",
                    only_photo=only_photo,
                    limit=_int_arg("limit", 24),
                    offset=_int_arg("offset", 0),
                    force_verify=force_verify,
                )
                self._json(200, payload)
            elif path.startswith("/api/audit/photo/"):
                self._serve_audit_photo(path[len("/api/audit/photo/"):])
            elif path == "/api/status":
                now = _now(self.app.now_fn)
                self._json(200, {
                    "ok": True,
                    "now": now,
                    "now_time": _fmt_time(now),
                    "device": self.app._device_status(now),
                })
            elif path == "/api/presets":
                self._json(200, self.app.presets_payload())
            elif path == "/api/recipes":
                self._json(200, self.app.recipes_payload(first("q")))
            elif path == "/api/recipes/detail":
                det = self.app.recipe_detail(first("name"))
                if det is None:
                    self._err(404, "菜谱不存在")
                else:
                    self._json(200, {"ok": True, **det})
            elif path == "/api/pantry":
                self._json(200, self.app.pantry_payload())
            elif path == "/api/notify":
                self._json(200, self.app.notify_payload())
            elif path == "/api/sim":
                self._json(200, self.app.sim_query())
            elif path == "/api/report/daily.md":
                body = self.app.daily_report_markdown().encode("utf-8")
                day = _day_bounds(_now(self.app.now_fn))[2].replace("-", "")
                self._send(200, body, "text/markdown; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="zaoling_daily_{day}.md"'})
            elif path == "/api/export.csv":
                body = self.app.export_csv_text().encode("utf-8")
                day = _day_bounds(_now(self.app.now_fn))[2].replace("-", "")
                self._send(200, body, "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="zaoling_review_{day}.csv"'})
            elif path == "/api/export.html":
                raw_limit = first("limit")
                try:
                    limit = int(raw_limit) if raw_limit else 50
                except (TypeError, ValueError):
                    limit = 50
                # 默认只内嵌最近 50 条（约 4MB）；旧实现默认 0=全部 2000+
                # 条照片，单次响应可达数百 MB，板端内存吃紧时直接 502/卡死。
                # 上限收到 200，既够完整复盘又不至于把 447MB 板端拖垮。
                limit = max(1, min(200, limit))
                force_verify = str(first("verify") or "").lower() in ("1", "true", "yes", "on")
                body = self.app.export_html_text(
                    limit=limit, force_verify=force_verify).encode("utf-8")
                day = _day_bounds(_now(self.app.now_fn))[2].replace("-", "")
                self._send(200, body, "text/html; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="zaoling_review_{day}.html"'})
            elif path == "/favicon.ico":
                logo = _logo_bytes()
                if logo:
                    self._send(200, logo, "image/png")
                else:
                    self._send(204, b"", "image/x-icon")
            else:
                self._err(404, "未找到")
        except Exception as e:  # noqa: BLE001 — 不让单个坏请求打崩管理台
            print(f"[console] GET {path} 失败：{type(e).__name__}: {e}", file=sys.stderr)
            self._err(500, "服务暂时出了点问题，请稍后再试")

    def do_POST(self):
        if not self._authorized():
            return
        split = urllib.parse.urlsplit(self.path)
        path = split.path
        try:
            if path in ("/api/photo/upload", "/upload"):
                self._handle_photo_upload()
                return
            body = self._read_json_body()
            if path == "/api/presets/preview":
                pid = str(body.get("preset") or "")
                try:
                    out = self.app.preview_preset(pid)
                except KeyError as e:
                    self._err(400, _safe_error_message(e, "找不到这个预设，请重新选择")); return
                self._json(200, out)
            elif path == "/api/presets/apply":
                pid = str(body.get("preset") or "")
                try:
                    out = self.app.apply_preset(pid)
                except KeyError as e:
                    self._err(400, _safe_error_message(e, "找不到这个预设，请重新选择")); return
                self._json(200, out)
            elif path == "/api/presets/restore":
                try:
                    out = self.app.restore_preset()
                except FileNotFoundError as e:
                    self._err(409, _safe_error_message(e, "没有可恢复的预设，请重新选择")); return
                self._json(200, out)
            elif path == "/api/hardware/settings":
                try:
                    out = self.app.save_hardware_settings(body)
                except (ValueError, KeyError) as e:
                    self._err(400, _safe_error_message(e, "参数没通过校验，请检查后再试")); return
                self._json(200, out)
            elif path == "/api/sim/action":
                action = str(body.get("action") or "")
                payload = {k: v for k, v in body.items() if k != "action"}
                try:
                    out = self.app.sim_action(action, payload)
                except KeyError as e:
                    self._err(400, _safe_error_message(e, "这个场景动作暂不支持")); return
                self._json(200, dict(out, ok=True))
            elif path == "/api/sim/reset":
                self._json(200, dict(self.app.sim_reset(), ok=True))
            elif path == "/api/review/mark":
                out = self.app.review_mark(str(body.get("hash") or ""),
                                           str(body.get("status") or ""),
                                           str(body.get("note") or ""))
                code = int(out.pop("_code", 200 if out.get("ok") else 400))
                self._json(code, out)
            elif path == "/api/notify/test":
                out = self.app.notify_test(str(body.get("channel") or ""))
                code = 200 if out.get("ok") else (400 if out.get("error") else 502)
                self._json(code, out)
            elif path == "/api/photo/delete":
                name = str(body.get("name") or "")
                out = self.app.photo_inbox.delete(name)
                self._json(200 if out.get("ok") else 404, out)
            elif path == "/api/pantry/items":
                names = body.get("names") if "names" in body else body.get("name")
                out = self.app.pantry_add(names, source=str(body.get("source") or "manual"),
                                          note=str(body.get("note") or ""))
                self._json(200 if out.get("ok") else 400, out)
            elif path == "/api/pantry/remove":
                out = self.app.pantry_remove(str(body.get("name") or ""))
                self._json(200 if out.get("ok") else 404, out)
            elif path == "/api/pantry/update":
                note = body.get("note") if "note" in body else None
                out = self.app.pantry_update(str(body.get("name") or ""),
                                             note=None if note is None else str(note))
                self._json(200 if out.get("ok") else 404, out)
            else:
                self._err(404, "未找到")
        except ValueError as e:
            self._err(400, _safe_error_message(e, "请求没成功，请检查后再试"))
        except Exception as e:  # noqa: BLE001
            print(f"[console] POST {path} 失败：{type(e).__name__}: {e}", file=sys.stderr)
            self._err(500, "服务暂时出了点问题，请稍后再试")


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *,
                data_dir: str | Path = "data",
                recipes_path: str | Path | None = None,
                now_fn=None, token: str = "", photo_inbox=None) -> ConsoleHTTPServer:
    app = ConsoleApp(data_dir, recipes_path=recipes_path, now_fn=now_fn, token=token,
                     photo_inbox=photo_inbox)
    return ConsoleHTTPServer((host, int(port)), app)


def lan_ip() -> str:
    """尽力获取本机局域网 IP（不真的发包；失败回退 127.0.0.1）。"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"