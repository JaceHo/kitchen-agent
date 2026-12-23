#!/usr/bin/env python3
"""按需视觉步骤/风险验证（selective verifier，适配边缘 VLM ~8.5s/帧）。

原则（参考程序性任务 Agent 的 selective verifier + 状态机）：
- 不在主循环持续跑 VLM；只在步骤切换 / 用户说完成 / 风险状态变化时触发；
- 单飞 + 冷却 + 同键去重：重复请求返回 skipped，不排队堆调用；
- 无帧 / 坏帧 / 模型失败 / 非 JSON 输出一律如实返回 unknown/skipped/error，
  绝不编造“已确认”；
- 结果只做步骤提示与风险复核的日常参考，不替代现场人工判断。
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import cooking
from . import settings

DEFAULT_API = "http://127.0.0.1:8081/v1/chat/completions"
DEFAULT_MODEL = "MiniCPM-V-4_7-1B-Q4_K_M.gguf"
VERIFY_VERSION = 1

STEP_PROMPT = """你是厨房边缘设备上的步骤核对器。只根据这张当前画面，核对正在做的菜是否与当前菜谱步骤一致。
菜名：{dish}
当前步骤：第 {step_idx}/{step_total} 步
步骤内容：{step_text}

只输出一个 JSON 对象，不要多余解释：
{{"matches":"yes|no|unknown","confidence":"高|中|低","observation":"画面里实际看到什么（<=40字）","hint":"若不符给一句纠正建议；不确定留空"}}
要求：看不清或画面里没有相关食材/动作时 matches=unknown，不要猜。"""

RISK_PROMPT = """你是厨房灶台安全复核器。巡检风险状态刚发生变化：
变化前：{risk_before}
变化后：{risk_after}
请只根据当前画面复核可见的灶火/锅具/水/人在场等明显风险，不要猜看不到的东西。

