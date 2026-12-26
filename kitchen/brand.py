#!/usr/bin/env python3
"""灶灵 ZaoLing 对外品牌单一真源。

项目目录与部署路径为 zaoling；板端 app id kitchen_agent、Python 包 kitchen 与
KITCHEN_* 环境变量保留兼容；所有用户可见品牌文案从这里读取，避免改名时再次漂移。
"""
from __future__ import annotations

BRAND_NAME = "灶灵"
BRAND_NAME_EN = "ZaoLing"
BRAND_TITLE = f"{BRAND_NAME} {BRAND_NAME_EN}"
BRAND_TAGLINE = "替你盯灶，也教你开小灶"
BRAND_PITCH = ("一块板，三种模式——巡检模式（灶台哨兵）替你盯灶台，"
               "烹饪模式（灶台私厨）教你开小灶，语音模式（带上下文的 AI 自由问答）随时问。")
SKILL_SAFETY_NAME = "灶台哨兵"
SKILL_COOKING_NAME = "灶台私厨"
SKILL_VOICE_NAME = "语音模式"
SKILL_VOICE_DESC = "带上下文的 AI 自由问答"
SKILL_COOKING_ALIASES = ("今天吃什么", "今晚吃什么", "吃什么")

BRAND_DESC_ZH = (
    "厨房三模式智能体：巡检模式（灶台哨兵·安全盯防）+ "
    "烹饪模式（灶台私厨·料理教学）+ 语音模式（带上下文的 AI 自由问答）"
)
BRAND_DESC_EN = (
    "ZaoLing - three-mode kitchen agent: Patrol Mode (Stove Sentinel safety), "
    "Cooking Mode (Kitchen Private Chef), and Voice Mode (contextual AI free Q&A) "
    "(MiniCPM-V + MAP)"
)
BRAND_AUTHOR = f"Jace / {BRAND_NAME_EN}"
BRAND_LEGACY_NAME = "KitchenAgent"
BRAND_LEGACY_NAME_ZH = "松果厨房助手"