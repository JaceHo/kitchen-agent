#!/usr/bin/env python3
"""环境配置加载器：KITCHEN_ENV=dev|qa|prod → env/<profile>.yaml。

三环境（2026-12-18 立，见 docs/ENVIRONMENTS.md）：
- dev  = Mac 本机模仿（真模型本地推理、夹具帧当相机、console sink、不推送）
- qa   = 松果CAM 实机演进（真实外设、判定走官方 MAP API、推送上线）
- prod = 评审演示冻结（阈值/口径锁定、禁 OTA、断网降级显式）

纪律：所有读取点仍可显式传参（向后兼容）；未传参时按当前 profile 取值，
再回落到旧常量/环境变量。支持 ${VAR} / ${VAR:-default} 展开，密钥只走环境变量。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ENV_DIR = ROOT / "env"
VALID_PROFILES = ("dev", "qa", "prod")
_cache: dict[str, dict] = {}


def profile() -> str:
    p = os.environ.get("KITCHEN_ENV", "dev").strip().lower()
    if p not in VALID_PROFILES:
        raise SystemExit(
            f"KITCHEN_ENV={p!r} 非法，可选：{'/'.join(VALID_PROFILES)}")
    return p


def load(profile_name: str | None = None) -> dict:
    name = profile_name or profile()
    if name not in _cache:
        path = ENV_DIR / f"{name}.yaml"
        if not path.exists():
            raise SystemExit(f"缺环境配置：{path}")
        _cache[name] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return _cache[name]


def get(key: str, default=None, profile_name: str | None = None):
    """点分路径取值（如 'model.api_base'）；找不到返回 default。"""
    node = load(profile_name)
    for part in key.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return default
    return _expand(node)


def _expand(value):
    """展开 ${VAR} / ${VAR:-default}；非字符串原样返回。"""
    if not isinstance(value, str):
        return value

    def sub(m: re.Match) -> str:
        name, _, dflt = m.group(1).partition(":-")
        return os.environ.get(name, dflt)

    return re.sub(r"\$\{([^}]+)\}", sub, value)


def require(key: str, profile_name: str | None = None) -> str:
    """必须存在的配置（供密钥类必填项），缺失即报错（fail fast）。"""
    v = get(key, None, profile_name)
    if v is None or v == "":
        raise SystemExit(f"环境 {profile_name or profile()} 缺少必填配置：{key}")
    return v
