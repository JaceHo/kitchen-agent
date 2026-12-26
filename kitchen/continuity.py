#!/usr/bin/env python3
"""跨重启续做与偏好持久化内核（SOTA 交互第六轮 inside-out）。

SOTA 语音 Agent 的「连续性」不只存在于一次进程生命周期内：板端断电/重启/
切后台后，用户上次做到第几步、食材池、忌口偏好不应该从零开始。本模块是纯
内核（无硬件依赖），把「保存 → 校验 → 恢复 → 明确口令控制」统一起来：

1. `build_state()` / `with_preferences()`：从做菜快照（复用 `CookSession.to_dict`）、
   当前推荐菜、食材池与 `PreferenceMemory.snapshot()` 组装可 JSON 序列化的状态；
   没有正在做的菜时仍保存偏好，不写无关的假会话；
2. `save_resume()` / `load_resume()`：原子写（临时文件 + fsync + os.replace）
   与损坏/截断/版本不符/超大文件诚实拒绝（返回 None，不崩 UI，不恢复假进度）；
3. `resume_offer_text()` / `resume_status_line()` / `resume_voice_text()`：
   面向用户的确定性话术——只承诺「上次做到第几步」与「上次保存大约多久前」，
   不猜断电期间过了多久；超过 24 小时或保存时间对不上时先提示确认食材和火候，
   但不静默过期、也不阻止用户明确说「继续做」；
   计时重新由 `CookSession.rearm_current()` 从用户确认续做的那一刻计满；
4. 口令识别：`is_resume_status_query` / `is_resume_request` /
   `is_restart_request` / `is_resume_dismiss_request`：
   - 保留既有「继续 / 继续吧 = 下一步」语义（活跃做菜时「继续做」仍前进）；
   - 「继续刚才的 / 继续上次」只恢复，不跳步；
   - 「从头开始 / 重新开始」显式重来；「不继续了 / 清掉上次的」只丢弃续做，
     不误删已记下的忌口偏好，也不静默中断正在做的菜。
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from pathlib import Path

from . import cooking

RESUME_VERSION = 1
MAX_RESUME_BYTES = 256 * 1024
MAX_DISHES = 8
MAX_POOL_ITEMS = 80
DEFAULT_FILENAME = "resume.json"
# 第七轮：时间感知续做——超过该时长只增加「先确认食材和火候」提示，不静默作废
STALE_SEC = 24 * 3600


# ---------------------------------------------------------------- 基础清洗

def _clean_text(text) -> str:
    return re.sub(r"[\s，。！？!?、,.~～…]+", "", str(text or ""))


def _str_list(raw, limit: int = 40) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in list(raw)[:max(0, int(limit)) * 2]:
        if not isinstance(item, str):
            continue
        s = item.strip()
        if s and s not in out:
            out.append(s)
        if len(out) >= max(0, int(limit)):
            break
    return out


def _json_safe(obj, depth: int = 0):
    """把菜谱/快照里的脏值收敛为可 JSON 序列化的有限结构。"""
    if depth > 6:
        return None
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    if isinstance(obj, dict):
        out = {}
        for i, (k, v) in enumerate(obj.items()):
            if i >= 40:
                break
            if not isinstance(k, str):
                k = str(k)
            out[k] = _json_safe(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_json_safe(x, depth + 1) for x in list(obj)[:120]]
    return str(obj)


def _clean_prefs(raw) -> dict:
    if not isinstance(raw, dict):
        return {"tags": [], "ingredients": []}
    return {"tags": _str_list(raw.get("tags"), 40),
            "ingredients": _str_list(raw.get("ingredients"), 40)}


def _clean_dish(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    safe = _json_safe(raw)
    if not isinstance(safe, dict):
        return None
    safe["name"] = name
    return safe


def _clean_dishes(raw) -> list[dict]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if len(out) >= MAX_DISHES:
            break
        d = _clean_dish(item)
        if d is not None and d["name"] not in seen:
            out.append(d)
            seen.add(d["name"])
    return out


def _clean_pool(raw) -> dict:
    if not isinstance(raw, dict):
        return {"items": [], "active": [], "excluded": []}
    items_in = raw.get("items")
    if not isinstance(items_in, (list, tuple)):
        return {"items": [], "active": [], "excluded": []}
    items: list[dict] = []
    seen: set[str] = set()
    for item in items_in:
        if len(items) >= MAX_POOL_ITEMS:
            break
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        srcs = _str_list(item.get("sources"), 6) or ["camera"]
        items.append({"name": name, "sources": srcs,
                      "excluded": bool(item.get("excluded"))})
    active = [x["name"] for x in items if not x["excluded"]]
    excluded = [x["name"] for x in items if x["excluded"]]
    return {"items": items, "active": active, "excluded": excluded}


def _clean_ts(raw) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(v):
        return None
    return v


def _clean_int(raw, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return default


# ---------------------------------------------------------------- 状态构建 / 校验

def build_state(*, preferences=None, cook=None, dish=None, dishes=None,
                dish_idx: int = 0, pool=None, ingredients=None,
                recipe_confirmed: bool = True, now: float | None = None) -> dict:
    """组装持久化状态；只有活跃做菜会话（idx>=1 且未完成）才携带 cook。"""
    saved_at = _clean_ts(now) if _clean_ts(now) is not None else time.time()
    state = {
        "version": RESUME_VERSION,
        "saved_at": saved_at,
        "cook_saved_at": 0.0,
        "preferences": _clean_prefs(preferences),
        "cook": None,
    }
    if cook is None or not hasattr(cook, "to_dict"):
        return state
    try:
        snap = cook.to_dict()
    except Exception:  # noqa: BLE001 — 脏 cook 不能拖垮保存
        return state
    if not isinstance(snap, dict):
        return state
    snap = _json_safe(snap)
    if not isinstance(snap, dict) or bool(snap.get("done")):
        return state
    if _clean_int(snap.get("idx"), 0) < 1:
        return state
    name = str(snap.get("name") or "").strip()
    if not name:
        return state
    dishes_safe = _clean_dishes(dishes if dishes is not None else [dish])
    if not any(d["name"] == name for d in dishes_safe):
        d = _clean_dish(dish)
        if d is None or d["name"] != name:
            return state
        dishes_safe = [d] + dishes_safe
    idx = _clean_int(dish_idx, 0)
    if not (0 <= idx < len(dishes_safe)) or dishes_safe[idx]["name"] != name:
        idx = next(i for i, d in enumerate(dishes_safe) if d["name"] == name)
    pool_safe = _clean_pool(pool)
    active = pool_safe.get("active") or []
    ing = active if active else _str_list(ingredients, MAX_POOL_ITEMS)
    state["cook"] = {
        "snapshot": snap,
        "dishes": dishes_safe,
        "dish_idx": idx,
        "pool": pool_safe,
        "ingredients": ing,
        "recipe_confirmed": bool(recipe_confirmed),
    }
    state["cook_saved_at"] = saved_at
    return state


def normalize_state(raw) -> dict | None:
    """校验并归一持久化状态；损坏/版本不符返回 None（偏好仍可单独取）。"""
    if not isinstance(raw, dict):
        return None
    if raw.get("version") != RESUME_VERSION:
        return None
    prefs = _clean_prefs(raw.get("preferences"))
    cook_out = None
    cook_raw = raw.get("cook")
    if isinstance(cook_raw, dict):
        snap = cook_raw.get("snapshot")
        dishes = _clean_dishes(cook_raw.get("dishes"))
        if isinstance(snap, dict) and dishes:
            name = str(snap.get("name") or "").strip()
            if name:
                try:
                    sess = cooking.CookSession.restore(snap, dishes, {})
                except Exception:  # noqa: BLE001 — 半写/脏快照诚实拒绝
                    sess = None
                if sess is not None and not sess.done and sess.idx >= 1:
                    norm_snap = sess.to_dict()
                    idx = _clean_int(cook_raw.get("dish_idx"), 0)
                    if not (0 <= idx < len(dishes)) or dishes[idx]["name"] != name:
                        idx = next(i for i, d in enumerate(dishes)
                                   if d["name"] == name)
                    pool_safe = _clean_pool(cook_raw.get("pool"))
                    active = pool_safe.get("active") or []
                    ing = active if active else _str_list(
                        cook_raw.get("ingredients"), MAX_POOL_ITEMS)
                    cook_out = {
                        "snapshot": norm_snap,
                        "dishes": dishes,
                        "dish_idx": idx,
                        "pool": pool_safe,
                        "ingredients": ing,
                        "recipe_confirmed": True,
                    }
    saved = _clean_ts(raw.get("saved_at"))
    cook_saved = _clean_ts(raw.get("cook_saved_at"))
    if cook_out is not None:
        # 旧版（第六轮）文件没有 cook_saved_at：回退到 saved_at 作为进度保存时间
        if cook_saved is None or cook_saved <= 0:
            cook_saved = saved if (saved is not None and saved > 0) else 0.0
    else:
        cook_saved = 0.0
    return {"version": RESUME_VERSION,
            "saved_at": saved if saved is not None else 0.0,
            "cook_saved_at": cook_saved,
            "preferences": prefs,
            "cook": cook_out}


def with_preferences(state, preferences, *, now: float | None = None) -> dict:
    """只更新持久化状态里的偏好，保留未消费的续做快照。"""
    base = normalize_state(state) if isinstance(state, dict) else None
    if base is None:
        base = {"version": RESUME_VERSION, "saved_at": 0.0,
                "cook_saved_at": 0.0,
                "preferences": {"tags": [], "ingredients": []}, "cook": None}
    out = dict(base)
    out["preferences"] = _clean_prefs(preferences)
    ts = _clean_ts(now)
    out["saved_at"] = ts if ts is not None else time.time()
    # 只改偏好不能刷新「上次做饭进度」的年龄；cook 存在时沿用 normalize 得到的 cook_saved_at
    out["cook_saved_at"] = (base.get("cook_saved_at") or 0.0
                            if base.get("cook") is not None else 0.0)
    return out


def save_resume(path, state) -> bool:
    """原子写状态；失败返回 False，不抛异常、不破坏旧文件。"""
    if not path:
        return False
    norm = normalize_state(state)
    if norm is None:
        return False
    if not norm.get("preferences", {}).get("tags") and not norm.get(
            "preferences", {}).get("ingredients") and not norm.get("cook"):
        # 允许落一个空状态覆盖旧状态（表示偏好已清空/续做已丢弃）
        pass
    norm = dict(norm)
    norm["saved_at"] = round(time.time(), 3)
    # cook_saved_at 不由保存动作刷新：偏好写入/重复保存不能让旧进度显得新鲜
    tmp_name = None
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=str(p.parent),
                prefix=p.name + ".tmp.", delete=False) as f:
            tmp_name = f.name
            json.dump(norm, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, p)
        tmp_name = None
        return True
    except Exception:  # noqa: BLE001 — 磁盘满/权限/路径异常不能打崩做菜
        return False
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def load_resume(path) -> dict | None:
    """读取并校验状态；缺失/截断/坏 JSON/版本不符/超大一律 None。"""
    if not path:
        return None
    try:
        p = Path(path)
        if not p.is_file():
            return None
        if p.stat().st_size > MAX_RESUME_BYTES:
            return None
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 断电半写 UTF-8/JSON 不能拦路
        return None
    return normalize_state(raw)


# ---------------------------------------------------------------- 时间感知（第七轮）

def _fmt_age(age_sec: float) -> str:
    if age_sec < 60:
        return "不到1分钟前"
    if age_sec < 3600:
        return f"约{max(1, int(age_sec // 60))}分钟前"
    if age_sec < 86400:
        return f"约{max(1, int(age_sec // 3600))}小时前"
    return f"约{max(1, int(age_sec // 86400))}天前"


def _age_bucket(age_sec: float | None) -> str:
    if age_sec is None or age_sec < 0:
        return "unknown"
    if age_sec < 60:
        return "just_now"
    if age_sec < 3600:
        return "minutes"
    if age_sec < 86400:
        return "hours"
    return "days"


def resume_age(state, *, now: float | None = None) -> dict:
    """返回进度保存年龄（基于 cook_saved_at 或旧文件 saved_at），不猜断电时长。

    - known=False：时间戳缺失/非法，或 now 早于保存时间（时钟回拨/测试合成时钟）；
      保守视为 stale=True，文案提示「保存时间对不上，先确认」；
    - age_sec 是「记录时间到现在」的年龄，不是断电期间锅还在火上多久；
    - stale 只是提示确认食材和火候，不自动删除/过期续做。
    """
    ts = None
    if isinstance(state, dict):
        cand = _clean_ts(state.get("cook_saved_at"))
        if cand is None or cand <= 0:
            cand = _clean_ts(state.get("saved_at"))
        if cand is not None and cand > 0:
            ts = cand
    if now is None:
        clock = time.time()
    else:
        clock = _clean_ts(now)
        if clock is None:
            return {"known": False, "age_sec": None, "age_text": "时间未知",
                    "bucket": "unknown", "stale": True}
    if ts is None or not math.isfinite(ts) or not math.isfinite(clock):
        return {"known": False, "age_sec": None, "age_text": "时间未知",
                "bucket": "unknown", "stale": True}
    age = clock - ts
    if age < 0:
        return {"known": False, "age_sec": None, "age_text": "保存时间对不上",
                "bucket": "unknown", "stale": True}
    return {"known": True, "age_sec": age, "age_text": _fmt_age(age),
            "bucket": _age_bucket(age), "stale": age >= STALE_SEC}


def _freshness_note(age: dict) -> str:
    if age.get("stale"):
        if age.get("known"):
            return f"注意，上次是{age['age_text']}保存的，先确认食材和火候。"
        return "注意，上次保存时间对不上，先确认食材和火候。"
    return ""


# ---------------------------------------------------------------- 文案

def _ctx(state) -> dict | None:
    if not isinstance(state, dict):
        return None
    cook = state.get("cook")
    if not isinstance(cook, dict):
        return None
    snap = cook.get("snapshot")
    if not isinstance(snap, dict):
        return None
    dishes = cook.get("dishes")
    if not isinstance(dishes, (list, tuple)) or not dishes:
        return None
    idx = _clean_int(cook.get("dish_idx"), 0)
    if not (0 <= idx < len(dishes)):
        idx = 0
    dish = dishes[idx] if isinstance(dishes[idx], dict) else {}
    name = str(snap.get("name") or dish.get("name") or "").strip()
    steps = dish.get("steps")
    if isinstance(steps, str):
        steps = [steps]
    elif not isinstance(steps, (list, tuple)):
        steps = []
    cur = _clean_int(snap.get("idx"), 0)
    total = len(steps)
    step = ""
    if 1 <= cur <= total:
        step = str(steps[cur - 1] or "").strip()
    return {"name": name or "这道菜", "idx": cur, "total": total,
            "step": step, "dish": dish, "snapshot": snap,
            "dishes": dishes, "dish_idx": idx,
            "ingredients": _str_list(cook.get("ingredients"), MAX_POOL_ITEMS),
            "pool": cook.get("pool")}


def resume_offer_text(state, *, now: float | None = None) -> str:
    """进入烹饪页/被问「上次做到哪」时的自然提示；带保存年龄，不猜断电多久。"""
    c = _ctx(state)
    if c is None:
        return "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
    if c["total"] and c["step"]:
        where = f"第{c['idx']}/{c['total']}步：{c['step']}"
    elif c["total"]:
        where = f"第{c['idx']}/{c['total']}步"
    else:
        where = "上次的进度"
    age = resume_age(state, now=now)
    note = _freshness_note(age)
    if age["known"]:
        lead = f"上次（{age['age_text']}）做到「{c['name']}」{where}。"
    else:
        lead = f"上次做到「{c['name']}」{where}。"
    return (f"{note}{lead}说「继续做」接着来，说「从头开始」重来。")


def resume_offer_spoken(state, *, now: float | None = None) -> str:
    """进入烹饪页时的短语音版续做提示（≤ 约 45 字，避免长文本让 TTS 停顿十几秒）。

    屏幕提示仍用 `resume_offer_text()` 的完整信息；语音只保留「哪道菜 / 第几步 /
    说继续做」，并保留超时的食材火候确认提醒，不丢失安全信息。
    """
    c = _ctx(state)
    if c is None:
        return "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
    where = f"第{c['idx']}步"
    if c["step"]:
        where += f"：{c['step']}"
    age = resume_age(state, now=now)
    note = _freshness_note(age)
    if age.get("known") and not age.get("stale"):
        lead = f"上次{age['age_text']}做到「{c['name']}」{where}。"
    else:
        lead = f"上次做到「{c['name']}」{where}。"
    return f"{note}{lead}说「继续做」接着来。"


def resume_status_line(state, *, now: float | None = None) -> str:
    """烹饪页状态栏/高对比提示条用的短句（带年龄/确认提示，尽量 ≤44 字符）。"""
    c = _ctx(state)
    if c is None:
        return ""
    total = c["total"] or 0
    age = resume_age(state, now=now)
    if age.get("stale"):
        if age.get("known"):
            return f"上次{age['age_text']} · {c['name'][:8]} {c['idx']}/{total} · 先确认"
        return f"上次时间未知 · {c['name'][:8]} {c['idx']}/{total} · 先确认"
    return (f"上次未完 · {c['name'][:10]} {c['idx']}/{total} · "
            f"{age['age_text']} · 说「继续做」")


def resume_voice_text(state, *, timer_note: str = "",
                      conflict_note: str = "",
                      now: float | None = None) -> str:
    """「继续做」恢复后的完整播报；计时说明由外部按真实重挂结果传入。"""
    c = _ctx(state)
    if c is None:
        return "现在没有上次没做完的菜；说「今天吃什么」开始新的。"
    if c["total"] and c["step"]:
        where = f"第{c['idx']}/{c['total']}步：{c['step']}"
    else:
        where = "上次的进度"
    age = resume_age(state, now=now)
    msg = _freshness_note(age)
    if age.get("known"):
        msg += f"好，接着做「{c['name']}」，{where}（上次是{age['age_text']}保存的）。"
    else:
        msg += f"好，接着做「{c['name']}」，{where}。"
    if timer_note:
        msg += timer_note
    if conflict_note:
        msg += conflict_note
    return msg + "说「下一步」继续，说「从头开始」重来。"


def current_step_summary(dish: str, idx: int, total: int, step: str) -> str:
    """活跃做菜中收到「继续做/上次做到哪」：只报当前，不跳步。"""
    name = str(dish or "").strip() or "这道菜"
    try:
        i = int(idx)
        n = int(total)
    except (TypeError, ValueError, OverflowError):
        i, n = 0, 0
    cur = str(step or "").strip()
    if cur:
        return f"正在做「{name}」第{i}/{n}步：{cur}。说「下一步」继续。"
    return f"正在做「{name}」第{i}/{n}步。说「下一步」继续。"


# ---------------------------------------------------------------- 口令识别（第六轮）

_RESUME_QUERY_RES = (
    re.compile(r"^(?:那|嗯|请问)?(?:上次|刚才|刚刚|上一回)(?:做到哪(?:里|儿)?(?:了)?|"
               r"做到哪一步(?:了)?|到哪一步(?:了)?|做到哪个|是什么菜|做的什么菜?|"
               r"是哪道菜?|到哪了?|(?:的)?进度(?:怎么样|如何|到哪了?)?)(?:来着)?$"),
    re.compile(r"^(?:我)?上次做到哪(?:一步|里|儿)?(?:了|来着)?$"),
)

_RESUME_RE = re.compile(
    r"^(?:那|嗯|好|行|帮我|我们|咱们|那就|就)?"
    r"(?:(?:继续|接着)(?:做(?:完|下去|吧|菜)?|刚才(?:的)?|上次(?:的)?(?:菜|那道菜)?|"
    r"刚才那道|上次那道|接着来|来|做下去)"
    r"|把上次(?:的)?(?:菜)?(?:做完|做完它|接着做|继续做完))"
    r"(?:吧|啊|呀|呢|哦)?$"
)

_CONTINUE_NEXT_PHRASES = {"继续做", "继续做吧", "继续做菜", "接着做", "接着做吧",
                          "接着来"}

_RESTART_RE = re.compile(
    r"^(?:那|嗯|好|行|帮我|我们|咱们|那就|就)?"
    r"(?:从头(?:开始|做|来|再来|做一遍)?|重头(?:开始|来|做|做一遍)?|"
    r"重新(?:开始|做(?:这道菜|这道|一遍|一次)?|来(?:一遍)?|做一遍|烹饪)|"
    r"从第一步(?:开始|做起)?|重做(?:这道菜|这道|一遍)?|再做一遍|重来(?:一遍)?)"
    r"(?:吧|啊|呀|呢|哦)?$"
)

_DISMISS_RE = re.compile(
    r"^(?:那|嗯|好|行)?(?:"
    r"(?:不|不用|别|不要)(?:再)?(?:继续|接着)(?:做|续做)?了?"
    r"|(?:不|别)续做了?"
    r"|取消(?:续做|继续|恢复|上次的?续做)"
    r"|清掉(?:上次|刚才)(?:的)?(?:菜|进度|记录)?"
    r"|清除(?:上次|刚才)(?:的)?(?:菜|进度|记录)?"
    r"|(?:不要|不想要)(?:上次|刚才)(?:的)?(?:菜|了)?"
    r"|(?:上次|刚才)(?:那道)?(?:不要了|不做了|先不做了)"
    r")(?:吧|啊|呀|哦|呢)?$"
)


def _prep(text) -> str:
    t = _clean_text(text)
    t = re.sub(r"^(?:那|嗯|好|行|请问|麻烦|帮我|我们|咱们|我)+", "", t)
    return t


def is_resume_status_query(text: str) -> bool:
    """「上次做到哪 / 上次做的什么菜」是查询，不恢复、不跳步。"""
    t = _prep(text)
    if not t:
        return False
    return any(p.match(t) for p in _RESUME_QUERY_RES)


def is_resume_request(text: str) -> bool:
    """「继续做 / 继续刚才的 / 继续上次 / 接着做」；不抢裸「继续 = 下一步」。"""
    t = _prep(text)
    if not t or t in ("继续", "接着", "继续吧", "接着吧"):
        return False
    return bool(_RESUME_RE.match(t))


def is_continue_next_phrase(text: str) -> bool:
    """活跃做菜时这些说法保持旧语义「下一步」，不当成恢复旧会话。"""
    t = _prep(text)
    return t in _CONTINUE_NEXT_PHRASES


def is_restart_request(text: str) -> bool:
    """「从头开始 / 重新开始 / 重新做 / 重来」= 显式从头做，不是恢复。"""
    t = _prep(text)
    if not t:
        return False
    return bool(_RESTART_RE.match(t))


def is_resume_dismiss_request(text: str) -> bool:
    """「不继续了 / 清掉上次的」= 丢弃续做提议（不动偏好，不静默停当前做菜）。"""
    t = _prep(text)
    if not t:
        return False
    return bool(_DISMISS_RE.match(t))