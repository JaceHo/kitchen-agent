#!/usr/bin/env python3
"""家庭场景预设：一键写入营养成员 / 忌口 / 音色 / 安全宽限 / 休眠参数。

面向「1 分钟换一个家庭」的演示与真实使用（学竞品行业预设，但不做伪配置）：
- 每个预设都是一组**真正会被运行链路读取**的参数：
  * `diet_profile.json` ← 通过 `DietMemory.save_profile()` 写入成员；
  * `resume.json.preferences` ← 通过 `continuity` 写入忌口（保留做菜进度）；
  * `household.json` ← 音色、安全宽限、休眠参数；`board_run` 启动时读；
- 应用前自动保存 `household_prev.json` 快照（原预设 + 原 diet_profile +
  原 preferences），管理台「恢复上一套」可回滚；
- 写入均为原子写 + 0600（复用 DietMemory / continuity 的落盘实现）；
- 不碰做菜进度快照的 cook 字段，不清饮食日志/审计链。
"""
from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import time
from pathlib import Path

from . import continuity, diet_memory, nutrition_data as nd, voice_profiles

HOUSEHOLD_FILE = "household.json"
BACKUP_FILE = "household_prev.json"
PROFILE_FILE = diet_memory.DEFAULT_PROFILE_NAME
RESUME_FILE = continuity.DEFAULT_FILENAME

_VOICE = {
    mode: dict(voice_profiles.DEFAULT_PROFILES[mode]) for mode in ("patrol", "recipe")
}

PRESETS: dict[str, dict] = {
    "family3": {
        "id": "family3",
        "label": "3 口之家",
        "tagline": "夫妻 + 学龄孩子 · 默认少辣",
        "members": ["adult_male", "adult_female", "school_child"],
        "avoid_tags": ["辣"],
        "avoid_ingredients": [],
        "voice": _VOICE,
        "safety": {
            "stove_hot_threshold": 0.5,
            "person_grace_sec": 60.0,
            "away_return_grace_sec": 30.0,
            "ack_sec": 90.0,
        },
        "power": {"idle_dim_sec": 30.0, "idle_sleep_sec": 90.0},
    },
    "elder": {
        "id": "elder",
        "label": "有老人",
        "tagline": "老人 + 成年家人 · 更短离灶宽限",
        "members": ["older_adult", "adult_general"],
        "avoid_tags": [],
        "avoid_ingredients": [],
        "voice": _VOICE,
        "safety": {
            "stove_hot_threshold": 0.5,
            "person_grace_sec": 45.0,
            "away_return_grace_sec": 25.0,
            "ack_sec": 90.0,
        },
        "power": {"idle_dim_sec": 30.0, "idle_sleep_sec": 90.0},
    },
    "kids": {
        "id": "kids",
        "label": "亲子",
        "tagline": "大人 + 学龄孩子 · 默认少辣，更快省电",
        "members": ["adult_general", "school_child"],
        "avoid_tags": ["辣"],
        "avoid_ingredients": [],
        "voice": _VOICE,
        "safety": {
            "stove_hot_threshold": 0.5,
            "person_grace_sec": 60.0,
            "away_return_grace_sec": 30.0,
            "ack_sec": 90.0,
        },
        "power": {"idle_dim_sec": 20.0, "idle_sleep_sec": 60.0},
    },
    "solo": {
        "id": "solo",
        "label": "独居",
        "tagline": "一人食 · 更快休眠，短宽限",
        "members": ["adult_general"],
        "avoid_tags": [],
        "avoid_ingredients": [],
        "voice": _VOICE,
        "safety": {
            "stove_hot_threshold": 0.5,
            "person_grace_sec": 45.0,
            "away_return_grace_sec": 20.0,
            "ack_sec": 90.0,
        },
        "power": {"idle_dim_sec": 20.0, "idle_sleep_sec": 60.0},
    },
    "demo": {
        "id": "demo",
        "label": "演示",
        "tagline": "评委演示 · 15s 离开宽限，快速看到升级链",
        "members": ["adult_general", "adult_female"],
        "avoid_tags": [],
        "avoid_ingredients": [],
        "voice": _VOICE,
        "safety": {
            "stove_hot_threshold": 0.5,
            "person_grace_sec": 30.0,
            "away_return_grace_sec": 15.0,
            "ack_sec": 90.0,
        },
        "power": {"idle_dim_sec": 15.0, "idle_sleep_sec": 45.0},
    },
}

