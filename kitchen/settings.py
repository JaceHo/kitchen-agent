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

import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlparse, urlsplit, urlunsplit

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
    name = (str(profile_name).strip().lower() or profile()
            if profile_name is not None and profile_name != ""
            else profile())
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
    """展开 ${VAR} / ${VAR:-default}（支持嵌套默认值）；非字符串原样返回。"""
    if not isinstance(value, str):
        return value
    out: list[str] = []
    i, n = 0, len(value)
    while i < n:
        if value.startswith("${", i):
            depth = 1
            j = i + 2
            while j < n and depth:
                if value.startswith("${", j):
                    depth += 1
                    j += 2
                elif value[j] == "}":
                    depth -= 1
                    j += 1
                else:
                    j += 1
            if depth:                     # 未闭合：原样保留
                out.append(value[i])
                i += 1
                continue
            inner = value[i + 2:j - 1]
            # bash 语义：`:-` = 未设或空都回落默认；`${VAR}` = 未设为空串
            name, sep, dflt = inner.partition(":-")
            v = os.environ.get(name)
            if sep and not v:
                out.append(_expand(dflt))
            else:
                out.append(v or "")
            i = j
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def require(key: str, profile_name: str | None = None) -> str:
    """必须存在的配置（供密钥类必填项），缺失即报错（fail fast）。"""
    v = get(key, None, profile_name)
    if v is None or v == "":
        raise SystemExit(f"环境 {profile_name or profile()} 缺少必填配置：{key}")
    return v


def model_endpoint(default: str | None = None) -> str:
    """模型端点解析（防「mimic 冒充」陷阱）：

    qa/prod 必须显式配置（`MAP_API_BASE` 等注入），**不允许**静默回落到 dev 的
    本地 llama.cpp 端点——否则验证报绿的环境根本不是真链路（2026-12-18 探针 A 修）。
    dev 允许用旧常量兜底（仅 dev，且必须显式传 default）。
    """
    api = get("model.api_base")
    if api:
        return api
    if profile() == "dev" and default:
        return default
    raise SystemExit(
        f"环境 {profile()} 未配置 model.api_base（如 MAP_API_BASE 未注入）——"
        f"拒绝用 dev 端点冒充，请显式传参或补配置")


# ---- MAP（platform.modelbest.cn / api.modelbest.cn）接入支持 ----
# 官方文档：Base URL = https://api.modelbest.cn/v1，请求头
# Authorization: Bearer <个人 API Key>；个人程序用个人 Key（设备扫码绑定的
# 凭证是给预装应用和 O5 Harness 的，不能拿来给脚本直连）。
# Key 只从环境变量读，绝不写进仓库/配置：MAP_API_KEY 优先，兼容官方文档的
# MODELBEST_API_KEY。
def model_api_key() -> str:
    return (os.environ.get("MAP_API_KEY")
            or os.environ.get("MODELBEST_API_KEY") or "").strip()


def is_local_endpoint(url: str | None) -> bool:
    """本机/局域网端点判定：回环、私有网段、链路本地、*.local 都算本地。"""
    if not url:
        return False
    try:
        host = (urlparse(str(url)).hostname or "").strip().lower().rstrip(".")
    except Exception:
        return False
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        pass
    # 探针 J5：局域网短主机名（http://jetson:8081、http://kitchen-board:8081）
    # 没有点、又不是 localhost，旧实现误判为远程 → api_headers 把云端
    # MAP_API_KEY 的 Bearer 头发给了局域网板子。单标签主机名只可能是内网名。
    return host == "localhost" or host.endswith(".local") or "." not in host


def api_headers(api: str | None = None) -> dict:
    """模型请求头：只有给远程模型端点才带 Bearer；本机/局域网端点绝不外送 Key。

    dev_setup 会加载 map.env（为了 qa 校验），若 dev 仍打本机 llama.cpp，
    旧实现把 MAP_API_KEY 也塞进请求头发给 :8081——密钥无谓暴露在本机日志里。
    api 省略（旧调用口径）保持带 Key，兼容显式自管请求头的调用方。
    """
    headers = {"Content-Type": "application/json"}
    key = model_api_key()
    if key and not is_local_endpoint(api):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _api_url(api: str, path_fn) -> str:
    """只改 URL 的 path，保留查询串/片段（如网关 ?api-version=… 不能拼坏）。"""
    parts = urlsplit(str(api or "").strip())
    path = path_fn(parts.path.rstrip("/"))
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def chat_completions_url(api: str) -> str:
    """把用户填的 base 归一成 chat/completions 完整端点。

    官方给的是 base（.../v1），本地历史配置是完整端点（.../v1/chat/completions）；
    两种口径都认，避免 qa 直接 POST 到 /v1 吃 404（也不 /v1/v1 双拼）。
    带 query/fragment 的网关 URL 保留查询串，路径只补在 path 上。
    """
    def _path(path: str) -> str:
        if path.endswith("/chat/completions"):
            return path
        if path.endswith("/v1"):
            return path + "/chat/completions"
        return path + "/v1/chat/completions"

    return _api_url(api, _path)


def models_url(api: str) -> str:
    """同一口径推出 /v1/models 验权地址（同样保留 query/fragment）。"""
    def _path(path: str) -> str:
        if path.endswith("/models"):
            return path
        if path.endswith("/chat/completions"):
            return path[:-len("/chat/completions")] + "/models"
        if path.endswith("/v1"):
            return path + "/models"
        return path + "/v1/models"

    return _api_url(api, _path)
