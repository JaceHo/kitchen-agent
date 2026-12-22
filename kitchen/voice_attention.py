#!/usr/bin/env python3
"""边端语音注意力门控（极简、确定性、无模型依赖）。

SOTA 边端常驻监听第一层：环境声必须沉默，只有「定向输入」才进入修复/生成式链路。
本模块只负责识别并剥离唤醒词；命令/上下文问答的确定性判定仍由
`cooking.parse_command` 与 `recipe_qa` 承担。
"""
from __future__ import annotations

import re

# 唤醒词：用户明确叫设备时，允许后续未知话语进入澄清/问 AI；纯环境声不进入。
_WAKE_RE = re.compile(
    r"^\s*(?:你好[\s,，]*)?(?:小灶灵|灶灵|小灶|造灵|灶玲|灶零|zaoling|zhaoling)"
    r"[\s,，。.!！?？:：、-]*(.*)$",
    re.I | re.S)


def strip_wake_word(text: str) -> tuple[bool, str]:
    """返回 (是否带唤醒词, 去掉唤醒词后的文本)。

    - `灶灵，下一步` -> (True, "下一步")
    - `灶灵`         -> (True, "")
    - `我.` / `I.`   -> (False, 原文)
    """
    raw = str(text or "")
    m = _WAKE_RE.match(raw)
    if not m:
        return False, raw
    return True, str(m.group(1) or "").strip()