PRESET_ORDER = ("family3", "elder", "kids", "solo", "demo")
CUSTOM_ID = "custom"

DEFAULT_SAFETY = {
    "stove_hot_threshold": 0.5,
    "person_grace_sec": 60.0,
    "away_return_grace_sec": 30.0,
    "ack_sec": 90.0,
}
DEFAULT_POWER = {"idle_dim_sec": 30.0, "idle_sleep_sec": 90.0}


def _now(now: float | None) -> float:
    return float(time.time() if now is None else now)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def _read_json(path: Path) -> dict | None:
    raw = _read_bytes(path)
    if not raw:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _member_labels(members) -> list[str]:
    out = []
    for m in members or []:
        prof = nd.PROFILES.get(str(m))
        if prof:
            out.append(str(prof.get("label") or m))
    return out


def _public_preset(preset: dict) -> dict:
    p = json.loads(json.dumps(preset, ensure_ascii=False))
    p["member_labels"] = _member_labels(p.get("members"))
    p["voice_labels"] = {
        "patrol": p["voice"]["patrol"]["label"],
        "recipe": p["voice"]["recipe"]["label"],
    }
    return p


def list_presets() -> list[dict]:
    return [_public_preset(PRESETS[k]) for k in PRESET_ORDER]


def get_preset(key: str) -> dict | None:
    raw = PRESETS.get(str(key or "").strip().lower())
    return _public_preset(raw) if raw else None


def _valid_active(active) -> bool:
    if not isinstance(active, dict):
        return False
    aid = active.get("id")
    if aid in PRESETS:
        return True
    # 管理台「硬件状态与参数」里直接微调后保存的是 id=custom；仍必须是
    # 非空字符串且带 custom 标记，坏文件/臆造 id 仍拒绝。
    return isinstance(aid, str) and bool(aid.strip()) and active.get("custom") is True


def load_active(data_dir: str | Path) -> dict | None:
    """读当前生效的家庭配置；缺失/坏文件返回 None（不阻断启动）。"""
    obj = _read_json(Path(data_dir) / HOUSEHOLD_FILE)
    if not obj or not obj.get("active"):
        return None
    active = obj.get("active")
    if _valid_active(active):
        return active
    return None


def has_backup(data_dir: str | Path) -> bool:
    return (Path(data_dir) / BACKUP_FILE).is_file()


def current_state(data_dir: str | Path) -> dict:
    """管理台展示：当前 active 预设 + 真实档案成员 + 当前偏好 + 可恢复标记。"""
    d = Path(data_dir)
    active = load_active(d)
    profile = _read_json(d / PROFILE_FILE) or {}
    resume = continuity.load_resume(d / RESUME_FILE) or {}
    prefs = resume.get("preferences") if isinstance(resume, dict) else {}
    members = profile.get("members") if isinstance(profile.get("members"), list) else []
    return {
        "active": active,
        "members": members,
        "member_labels": _member_labels(members),
        "preferences": prefs if isinstance(prefs, dict) else {"tags": [], "ingredients": []},
        "has_backup": has_backup(d),
        "backup_preview": _backup_preview(d),
    }


def _backup_preview(d: Path) -> dict | None:
    obj = _read_json(d / BACKUP_FILE)
    if not obj:
        return None
    prev = None
    raw = obj.get("household_raw")
    if raw:
        try:
            prev = json.loads(str(raw))
        except (TypeError, json.JSONDecodeError):
            prev = None
    active = prev.get("active") if isinstance(prev, dict) else None
    return {
        "saved_at": obj.get("saved_at"),
        "label": (active or {}).get("label") or "板端默认参数（无预设）",
        "preset_id": (active or {}).get("id"),
    }


