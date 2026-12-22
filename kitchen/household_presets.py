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

import json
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


def load_active(data_dir: str | Path) -> dict | None:
    """读当前生效的家庭配置；缺失/坏文件返回 None（不阻断启动）。"""
    obj = _read_json(Path(data_dir) / HOUSEHOLD_FILE)
    if not obj or not obj.get("active"):
        return None
    active = obj.get("active")
    if isinstance(active, dict) and active.get("id") in PRESETS:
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
        "note": "下次启动 App 读取安全宽限/休眠参数；管理台模拟器即时生效",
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
    return {
        "preset_id": active.get("id"),
        "label": active.get("label"),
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
        "voice": voice,
    }