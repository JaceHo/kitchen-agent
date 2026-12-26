#!/usr/bin/env python3
"""边端语音注意力门控（极简、确定性、无模型依赖）。

SOTA 边端常驻监听第一层：环境声必须沉默，只有「定向输入」才进入修复/生成式链路。
本模块只负责识别并剥离唤醒词；命令/上下文问答的确定性判定仍由
`cooking.parse_command` 与 `recipe_qa` 承担。
"""
from __future__ import annotations

import re

# 唤醒词：用户明确叫设备时，允许后续未知话语进入澄清/问 AI；纯环境声不进入。
# 「小灵」是实时语音伙伴（Omni 双向会话）的专用唤醒词：听到后直接拉起
# Omni 实时会话并带上当前厨房上下文；「灶灵/小灶灵」仍是本地确定性口令的
# 唤醒词，避免把「灶灵，下一步」误送进生成式模型。
# ASR 对 ling/ling 同音字常写成 小玲/晓灵/晓玲，按唤醒词表一并收；排除
# 「小灵通」这种普通词，避免环境聊天误唤醒。
# ASR 同音变体（小琳/晓霖/小麟/晓林 等）一并收；仅「小灵通」这类普通词排除误唤醒。
_OMNI_WAKE_NAMES = (
    r"(?:小灵(?!通)|小(?:玲|铃|伶|林|琳|霖|麟|临|苓|龄)|"
    r"晓(?:灵|玲|铃|伶|林|琳|霖|麟|临|苓|龄))"
)
_BRAND_WAKE_NAMES = r"(?:小灶灵|灶灵|小灶|造灵|灶玲|灶零|zaoling|zhaoling)"
_WAKE_RE = re.compile(
    r"^\s*(?:你好[\s,，]*)?(?:" + _OMNI_WAKE_NAMES + "|" + _BRAND_WAKE_NAMES + ")"
    r"[\s,，。.!！?？:：、-]*(.*)$",
    re.I | re.S)
_OMNI_WAKE_RE = re.compile(
    r"^\s*(?:你好[\s,，]*)?(?:" + _OMNI_WAKE_NAMES + ")"
    r"[\s,，。.!！?？:：、-]*(.*)$",
    re.I | re.S)
# 「语音模式」显式唤醒口令（2026-12-26）：任意页面/模式都直接进 Omni 实时对话；
# 支持礼貌前缀/动作动词/ASR 同音与「语音问答/语音对话/语音助手」等说法。
_VOICE_MODE_TOKEN = r"语[音因英阴](?:模[式试事是型]|问答|对话|助手)(?:模式)?"
_VOICE_MODE_WAKE_RE = re.compile(
    r"^\s*(?:你好[\s,，]*)?"
    r"(?:(?:请|麻烦你?|帮我|我想|我要|想|现在|那就|咱们?|你)\s*)?"
    r"(?:(?:打开|进入|开启|切换到?|切换|启动|回到|来|用)(?:一下)?\s*)?"
    + _VOICE_MODE_TOKEN +
    r"(?:一下)?[\s,，。.!！?？:：、-]*(.*)$",
    re.I | re.S,
)
_VOICE_MODE_PARTICLE_RE = re.compile(r"^[吧啊呀哦呢嘛]+$")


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


def strip_omni_wake_word(text: str) -> tuple[bool, str]:
    """只识别「小灵」实时语音唤醒词，返回 (是否唤醒, 后续话语)。

    与 `strip_wake_word` 拆开：board_ui 用本函数把「小灵」直接路由到
    Omni 双向实时模型；原有「灶灵」唤醒继续走本地确定性口令/问答。
    """
    raw = str(text or "")
    m = _OMNI_WAKE_RE.match(raw)
    if not m:
        return False, raw
    return True, str(m.group(1) or "").strip()


def is_omni_wake_word(text: str) -> bool:
    """文本是否以「小灵」类实时语音唤醒词开头（不消耗后续话语）。"""
    woke, _rest = strip_omni_wake_word(text)
    return woke


def strip_voice_mode_wake(text: str) -> tuple[bool, str]:
    """识别「语音模式 / 打开语音模式 / 语音模式，<问题>」等显式 Omni 口令。

    返回 (是否命中, 后续话语)；连续重复（如「语音模式语音模式」）合并成一次裸唤醒。
    """
    raw = str(text or "")
    woke = False
    rest = raw
    for _ in range(4):
        m = _VOICE_MODE_WAKE_RE.match(rest)
        if not m:
            break
        woke = True
        rest = str(m.group(1) or "").strip()
    if woke and _VOICE_MODE_PARTICLE_RE.match(rest):
        rest = ""
    return (True, rest) if woke else (False, raw)


def is_voice_mode_wake(text: str) -> bool:
    """文本是否以「语音模式」类口令开头（不消耗后续话语）。"""
    woke, _rest = strip_voice_mode_wake(text)
    return woke