def preview(data_dir: str | Path, key: str) -> dict:
    """不改盘：返回应用后的变更摘要，供管理台「预览」与测试。"""
    preset = PRESETS.get(str(key or "").strip().lower())
    if preset is None:
        raise KeyError(f"未知场景预设：{key!r}")
    d = Path(data_dir)
    cur = current_state(d)
    active = cur.get("active") or {}
    return {
        "preset": _public_preset(preset),
        "current": cur,
        "changes": {
            "members": {
                "from": cur.get("members") or [],
                "from_labels": cur.get("member_labels") or [],
                "to": list(preset["members"]),
                "to_labels": _member_labels(preset["members"]),
            },
            "avoid_tags": {
                "from": list((cur.get("preferences") or {}).get("tags") or []),
                "to": list(preset["avoid_tags"]),
            },
            "avoid_ingredients": {
                "from": list((cur.get("preferences") or {}).get("ingredients") or []),
                "to": list(preset["avoid_ingredients"]),
            },
            "voice": {
                "from": (active.get("voice") if isinstance(active, dict) else None),
                "to": preset["voice"],
            },
            "safety": {
                "from": (active.get("safety") if isinstance(active, dict) else None),
                "to": preset["safety"],
            },
            "power": {
                "from": (active.get("power") if isinstance(active, dict) else None),
                "to": preset["power"],
            },
        },
    }


def _write_resume_preferences(path: Path, avoid_tags, avoid_ingredients) -> None:
    """只更新 resume.json 的 preferences，保留 cook/dishes/pool 等做菜进度。"""
    current = continuity.load_resume(path)
    prefs = {"tags": list(avoid_tags or []), "ingredients": list(avoid_ingredients or [])}
    if isinstance(current, dict):
        updated = continuity.with_preferences(current, prefs)
    else:
        updated = continuity.build_state(preferences=prefs)
    continuity.save_resume(path, updated)


def _snapshot_before_write(d: Path, ts: float) -> None:
    """写 household/diet/resume 前快照三份原始字节，供管理台「恢复上一套」。"""
    prev_household_raw = _read_bytes(d / HOUSEHOLD_FILE)
    prev_profile_raw = _read_bytes(d / PROFILE_FILE)
    prev_resume = continuity.load_resume(d / RESUME_FILE)
    prev_resume_raw = _read_bytes(d / RESUME_FILE)
    backup = {
        "version": 1,
        "saved_at": ts,
        "household_raw": (prev_household_raw.decode("utf-8")
                          if prev_household_raw else None),
        "diet_profile_raw": (prev_profile_raw.decode("utf-8")
                             if prev_profile_raw else None),
        "resume_raw": (prev_resume_raw.decode("utf-8")
                       if prev_resume_raw and prev_resume is not None else None),
        "had_household": prev_household_raw is not None,
        "had_diet_profile": prev_profile_raw is not None,
        "had_resume": prev_resume is not None,
    }
    _atomic_write(d / BACKUP_FILE, json.dumps(backup, ensure_ascii=False,
                                              indent=2).encode("utf-8"))


