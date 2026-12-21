#!/usr/bin/env python3
"""pytest 在 dev 全 mimic 下的「智能服务计划」。

两级按需，避免普通 `pytest` 不分青红皂白只拉 VLM 或一次驻留三个大模型：

- `prestart_services`（collection 前）：只有选中了 import 期就探测 `:8081` 的
  LIVE 用例文件（或整目录收集）才预启动 vlm；只跑 `test_dev_mimic_full.py`
  时不在 collection 前拉起任何服务，交给 `item_services` 按用例拉起。
- `item_services`（单个用例 setup 前）：按用例名精确决定需要哪个本机服务，
  用完即释放；voice 只预加载 ASR（TTS 按需），omni 仅全模态用例才拉。

用户显式设置 `KITCHEN_TEST_SERVICES`（如 `vlm voice omni`）时完全尊重，不走 auto。
"""
from __future__ import annotations

from pathlib import PurePosixPath

# 这些测试文件在 import/collection 阶段用 socket 探测 :8081（LIVE skipif）
# 或直接要求 verify_env dev 可连本机 VLM，因此必须在 collection 前先起 vlm。
VLM_LIVE_FILES = frozenset({
    "test_z_delivery.py",
    "test_q_ops.py",
    "test_dev_mode_round.py",
    "test_user_journeys.py",
    "test_devious_edges.py",
})

# 全 mimic 端到端文件：不同用例需要不同本机服务，按用例名精确匹配。
MIMIC_TEST_FILE = "test_dev_mimic_full.py"

SERVICES = ("vlm", "voice", "omni")


def _split_arg(arg: str) -> str:
    """把 `tests/a.py::test_x` / `tests/a.py::Cls::test_x` 归一成文件路径。"""
    return str(arg or "").split("::", 1)[0].replace("\\", "/")


def _explicit_services(explicit: str | None) -> list[str]:
    out: list[str] = []
    for part in str(explicit or "").replace(",", " ").split():
        name = part.strip().lower()
        if not name:
            continue
        if name == "all":
            names = list(SERVICES)
        elif name in SERVICES:
            names = [name]
        else:
            continue
        for n in names:
            if n not in out:
                out.append(n)
    return out


def prestart_services(*, args: list[str] | None = None, keyword: str = "",
                      mimic: bool = True, explicit: str | None = None) -> list[str]:
    """collection 前需要预先拉起的本机服务列表。

    - 显式 `explicit`（非空且非 auto）→ 原样规范化返回（旧语义，整场保持）；
    - mimic=False（显式退出全 mimic）→ 旧默认只拉 vlm；
    - mimic=True（默认）→ auto：
      * 整目录/未指定路径：默认预拉 vlm（满足 LIVE import 期探测）；
      * 仅选中 `test_dev_mimic_full.py`：返回 []，由用例级按需；
      * 选中含 VLM LIVE 的文件：["vlm"]；纯单测文件：[]。
    """
    exp = str(explicit or "").strip().lower()
    if exp and exp != "auto":
        return _explicit_services(exp)
    if not mimic:
        return ["vlm"]

    sel = [_split_arg(a) for a in (args or []) if str(a or "").strip()]
    if not sel:
        # pytest 未显式给路径（默认全量收集）
        return ["vlm"]

    if all(PurePosixPath(p).name == MIMIC_TEST_FILE for p in sel):
        # 该文件在 import 期不探测服务；由 item_services 按用例精确拉起
        return []

    kw = str(keyword or "").lower().strip()
    # 目录/全量收集但 -k 明确只看 mimic 的非 VLM 用例：不必预拉 vlm
    if kw and any(t in kw for t in ("local_omni", "virtual_mic", "voxcpm")) \
            and "vlm" not in kw and "live" not in kw and "smoke" not in kw:
        broad = any(not p.endswith(".py") for p in sel)
        if broad and not any(PurePosixPath(p).name in VLM_LIVE_FILES for p in sel):
            return []

    for p in sel:
        if not p.endswith(".py"):
            # 目录或路径片段：整目录默认含 VLM LIVE 用例
            return ["vlm"]
        if PurePosixPath(p).name in VLM_LIVE_FILES:
            return ["vlm"]
    return []


def item_services(file_name: str, item_name: str, *, live_tts: bool = False) -> list[str]:
    """单个用例需要按需拉起的本机服务（用完即释放）。"""
    fname = PurePosixPath(str(file_name or "").replace("\\", "/")).name
    name = str(item_name or "").lower()
    if fname == MIMIC_TEST_FILE:
        if "virtual_mic" in name:
            return ["voice"]
        if "local_vlm" in name:
            return ["vlm"]
        if "live_voxcpm2" in name:
            return ["voice"] if live_tts else []
        if "voxcpm2" in name:
            return []  # 48k 输出夹具捕获：无需加载模型
        if "local_omni" in name:
            return ["omni"]
        return []
    # VLM LIVE 文件已在 collection 前预拉；其余纯单测默认零服务
    return []