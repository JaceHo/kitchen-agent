#!/usr/bin/env python3
"""薄层 KitchenAgentHarness（对外品牌：灶灵 ZaoLing）：统一观察 → 决策 → 动作 → 验证 → 记忆 循环。

设计原则（边缘设备）：
- 不推翻现有确定性逻辑：巡检状态机、CookSession、饮食记忆继续负责各自业务，
  harness 只把它们收进一个统一的 SessionContext / 动作注册表 / 可观测循环；
- 纯逻辑、可注入、无硬件/网络依赖：dev 测试直接注入 observe_fn、actions、
  verifier、experience 即可验证；
- 动作统一走 ActionRegistry：校验动作是否存在、捕获异常、返回可审计的结果；
- 验证层不夸大：没有视觉证据时如实返回 unchecked/unknown，不声称已确认；
- 记忆层只在有意义的触发事件（步骤切换/用户完成/风险变化/饮食变化/告警确认）
  执行，不在每个主循环 tick 重复写盘。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable

HARNESS_VERSION = 1


@dataclass
class SessionContext:
    """当前会话的统一上下文快照（UI/状态机/记忆的可序列化视图）。"""

    page: str = "patrol"
    mode: str = "home"
    risk: str = "unknown"
    acknowledged: bool = False
    alert_active: bool = False
    alert_text: str = ""

    dish: str = ""
    dish_idx: int = 0
    dishes_count: int = 0
    cook_active: bool = False
    cook_idx: int = 0
    cook_total: int = 0
    cook_done: bool = False
    step_text: str = ""

    ingredients: list[str] = field(default_factory=list)
    pool_confirm: bool = False
    recipe_confirmed: bool = False
    pending_meal: bool = False

    profile_members: list[str] = field(default_factory=list)
    profile_labels: list[str] = field(default_factory=list)
    meals_today: int = 0
    gaps_today: list[str] = field(default_factory=list)
    preference_tags: list[str] = field(default_factory=list)
    preference_ingredients: list[str] = field(default_factory=list)
    experience_summary: str = ""

    def to_dict(self) -> dict:
        out = asdict(self)
        out["ingredients"] = list(self.ingredients or [])
        out["profile_members"] = list(self.profile_members or [])
        out["profile_labels"] = list(self.profile_labels or [])
        out["gaps_today"] = list(self.gaps_today or [])
        out["preference_tags"] = list(self.preference_tags or [])
        out["preference_ingredients"] = list(self.preference_ingredients or [])
        return out

    @classmethod
    def from_any(cls, value) -> "SessionContext":
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            allowed = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
            data = {k: v for k, v in value.items() if k in allowed}
            return cls(**data)
        return cls()


@dataclass
class ActionSpec:
    name: str
    handler: Callable[[dict], Any]
    description: str = ""
    side_effect: bool = True


class ActionRegistry:
    """统一动作注册表：开始做菜/下一步/记账/缺口推荐/确认告警/验证/记忆。"""

    REQUIRED_ACTIONS = (
        "start_cook", "cook_next", "log_meal", "gap_recommend",
        "acknowledge_alert", "verify_visual", "remember_experience",
    )

    def __init__(self):
        self._actions: dict[str, ActionSpec] = {}

    def register(self, name: str, handler: Callable[[dict], Any], *,
                 description: str = "", side_effect: bool = True) -> ActionSpec:
        n = str(name or "").strip()
        if not n:
            raise ValueError("动作名不能为空")
        if not callable(handler):
            raise TypeError(f"动作 {n} 的 handler 必须可调用")
        spec = ActionSpec(name=n, handler=handler, description=str(description),
                          side_effect=bool(side_effect))
        self._actions[n] = spec
        return spec

    def has(self, name: str) -> bool:
        return str(name or "") in self._actions

    def get(self, name: str) -> ActionSpec | None:
        return self._actions.get(str(name or ""))

    def names(self) -> list[str]:
        return list(self._actions.keys())

    def describe(self, names=None) -> list[dict]:
        """返回动作 schema；传 names 时按给定顺序只返回当前可用动作。"""
        if names is None:
            specs = list(self._actions.values())
        else:
            specs = [self._actions[str(n)]
                     for n in names
                     if str(n) in self._actions]
        return [{"name": s.name, "description": s.description,
                 "side_effect": s.side_effect} for s in specs]

    def dispatch(self, name: str, payload: dict | None = None) -> dict:
        n = str(name or "").strip()
        spec = self._actions.get(n)
        if spec is None:
            return {"ok": False, "action": n, "result": None,
                    "error": "unknown_action"}
        try:
            result = spec.handler(dict(payload or {}))
            return {"ok": True, "action": n, "result": result, "error": None}
        except Exception as e:  # noqa: BLE001 — 统一捕获，交给 verification 层如实上报
            return {"ok": False, "action": n, "result": None,
                    "error": f"{type(e).__name__}: {e}"[:200]}


class KitchenAgentHarness:
    """observe → decide → act → verify → remember 的统一薄层。"""

    VERIFY_REASONS = frozenset({"step_change", "user_done", "risk_change"})
    REMEMBER_KINDS = frozenset({
        "diet_changed", "preference_changed", "profile_changed",
        "ack", "risk_change",
    })

    def __init__(self, *, observe_fn: Callable[[], Any],
                 actions: dict[str, Callable[[dict], Any]] | None = None,
                 verifier=None, experience=None,
                 remember_fn: Callable[[dict], Any] | None = None,
                 now_fn: Callable[[], float] | None = None):
        if not callable(observe_fn):
            raise TypeError("observe_fn 必须可调用")
        self.observe_fn = observe_fn
        self.verifier = verifier
        self.experience = experience
        self.remember_fn = remember_fn
        import time as _time
        self.now = now_fn or _time.time
        self.actions = ActionRegistry()
        self._bind_default_actions()
        for name, handler in (actions or {}).items():
            self.actions.register(name, handler)
        self.stats = {
            "cycles": 0, "actions": 0, "action_errors": 0,
            "verifies": 0, "verify_issues": 0, "remember": 0,
        }
        self.last_context: SessionContext | None = None
        self.last_cycle: dict | None = None
        self.history: list[dict] = []

    # ------------------------------------------------------------ 默认动作
    def _bind_default_actions(self) -> None:
        self.actions.register(
            "verify_visual", self._action_verify_visual,
            description="按需视觉验证（仅步骤切换/用户完成/风险变化）",
            side_effect=False,
        )
        self.actions.register(
            "remember_experience", self._action_remember_experience,
            description="刷新 append-only 经验摘要", side_effect=True,
        )
        # 业务动作由外部绑定；未绑定时安全返回 skipped，而不是假装执行成功。
        descriptions = {
            "start_cook": "开始做当前选中的菜",
            "cook_next": "推进到下一步；已完成时回到开头",
            "log_meal": "确认开饭/记账（粗估营养，不自动记）",
            "gap_recommend": "按今日营养缺口推荐下一顿",
            "acknowledge_alert": "确认我在场/我在这里，降级告警",
        }
        for name in ("start_cook", "cook_next", "log_meal",
                     "gap_recommend", "acknowledge_alert"):
            if not self.actions.has(name):
                self.actions.register(
                    name, self._make_unbound(name),
                    description=descriptions.get(name, ""),
                    side_effect=False)

    @staticmethod
    def _make_unbound(name: str):
        def _unbound(payload: dict) -> dict:
            return {"executed": False, "skipped": True,
                    "reason": "unbound_action", "action": name}
        return _unbound

    def bind(self, actions: dict[str, Callable[[dict], Any]]) -> None:
        for name, handler in (actions or {}).items():
            self.actions.register(name, handler)

    # ------------------------------------------------------------ 按页面/模式裁剪动作
    PUBLIC_ACTIONS = (
        "start_cook", "cook_next", "log_meal", "gap_recommend",
        "acknowledge_alert",
    )

    def available_actions(self, context=None) -> list[str]:
        """按 SessionContext 页面/模式只暴露当前可行动作给语音/LLM 提示词。

        只做确定性裁剪，不加载/卸载 handler；verify_visual/remember_experience
        是 harness 内部动作，不作为用户可请求动作暴露。
        """
        ctx = (SessionContext.from_any(context) if context is not None
               else SessionContext.from_any(self.last_context or SessionContext()))
        page = str(ctx.page or "")
        names: list[str] = []
        if page == "recipe":
            if ctx.dishes_count > 0 and not ctx.cook_active:
                names.append("start_cook")
            if ctx.cook_active:
                names.append("cook_next")
            if ctx.dishes_count > 0 or ctx.dish or ctx.pending_meal:
                names.append("log_meal")
            names.append("gap_recommend")
        need_ack = bool(
            ctx.alert_active
            or ctx.risk in ("warn", "danger")
            or (page == "patrol" and ctx.risk == "unknown"))
        if need_ack and "acknowledge_alert" not in names:
            names.append("acknowledge_alert")
        return [n for n in names if n in self.PUBLIC_ACTIONS
                and self.actions.has(n)]

    # ------------------------------------------------------------ 动作实现
    def _action_verify_visual(self, payload: dict) -> dict:
        req = dict(payload or {})
        if self.verifier is None:
            return {"checked": False, "status": "skipped",
                    "reason": "no_verifier"}
        kind = str(req.get("reason") or req.get("kind") or "")
        if kind not in self.VERIFY_REASONS:
            return {"checked": False, "status": "skipped",
                    "reason": "reason_not_allowed", "input_reason": kind}
        ctx = SessionContext.from_any(req.get("context"))
        try:
            if kind == "risk_change":
                fn = getattr(self.verifier, "verify_risk", None)
                if not callable(fn):
                    return {"checked": False, "status": "skipped",
                            "reason": "risk_verifier_missing"}
                out = fn(
                    req.get("frame"),
                    risk_before=str(req.get("risk_before") or ""),
                    risk_after=str(req.get("risk_after") or ctx.risk or "unknown"),
                    trigger="risk_change",
                )
            else:
                fn = getattr(self.verifier, "verify_step", None)
                if not callable(fn):
                    return {"checked": False, "status": "skipped",
                            "reason": "step_verifier_missing"}
                out = fn(
                    req.get("frame"),
                    dish=str(req.get("dish") or ctx.dish or ""),
                    step_idx=int(req.get("step_idx") if req.get("step_idx") is not None
                                 else ctx.cook_idx or 0),
                    step_total=int(req.get("step_total") if req.get("step_total") is not None
                                   else ctx.cook_total or 0),
                    step_text=str(req.get("step_text") or ctx.step_text or ""),
                    trigger=kind,
                )
            return out if isinstance(out, dict) else {
                "checked": False, "status": "unknown", "reason": "bad_verifier_result"}
        except Exception as e:  # noqa: BLE001
            return {"checked": False, "status": "error",
                    "reason": "verifier_exception",
                    "error": f"{type(e).__name__}: {e}"[:160]}

    def _action_remember_experience(self, payload: dict) -> dict:
        req = dict(payload or {})
        if self.experience is None:
            return {"remembered": False, "skipped": True,
                    "reason": "no_experience_store"}
        try:
            prefs = req.get("preferences")
            sm = self.experience.refresh(preferences=prefs)
            changed = bool(req.get("changed"))
            return {"remembered": True, "changed": changed,
                    "summary": sm if isinstance(sm, dict) else None}
        except Exception as e:  # noqa: BLE001
            return {"remembered": False, "error":
                    f"{type(e).__name__}: {e}"[:160]}

    # ------------------------------------------------------------ 五段循环
    def observe(self) -> SessionContext:
        ctx = SessionContext.from_any(self.observe_fn())
        self.last_context = ctx
        return ctx

    @staticmethod
    def _event_kind(event: dict | None) -> str:
        if not isinstance(event, dict):
            return ""
        return str(event.get("kind") or event.get("type") or "").strip()

    def decide(self, context: SessionContext, event: dict | None) -> list[dict]:
        """确定性决策：只把事件映射成有限动作，不调用模型。"""
        decisions: list[dict] = []
        ev = dict(event or {})
        kind = self._event_kind(ev)
        # 1) 显式通过 harness 请求的业务动作（来自按钮/语音路由）
        req_action = str(ev.get("requested_action") or ev.get("action") or "").strip()
        if req_action:
            decisions.append({
                "action": req_action,
                "reason": kind or "requested",
                "params": dict(ev.get("params") or {}),
            })
        # 2) 按需视觉验证：仅三类事件触发，由 verifier 再做节流/去重
        if kind in self.VERIFY_REASONS:
            if context.cook_active or kind == "risk_change":
                decisions.append({
                    "action": "verify_visual",
                    "reason": kind,
                    "params": {
                        "reason": kind,
                        "frame": ev.get("frame") or ev.get("frame_path"),
                        "dish": ev.get("dish") or context.dish,
                        "step_idx": ev.get("step_idx", context.cook_idx),
                        "step_total": ev.get("step_total", context.cook_total),
                        "step_text": ev.get("step_text") or context.step_text,
                        "trigger": ev.get("trigger") or kind,
                        "risk_before": ev.get("risk_before"),
                        "risk_after": ev.get("risk_after"),
                    },
                })
        # 3) 经验记忆刷新：只在改变记忆/偏好/提醒的事件触发
        if kind in self.REMEMBER_KINDS and self.experience is not None:
            decisions.append({
                "action": "remember_experience",
                "reason": kind,
                "params": {"preferences": ev.get("preferences"),
                           "changed": True, "event": ev},
            })
        return decisions

    def act(self, decisions: list[dict], context: SessionContext,
            event: dict | None) -> list[dict]:
        results: list[dict] = []
        for d in decisions:
            name = str(d.get("action") or "")
            params = dict(d.get("params") or {})
            params.setdefault("context", context)
            params.setdefault("event", event or {})
            res = self.actions.dispatch(name, params)
            res["reason"] = d.get("reason", "")
            results.append(res)
            self.stats["actions"] += 1
            if not res.get("ok"):
                self.stats["action_errors"] += 1
        return results

    def verify(self, actions: list[dict]) -> dict:
        """只基于动作结果做校验，不凭空宣布成功。"""
        issues: list[dict] = []
        checked = 0
        for r in actions:
            if not r.get("ok"):
                issues.append({"action": r.get("action"),
                               "issue": "action_failed",
                               "detail": r.get("error")})
                continue
            if r.get("action") != "verify_visual":
                continue
            res = r.get("result") if isinstance(r.get("result"), dict) else {}
            matches = str(res.get("matches") or res.get("risk") or "").lower()
            status = str(res.get("status") or "")
            if (res.get("checked") is False
                    or status in ("skipped", "error", "pending")
                    or str(res.get("reason") or "") in ("scheduled", "pending", "no_frame")):
                continue
            checked += 1
            if matches in ("no", "danger", "warn"):
                issues.append({
                    "action": "verify_visual",
                    "issue": "visual_mismatch",
                    "detail": str(res.get("hint") or res.get("observation")
                                  or res.get("evidence") or "")[:160],
                    "result": res,
                })
            elif matches in ("unknown", ""):
                issues.append({
                    "action": "verify_visual",
                    "issue": "visual_uncertain",
                    "detail": str(res.get("observation") or res.get("evidence")
                                  or res.get("reason") or "")[:160],
                    "result": res,
                })
        out = {"ok": not any(i.get("issue") == "action_failed" for i in issues),
               "checked": checked, "issues": issues}
        self.stats["verifies"] += checked
        self.stats["verify_issues"] += len(issues)
        return out

    def remember(self, context: SessionContext, event: dict | None,
                 decisions: list[dict], actions: list[dict],
                 verification: dict) -> dict:
        kind = self._event_kind(event)
        remembered = any(
            a.get("action") == "remember_experience" and a.get("ok")
            for a in actions)
        action_views = {}
        for page in ("patrol", "recipe", "audit"):
            probe = SessionContext(
                page=page, risk=context.risk,
                alert_active=context.alert_active,
                dishes_count=context.dishes_count, dish=context.dish,
                cook_active=context.cook_active,
                pending_meal=context.pending_meal,
                meals_today=context.meals_today, gaps_today=context.gaps_today)
            action_views[page] = self.available_actions(probe)
        payload = {
            "kind": kind,
            "event": dict(event or {}),
            "remembered": remembered,
            "actions": [a.get("action") for a in actions if a.get("ok")],
            "verify_checked": int(verification.get("checked") or 0),
            "verify_issues": len(verification.get("issues") or []),
            "available_actions": self.available_actions(context),
            "action_views": action_views,
        }
        if self.remember_fn is not None and (kind or decisions or actions):
            try:
                hook = self.remember_fn(payload)
                if isinstance(hook, dict):
                    payload["hook"] = hook
            except Exception as e:  # noqa: BLE001
                payload["hook_error"] = f"{type(e).__name__}: {e}"[:160]
        if remembered:
            self.stats["remember"] += 1
        return payload

    def run_cycle(self, event: dict | None = None, *,
                  context: SessionContext | None = None) -> dict:
        ctx = SessionContext.from_any(context) if context is not None else self.observe()
        decisions = self.decide(ctx, event)
        actions = self.act(decisions, ctx, event)
        # 动作可能改变 UI/状态：动作后重新观察一次，验证和记忆基于最新上下文。
        if actions:
            try:
                ctx = self.observe()
            except Exception:  # noqa: BLE001 — observe 失败保留旧上下文
                pass
        verification = self.verify(actions)
        remembered = self.remember(ctx, event, decisions, actions, verification)
        cycle = {
            "version": HARNESS_VERSION,
            "ts": self.now(),
            "event": dict(event or {}),
            "context": ctx.to_dict(),
            "available_actions": self.available_actions(ctx),
            "decisions": decisions,
            "actions": actions,
            "verification": verification,
            "remember": remembered,
            "ok": bool(verification.get("ok")),
        }
        self.stats["cycles"] += 1
        self.last_context = ctx
        self.last_cycle = cycle
        self.history.append({k: cycle[k] for k in
                             ("ts", "event", "verification", "ok")})
        if len(self.history) > 40:
            self.history = self.history[-40:]
        return cycle

    # ------------------------------------------------------------ 可观测
    def describe(self, *, names=None) -> dict:
        return {
            "version": HARNESS_VERSION,
            "loop": ["observe", "decide", "act", "verify", "remember"],
            "actions": self.actions.describe(names=names),
            "available_actions": self.available_actions(),
            "public_actions": list(self.PUBLIC_ACTIONS),
            "stats": dict(self.stats),
            "has_verifier": self.verifier is not None,
            "has_experience": self.experience is not None,
            "last_context": self.last_context.to_dict() if self.last_context else None,
        }