def apply_preset(data_dir: str | Path, key: str, *, now: float | None = None) -> dict:
    """一键应用场景预设；先快照再写 diet_profile / resume.preferences / household。

    返回 `{ok, active, saved, backup, preview}`；失败抛异常并由调用方转成 4xx/5xx
    （不留下半写文件：单文件原子写，顺序为 backup -> profile -> prefs -> household）。
    """
    preset = PRESETS.get(str(key or "").strip().lower())
    if preset is None:
        raise KeyError(f"未知场景预设：{key!r}")
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    ts = _now(now)
    _snapshot_before_write(d, ts)

    # 1) 营养成员：走 DietMemory 既有原子写 + 0600
    dm = diet_memory.DietMemory(log_path=d / diet_memory.DEFAULT_LOG_NAME,
                                profile_path=d / PROFILE_FILE)
    saved_members = dm.set_members(preset["members"])

    # 2) 忌口：写入 resume.json 的 preferences（不碰 cook 进度）
    _write_resume_preferences(d / RESUME_FILE, preset["avoid_tags"],
                              preset["avoid_ingredients"])

    # 3) 音色 / 安全宽限 / 休眠：household.json（board_run 启动时读取）
    active = {
        "id": preset["id"],
        "label": preset["label"],
        "tagline": preset["tagline"],
        "members": list(saved_members),
        "avoid_tags": list(preset["avoid_tags"]),
        "avoid_ingredients": list(preset["avoid_ingredients"]),
        "voice": json.loads(json.dumps(preset["voice"], ensure_ascii=False)),
        "safety": dict(preset["safety"]),
        "power": dict(preset["power"]),
        "applied_at": ts,
        "note": "管理台模拟器即时生效；板端 App 运行中自动热更新安全宽限/休眠/音色（约 1–2 秒）",
    }
    _atomic_write(d / HOUSEHOLD_FILE,
                  json.dumps({"version": 1, "active": active},
                             ensure_ascii=False, indent=2).encode("utf-8"))
    return {
        "ok": True,
        "active": active,
        "saved": {
            "profile": str(d / PROFILE_FILE),
            "preferences": str(d / RESUME_FILE),
            "household": str(d / HOUSEHOLD_FILE),
        },
        "backup": True,
        "preview": preview(d, preset["id"]),
    }


def _num_in_range(value, label: str, lo: float, hi: float, unit: str = "") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label}请填写数字")
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label}请填写数字") from None
    if not math.isfinite(v):
        raise ValueError(f"{label}请填写有效数字")
    if v < lo or v > hi:
        raise ValueError(f"{label}需在 {lo:g}{unit} 到 {hi:g}{unit} 之间")
    return float(v)


def default_hardware_settings() -> dict:
    return {
        "safety": dict(DEFAULT_SAFETY),
        "power": dict(DEFAULT_POWER),
        "voice": {m: dict(voice_profiles.DEFAULT_PROFILES[m])
                  for m in ("patrol", "recipe")},
    }