只输出一个 JSON 对象，不要多余解释：
{{"risk":"safe|warn|danger|unknown","confidence":"高|中|低","evidence":"画面里实际看到的证据（<=40字）","summary":"一句复核结论"}}
要求：看不清就 risk=unknown；不要做医疗或消防法律判断。"""

_ALLOWED_TRIGGERS = frozenset({"step_change", "user_done", "risk_change"})
_HIGH = {"高", "high", "h", "0.9", "1"}
_MID = {"中", "medium", "mid", "m", "0.6"}
_LOW = {"低", "low", "l", "0.3"}


def _norm_confidence(value) -> str:
    if isinstance(value, (int, float)):
        try:
            v = float(value)
            if v >= 0.75:
                return "高"
            if v >= 0.45:
                return "中"
            return "低"
        except Exception:  # noqa: BLE001
            return "未知"
    s = str(value or "").strip().lower()
    if s in _HIGH:
        return "高"
    if s in _MID:
        return "中"
    if s in _LOW:
        return "低"
    return "未知"


def _norm_match(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    s = str(value or "").strip().lower()
    if s in ("yes", "y", "true", "1", "符合", "是", "对", "一致", "ok", "match"):
        return "yes"
    if s in ("no", "n", "false", "0", "不符合", "不符", "否", "不对", "不一致", "mismatch"):
        return "no"
    return "unknown"


def _norm_risk(value) -> str:
    s = str(value or "").strip().lower()
    if s in ("safe", "ok", "normal", "安全", "正常", "无风险"):
        return "safe"
    if s in ("warn", "warning", "warning_low", "注意", "警告", "低风险", "中风险"):
        return "warn"
    if s in ("danger", "high", "critical", "危险", "高风险", "严重"):
        return "danger"
    return "unknown"


def _parse_vision_json(text: str) -> dict | None:
    """兼容小模型输出：先走 cooking.parse_json_loose，再取最后一个 JSON 对象。"""
    if not str(text or "").strip():
        return None
    try:
        obj = cooking.parse_json_loose(text)
    except Exception:  # noqa: BLE001
        obj = None
    if isinstance(obj, dict):
        # 若模型复述 schema 后给答案，parse_json_loose 可能取到第一个对象；
        # 这里再扫描所有对象，优先最后一个包含答案键的对象。
        try:
            from .vision import _json_objects
            cands = _json_objects(str(text))
            wanted = ("matches", "risk", "observation", "evidence", "hint")
            picked = [o for o in cands if any(k in o for k in wanted)]
            if picked:
                return picked[-1]
        except Exception:  # noqa: BLE001
            pass
        return obj
    return None


def _ask_vision_json(path: str, prompt: str, *, api: str | None = None,
                     model: str | None = None, max_tokens: int = 400,
                     temperature: float = 0.1, timeout: int = 60) -> str:
    """调用本地/局域网 VLM；失败返回空串（由上层转 unknown/error）。"""
    api_url = api or settings.model_endpoint(DEFAULT_API)
    mdl = model or settings.get("model.model", DEFAULT_MODEL)
    try:
        return cooking._ask_vision(path, prompt, api_url, mdl, max_tokens,
                                   temperature, timeout)
    except Exception:  # noqa: BLE001
        return ""


def verify_step(frame_path: str | None, *, dish: str = "", step_idx: int = 0,
                step_total: int = 0, step_text: str = "",
                trigger: str = "step_change", api: str | None = None,
                model: str | None = None, timeout: int = 60) -> dict:
    """单次按需步骤验证（函数级，方便 board_run 直接注入）。

    始终返回结构化结果；缺帧/失败不抛异常。
    """
    now = time.time()
    base = {
        "version": VERIFY_VERSION, "kind": "step_verify",
        "trigger": str(trigger or ""), "dish": str(dish or ""),
        "step_idx": int(step_idx or 0), "step_total": int(step_total or 0),
        "step_text": str(step_text or "")[:240], "ts": now,
    }
    if trigger not in ("step_change", "user_done"):
        return {**base, "checked": False, "status": "skipped",
                "reason": "trigger_not_allowed", "matches": "unknown",
                "confidence": "未知", "observation": "", "hint": ""}
    if not frame_path or not Path(str(frame_path)).is_file():
        return {**base, "checked": False, "status": "skipped",
                "reason": "no_frame", "matches": "unknown",
                "confidence": "未知", "observation": "", "hint": ""}
    prompt = STEP_PROMPT.format(
        dish=dish or "当前菜", step_idx=step_idx, step_total=step_total,
        step_text=step_text or "（无步骤文本）")
    t0 = time.time()
    text = _ask_vision_json(str(frame_path), prompt, api=api, model=model,
                            max_tokens=400, temperature=0.1, timeout=timeout)
    latency_ms = int((time.time() - t0) * 1000)
    if not text:
        return {**base, "checked": False, "status": "error",
                "reason": "vision_failed", "matches": "unknown",
                "confidence": "未知", "observation": "",
                "hint": "画面核对失败，以当前步骤文字为准", "latency_ms": latency_ms}
    data = _parse_vision_json(text)
    if not isinstance(data, dict) or "matches" not in data:
        return {**base, "checked": False, "status": "error",
                "reason": "bad_json", "matches": "unknown",
                "confidence": "未知", "observation": str(text)[:120],
                "hint": "", "latency_ms": latency_ms}
    return {
        **base, "checked": True, "status": "checked", "reason": "",
        "matches": _norm_match(data.get("matches")),
        "confidence": _norm_confidence(data.get("confidence")),
        "observation": str(data.get("observation") or "")[:160],
        "hint": str(data.get("hint") or "")[:160],
        "latency_ms": latency_ms,
        "raw_excerpt": str(text)[:160],
    }


def verify_risk(frame_path: str | None, *, risk_before: str = "",
                risk_after: str = "unknown", trigger: str = "risk_change",
                api: str | None = None, model: str | None = None,
                timeout: int = 60) -> dict:
    """风险状态变化时的单次画面复核；不改变巡检状态机，只给证据/提示。"""
    now = time.time()
    after = _norm_risk(risk_after)
    base = {
        "version": VERIFY_VERSION, "kind": "risk_verify",
        "trigger": str(trigger or ""), "risk_before": str(risk_before or ""),
        "risk_after": after, "ts": now,
    }
    if trigger != "risk_change":
        return {**base, "checked": False, "status": "skipped",
                "reason": "trigger_not_allowed", "risk": "unknown",
                "matches": "unknown", "confidence": "未知",
                "evidence": "", "summary": ""}
    if not frame_path or not Path(str(frame_path)).is_file():
        return {**base, "checked": False, "status": "skipped",
                "reason": "no_frame", "risk": "unknown",
                "matches": "unknown", "confidence": "未知",
                "evidence": "", "summary": ""}
    prompt = RISK_PROMPT.format(risk_before=risk_before or "unknown",
                                risk_after=after)
    t0 = time.time()
    text = _ask_vision_json(str(frame_path), prompt, api=api, model=model,
                            max_tokens=400, temperature=0.1, timeout=timeout)
    latency_ms = int((time.time() - t0) * 1000)
    if not text:
        return {**base, "checked": False, "status": "error",
                "reason": "vision_failed", "risk": "unknown",
                "matches": "unknown", "confidence": "未知",
                "evidence": "", "summary": "画面复核失败", "latency_ms": latency_ms}
    data = _parse_vision_json(text)
    if not isinstance(data, dict) or "risk" not in data:
        return {**base, "checked": False, "status": "error",
                "reason": "bad_json", "risk": "unknown",
                "matches": "unknown", "confidence": "未知",
                "evidence": "", "summary": "复核结果无法解析",
                "latency_ms": latency_ms}
    observed = _norm_risk(data.get("risk"))
    return {
        **base, "checked": True, "status": "checked", "reason": "",
        "risk": observed, "matches": observed,
        "consistent": observed == after,
        "confidence": _norm_confidence(data.get("confidence")),
        "evidence": str(data.get("evidence") or "")[:160],
        "summary": str(data.get("summary") or "")[:160],
        "latency_ms": latency_ms,
        "raw_excerpt": str(text)[:160],
    }


class SelectiveVisualVerifier:
    """带节流/单飞去重的按需验证器（可注入 call_fn / risk_call_fn 做 dev 测试）。"""

    def __init__(self, *, call_fn=None, risk_call_fn=None,
                 api: str | None = None, model: str | None = None,
                 min_interval: float = 45.0, timeout: int = 60,
                 now_fn=None):
        self.call_fn = call_fn
        self.risk_call_fn = risk_call_fn
        self.api = api
        self.model = model
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self.timeout = int(timeout or 60)
        self._now = now_fn if callable(now_fn) else time.time
        self._last_ts = -1e9
        self._last_key = ""
        self._busy = False
        self.stats = {"calls": 0, "skipped": 0, "errors": 0, "last_reason": ""}
        self.last_result: dict | None = None
        self.history: list[dict] = []

    def now(self) -> float:
        try:
            return float(self._now())
        except Exception:  # noqa: BLE001
            return time.time()

    def _skip(self, base: dict, reason: str) -> dict:
        out = {**base, "checked": False, "status": "skipped",
               "reason": reason, "matches": "unknown",
               "confidence": "未知"}
        self.stats["skipped"] += 1
        self.stats["last_reason"] = reason
        self.last_result = out
        return out

    def _throttle(self, key: str) -> str:
        if self._busy:
            return "busy"
        now = self.now()
        if self.min_interval > 0 and now - self._last_ts < self.min_interval:
            return "cooldown"
        if key and key == self._last_key and not (
                self.min_interval <= 0 or now - self._last_ts >= self.min_interval):
            return "duplicate"
        return ""

    def _remember(self, out: dict, key: str, t0: float) -> dict:
        out.setdefault("latency_ms", int((self.now() - t0) * 1000))
        self._last_ts = self.now()
        self._last_key = key
        self.stats["calls"] += 1
        if out.get("status") == "error":
            self.stats["errors"] += 1
        self.last_result = out
        self.history.append({k: out.get(k) for k in
                             ("kind", "trigger", "status", "matches", "risk",
                              "confidence", "reason", "ts", "latency_ms")})
        if len(self.history) > 30:
            self.history = self.history[-30:]
        return out

    def verify_step(self, frame_path: str | None, *, dish: str = "",
                    step_idx: int = 0, step_total: int = 0,
                    step_text: str = "", trigger: str = "step_change") -> dict:
        now = self.now()
        base = {
            "version": VERIFY_VERSION, "kind": "step_verify",
            "trigger": str(trigger or ""), "dish": str(dish or ""),
            "step_idx": int(step_idx or 0), "step_total": int(step_total or 0),
            "step_text": str(step_text or "")[:240], "ts": now,
        }
        if trigger not in ("step_change", "user_done"):
            return self._skip(base, "trigger_not_allowed")
        if not frame_path or not Path(str(frame_path)).is_file():
            return self._skip(base, "no_frame")
        key = f"step:{dish}:{int(step_idx or 0)}:{str(step_text or '')[:80]}"
        why = self._throttle(key)
        if why:
            return self._skip(base, why)
        t0 = self.now()
        payload = {"kind": "step_verify", "trigger": trigger, "dish": dish,
                   "step_idx": int(step_idx or 0),
                   "step_total": int(step_total or 0),
                   "step_text": str(step_text or ""), "frame": str(frame_path)}
        self._busy = True
        try:
            if callable(self.call_fn):
                raw = self.call_fn(str(frame_path), payload)
                if isinstance(raw, dict):
                    out = self._normalize_step_result(raw, base)
                else:
                    out = {**base, "checked": False, "status": "error",
                           "reason": "bad_verifier_result", "matches": "unknown",
                           "confidence": "未知", "observation": "", "hint": ""}
            else:
                out = verify_step(str(frame_path), dish=dish, step_idx=step_idx,
                                  step_total=step_total, step_text=step_text,
                                  trigger=trigger, api=self.api,
                                  model=self.model, timeout=self.timeout)
        except Exception as e:  # noqa: BLE001
            out = {**base, "checked": False, "status": "error",
                   "reason": "verifier_exception", "error":
                   f"{type(e).__name__}: {e}"[:160],
                   "matches": "unknown", "confidence": "未知",
                   "observation": "", "hint": ""}
        finally:
            self._busy = False
        return self._remember(out, key, t0)

    @staticmethod
    def _normalize_step_result(raw: dict, base: dict) -> dict:
        if raw.get("checked") is False or raw.get("status") in ("skipped", "error"):
            out = {**base, **raw}
            out.setdefault("matches", "unknown")
            out.setdefault("confidence", "未知")
            return out
        return {
            **base, **{k: raw.get(k) for k in ("raw_excerpt", "error") if k in raw},
            "checked": True, "status": "checked", "reason": "",
            "matches": _norm_match(raw.get("matches")),
            "confidence": _norm_confidence(raw.get("confidence")),
            "observation": str(raw.get("observation") or "")[:160],
            "hint": str(raw.get("hint") or "")[:160],
        }

    def verify_risk(self, frame_path: str | None, *, risk_before: str = "",
                    risk_after: str = "unknown",
                    trigger: str = "risk_change") -> dict:
        now = self.now()
        after = _norm_risk(risk_after)
        base = {
            "version": VERIFY_VERSION, "kind": "risk_verify",
            "trigger": str(trigger or ""), "risk_before": str(risk_before or ""),
            "risk_after": after, "ts": now,
        }
        if trigger != "risk_change":
            return self._skip(base, "trigger_not_allowed")
        if not frame_path or not Path(str(frame_path)).is_file():
            return self._skip(base, "no_frame")
        key = f"risk:{risk_before}->{after}"
        why = self._throttle(key)
        if why:
            return self._skip(base, why)
        t0 = self.now()
        payload = {"kind": "risk_verify", "trigger": trigger,
                   "risk_before": str(risk_before or ""),
                   "risk_after": after, "frame": str(frame_path)}
        self._busy = True
        try:
            if callable(self.risk_call_fn):
                raw = self.risk_call_fn(str(frame_path), payload)
                if isinstance(raw, dict):
                    out = self._normalize_risk_result(raw, base, after)
                else:
                    out = {**base, "checked": False, "status": "error",
                           "reason": "bad_verifier_result", "risk": "unknown",
                           "matches": "unknown", "confidence": "未知",
                           "evidence": "", "summary": ""}
            elif callable(self.call_fn):
                raw = self.call_fn(str(frame_path), payload)
                if isinstance(raw, dict):
                    out = self._normalize_risk_result(raw, base, after)
                else:
                    out = {**base, "checked": False, "status": "error",
                           "reason": "bad_verifier_result", "risk": "unknown",
                           "matches": "unknown", "confidence": "未知",
                           "evidence": "", "summary": ""}
            else:
                out = verify_risk(str(frame_path), risk_before=risk_before,
                                  risk_after=after, trigger=trigger,
                                  api=self.api, model=self.model,
                                  timeout=self.timeout)
        except Exception as e:  # noqa: BLE001
            out = {**base, "checked": False, "status": "error",
                   "reason": "verifier_exception", "error":
                   f"{type(e).__name__}: {e}"[:160],
                   "risk": "unknown", "matches": "unknown",
                   "confidence": "未知", "evidence": "", "summary": ""}
        finally:
            self._busy = False
        return self._remember(out, key, t0)

    @staticmethod
    def _normalize_risk_result(raw: dict, base: dict, after: str) -> dict:
        if raw.get("checked") is False or raw.get("status") in ("skipped", "error"):
            out = {**base, **raw}
            out.setdefault("risk", "unknown")
            out.setdefault("matches", "unknown")
            out.setdefault("confidence", "未知")
            return out
        observed = _norm_risk(raw.get("risk") or raw.get("matches"))
        return {
            **base, **{k: raw.get(k) for k in ("raw_excerpt", "error") if k in raw},
            "checked": True, "status": "checked", "reason": "",
            "risk": observed, "matches": observed,
            "consistent": observed == after,
            "confidence": _norm_confidence(raw.get("confidence")),
            "evidence": str(raw.get("evidence") or raw.get("observation") or "")[:160],
            "summary": str(raw.get("summary") or "")[:160],
        }

    def describe(self) -> dict:
        return {
            "version": VERIFY_VERSION,
            "min_interval": self.min_interval,
            "stats": dict(self.stats),
            "history": list(self.history[-10:]),
            "last_result": self.last_result,
            "selective": True,
        }