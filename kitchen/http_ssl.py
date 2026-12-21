#!/usr/bin/env python3
"""HTTPS CA bundle 兜底：避免板端 Python 默认 verify path 缺 cert.pem 时全链路失联。

现象（2026-12-21 松果CAM 实测）：`ssl.get_default_verify_paths()` 指向
`/usr/lib/ssl/cert.pem`（不存在）和 `/usr/lib/ssl/certs`（hash 目录可能为空），
launcher 进程里 `urllib.request.urlopen()` 调 MAP Vision/TTS 全部报
`CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`；
没有异常上抛，而是被上层当成「视觉判定失败」和「TTS 失败 → 蜂鸣兜底」，
现场表现就是切页只「滴」一声、巡检全是「判定失败（URLError）」。

做法：进程启动最早阶段（`kitchen/__init__.py`）选一个真实存在的 CA bundle，
通过 `SSL_CERT_FILE` 交给 OpenSSL/Python 默认 context；不修改任何代码调用点，
因此所有现有请求与测试里的 monkeypatch 都保持原口径。已显式设置且可用的
`SSL_CERT_FILE` 永远优先，不覆盖运维/用户配置。
"""
from __future__ import annotations

import os
from pathlib import Path

# 常见发行版 / 嵌入式 Linux 的 CA bundle 路径（按可信度排序）
DEFAULT_CANDIDATES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
    "/usr/lib/ssl/cert.pem",
    "/etc/ssl/openssl/cert.pem",
)


def _is_usable_file(path: str | os.PathLike | None) -> bool:
    try:
        p = Path(str(path)).expanduser()
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def ensure_ca_bundle(*, candidates=None) -> str | None:
    """确保进程有可用的 `SSL_CERT_FILE`，返回最终采用的路径（找不到返回 None）。

    - 已有且存在的 `SSL_CERT_FILE` → 原样尊重；
    - 否则依次尝试 certifi（若安装）与系统 bundle 列表；
    - 找到后写入 `os.environ["SSL_CERT_FILE"]`（供后续 OpenSSL 默认 context 使用）。
    """
    current = os.environ.get("SSL_CERT_FILE", "").strip()
    if current and _is_usable_file(current):
        return current

    probe: list[str] = []
    if candidates is None:
        try:
            import certifi  # type: ignore
            where = getattr(certifi, "where", None)
            if callable(where):
                probe.append(str(where()))
        except Exception:  # noqa: BLE001 — certifi 可选
            pass
        probe.extend(DEFAULT_CANDIDATES)
    else:
        # 显式 candidates 时按给定顺序（测试/特殊部署可精确定位 bundle）
        probe.extend(str(item) for item in candidates)
    # 当前 env 指向坏路径：放在最后仅用于「至少比空好」的兜底判断
    if current:
        probe.append(current)

    for cand in probe:
        if _is_usable_file(cand):
            os.environ["SSL_CERT_FILE"] = str(cand)
            return str(cand)
    return current or None