def save_hardware_settings(data_dir: str | Path, payload: dict | None = None, *,
                           now: float | None = None) -> dict:
    """保存管理台「硬件状态与参数」的手动调整（安全阈值 / 闲时省电 / 音色）。

    - 只写 `household.json` 的 active 参数，不改营养成员/忌口/做菜进度；
    - `id=custom` + `custom=True`；保留 base_id/base_label 作为来源说明；
    - 写前快照 `household_prev.json`，管理台「恢复上一套」可回滚；
    - 参数域校验全部返回中文业务错误，由 HTTP 层转 400；
    - 板端 `board_run` 已设置 `KITCHEN_HOUSEHOLD_DIR`，运行中的 App 检测文件
      变化后会热更新状态机阈值 / 闲时省电，音色下一次 TTS 直接读取新选择。
    """
    body = payload if isinstance(payload, dict) else {}
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    ts = _now(now)
    existing = load_active(d)
    cur = runtime_settings(d)

    if body.get("reset"):
        new_safety = dict(DEFAULT_SAFETY)
        new_power = dict(DEFAULT_POWER)
        new_voice = {m: copy.deepcopy(voice_profiles.DEFAULT_PROFILES[m])
                     for m in ("patrol", "recipe")}
    else:
        s_in = body.get("safety") if isinstance(body.get("safety"), dict) else {}
        old_s = cur["safety"]
        stove = _num_in_range(s_in.get("stove_hot_threshold", old_s["stove_hot_threshold"]),
                              "灶热阈值", 0.05, 1.0)
        home_g = _num_in_range(s_in.get("person_grace_sec", old_s["person_grace_sec"]),
                               "在家宽限", 5.0, 600.0, " 秒")
        away_g = _num_in_range(s_in.get("away_return_grace_sec", old_s["away_return_grace_sec"]),
                               "离开厨房宽限", 5.0, 600.0, " 秒")
        ack = _num_in_range(s_in.get("ack_sec", old_s["ack_sec"]),
                            "确认时长", 15.0, 600.0, " 秒")
        new_safety = {
            "stove_hot_threshold": round(stove, 3),
            "person_grace_sec": round(home_g, 1),
            "away_return_grace_sec": round(away_g, 1),
            "ack_sec": round(ack, 1),
        }

        p_in = body.get("power") if isinstance(body.get("power"), dict) else {}
        old_p = cur["power"]
        dim = _num_in_range(p_in.get("idle_dim_sec", old_p["idle_dim_sec"]),
                            "降亮时间", 0.0, 600.0, " 秒")
        sleep = _num_in_range(p_in.get("idle_sleep_sec", old_p["idle_sleep_sec"]),
                              "熄屏时间", 0.0, 1800.0, " 秒")
        if sleep > 0 and dim > sleep:
            raise ValueError("降亮时间不能晚于熄屏时间，请调小降亮或调大熄屏")
        if sleep <= 0:
            # 与板端一致：熄屏关闭时闲时省电整体关闭，降亮也归零，避免界面显示假生效
            dim = 0.0
        new_power = {"idle_dim_sec": round(dim, 1), "idle_sleep_sec": round(sleep, 1)}

        v_in = body.get("voice") if isinstance(body.get("voice"), dict) else {}
        old_v = cur["voice"]
        new_voice = {}
        for mode, label in (("patrol", "巡检音色"), ("recipe", "菜谱音色")):
            raw = v_in.get(mode, v_in.get(f"{mode}_id"))
            if isinstance(raw, dict):
                raw = raw.get("id")
            if raw in (None, ""):
                saved = old_v.get(mode) if isinstance(old_v.get(mode), dict) else {}
                vid = str(saved.get("id") or voice_profiles.DEFAULT_PROFILES[mode]["id"])
            else:
                vid = str(raw).strip()
            opt = voice_profiles.find_voice_option(mode, vid)
            if opt is None:
                raise ValueError(f"{label}请选择列表里的选项")
            new_voice[mode] = voice_profiles.voice_selection_from_option(mode, opt["id"])

    _snapshot_before_write(d, ts)

    profile = _read_json(d / PROFILE_FILE) or {}
    resume = continuity.load_resume(d / RESUME_FILE) or {}
    prefs = resume.get("preferences") if isinstance(resume, dict) else {}
    if existing:
        active = copy.deepcopy(existing)
        base_label = str(active.get("base_label") or active.get("label") or "默认参数")
        base_id = active.get("base_id") or active.get("id")
    else:
        members = profile.get("members") if isinstance(profile.get("members"), list) else []
        prefs = prefs if isinstance(prefs, dict) else {}
        active = {
            "members": list(members),
            "avoid_tags": list(prefs.get("tags") or []),
            "avoid_ingredients": list(prefs.get("ingredients") or []),
        }
        base_label = "默认参数"
        base_id = None
    active.update({
        "id": CUSTOM_ID,
        "label": "自定义",
        "custom": True,
        "base_id": base_id,
        "base_label": base_label,
        "tagline": f"在「{base_label}」基础上手动微调安全阈值 / 省电 / 音色",
        "voice": copy.deepcopy(new_voice),
        "safety": new_safety,
        "power": new_power,
        "applied_at": existing.get("applied_at") if existing else ts,
        "updated_at": ts,
        "note": "管理台保存；板端 App 运行中自动热更新（约 1–2 秒生效）",
    })
    _atomic_write(d / HOUSEHOLD_FILE,
                  json.dumps({"version": 1, "active": active},
                             ensure_ascii=False, indent=2).encode("utf-8"))
    return {
        "ok": True,
        "active": active,
        "settings": runtime_settings(d),
        "saved": {"household": str(d / HOUSEHOLD_FILE)},
        "backup": True,
    }


def restore_previous(data_dir: str | Path, *, now: float | None = None) -> dict:
    """恢复上一次 apply 之前的预设 / 营养成员 / 忌口；吃菜进度不丢。"""
    d = Path(data_dir)
    backup = _read_json(d / BACKUP_FILE)
    if not backup:
        raise FileNotFoundError("没有可恢复的上一套预设")
    # 1) household
    if backup.get("household_raw"):
        _atomic_write(d / HOUSEHOLD_FILE, str(backup["household_raw"]).encode("utf-8"))
    else:
        try:
            (d / HOUSEHOLD_FILE).unlink(missing_ok=True)
        except OSError:
            pass
    # 2) diet_profile
    if backup.get("diet_profile_raw"):
        _atomic_write(d / PROFILE_FILE, str(backup["diet_profile_raw"]).encode("utf-8"))
    else:
        try:
            (d / PROFILE_FILE).unlink(missing_ok=True)
        except OSError:
            pass
    # 3) preferences：只覆盖 preferences，保留当前 cook
    prev_resume = None
    raw_resume = backup.get("resume_raw")
    if raw_resume:
        try:
            prev_resume = continuity.normalize_state(json.loads(str(raw_resume)))
        except (json.JSONDecodeError, TypeError, ValueError):
            prev_resume = None
    prefs = ((prev_resume or {}).get("preferences")
             or {"tags": [], "ingredients": []})
    current = continuity.load_resume(d / RESUME_FILE)
    if continuous_has_cook(current):
        continuity.save_resume(d / RESUME_FILE,
                               continuity.with_preferences(current, prefs))
    elif backup.get("had_resume") and prev_resume is not None:
        continuity.save_resume(d / RESUME_FILE, prev_resume)
    elif not backup.get("had_resume"):
        # apply 之前不存在 resume.json：若当前也没有做菜进度则清理，避免留空文件
        try:
            (d / RESUME_FILE).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        (d / BACKUP_FILE).unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True, "restored": True, "current": current_state(d)}


def continuous_has_cook(resume) -> bool:
    return bool(isinstance(resume, dict) and resume.get("cook"))


def runtime_settings(data_dir: str | Path) -> dict:
    """给 `board_run` / 模拟器读取的生效参数（带默认兜底）。"""
    active = load_active(data_dir) or {}
    safety = active.get("safety") if isinstance(active.get("safety"), dict) else {}
    power = active.get("power") if isinstance(active.get("power"), dict) else {}
    voice = active.get("voice") if isinstance(active.get("voice"), dict) else {}
    resolved_voice = {}
    for m in ("patrol", "recipe"):
        saved = voice.get(m) if isinstance(voice.get(m), dict) else {}
        merged = copy.deepcopy(voice_profiles.DEFAULT_PROFILES[m])
        merged.update({k: saved[k] for k in ("id", "label", "gender", "instruction",
                                            "reference_audio") if k in saved})
        resolved_voice[m] = merged
    return {
        "preset_id": active.get("id"),
        "label": active.get("label"),
        "custom": bool(active.get("custom")),
        "base_label": active.get("base_label"),
        "safety": {
            "stove_hot_threshold": float(safety.get("stove_hot_threshold", 0.5)),
            "person_grace_sec": float(safety.get("person_grace_sec", 60.0)),
            "away_return_grace_sec": float(safety.get("away_return_grace_sec", 30.0)),
            "ack_sec": float(safety.get("ack_sec", 90.0)),
        },
        "power": {
            "idle_dim_sec": float(power.get("idle_dim_sec", 30.0)),
            "idle_sleep_sec": float(power.get("idle_sleep_sec", 90.0)),
        },
        "voice": resolved_voice,
    }
