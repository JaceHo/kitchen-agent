"""按功能模式分配 VoxCPM2 音色（Voice Design，文本前缀语法）。

官方文档（VoxCPM2 · 2026-12-21 核对）：
  https://openbmb.cn/docs/guides/voxcpm/voxcpm-2
  声音设计无需参考音频：把音色/年龄/情绪/语速描述放在目标文本最前面的圆括号里，
  中英文描述均支持，例如 `(年轻女性，声音温柔甜美，语速适中)你好…`。

约定：
- 巡检/告警 = 沉稳可靠的成年男声（巡逻、安全提醒要可信）；
- 烹饪/做菜 = 温柔亲切的成年女声（家常指导要放松）；
- 所有环境（dev 本机 VoxCPM2 / qa / prod 的 MAP VoxCPM2）都走同一条文本前缀，
  不依赖各后端单独的音色参数，也不破坏纯文本/旧缓存兼容。

配置覆盖优先级：环境变量 > env/<profile>.yaml `voice.profiles.<mode>.instruction`
> 内置默认值。环境变量：
  KITCHEN_VOICE_PATROL_INSTRUCTION / KITCHEN_VOICE_RECIPE_INSTRUCTION
显式以 `(` 开头的文本视为调用方已指定音色/风格，不再重复加前缀。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from . import settings

DEFAULT_PROFILES: dict[str, dict[str, str]] = {
    "patrol": {
        "id": "patrol_male_steady",
        "label": "沉稳男声",
        "gender": "male",
        "instruction": "(沉稳可靠的成年男声，声音低沉清晰，语速适中)",
    },
    "recipe": {
        "id": "recipe_female_warm",
        "label": "亲切女声",
        "gender": "female",
        "instruction": "(温柔亲切的成年女声，声音清晰明亮，语气自然温暖，语速适中)",
    },
}

_ENV_KEYS = {
    "patrol": "KITCHEN_VOICE_PATROL_INSTRUCTION",
    "recipe": "KITCHEN_VOICE_RECIPE_INSTRUCTION",
}

_RECIPE_ALIASES = {"recipe", "cook", "cooking", "烹饪", "菜谱", "做菜"}


@dataclass(frozen=True)
class VoiceProfile:
    mode: str
    id: str
    label: str
    gender: str
    instruction: str

    def as_dict(self) -> dict[str, str]:
        return {
            "mode": self.mode,
            "id": self.id,
            "label": self.label,
            "gender": self.gender,
            "instruction": self.instruction,
        }


def normalize_voice_mode(mode_or_page: str | None) -> str:
    """把 UI 页面/模式归一为音色模式：recipe（烹饪，旧别名菜谱）或 patrol（巡检/告警）。"""
    raw = str(mode_or_page or "").strip().lower()
    if raw in _RECIPE_ALIASES or "recipe" in raw or "菜谱" in raw:
        return "recipe"
    # patrol / home / away / audit / omni / 空值 都归巡检音色，保证告警永远是可信男声
    return "patrol"


def voice_profile(mode_or_page: str | None = None) -> VoiceProfile:
    mode = normalize_voice_mode(mode_or_page)
    base = dict(DEFAULT_PROFILES[mode])
    # env 配置（可能含 `${VAR}` 展开）与 env 变量覆盖 instruction
    cfg_id = settings.get(f"voice.profiles.{mode}.id", None)
    cfg_label = settings.get(f"voice.profiles.{mode}.label", None)
    cfg_gender = settings.get(f"voice.profiles.{mode}.gender", None)
    cfg_instruction = settings.get(f"voice.profiles.{mode}.instruction", None)
    if cfg_id:
        base["id"] = str(cfg_id).strip()
    if cfg_label:
        base["label"] = str(cfg_label).strip()
    if cfg_gender:
        base["gender"] = str(cfg_gender).strip()
    if cfg_instruction:
        base["instruction"] = str(cfg_instruction).strip()
    env_instruction = os.environ.get(_ENV_KEYS[mode], "").strip()
    if env_instruction:
        base["instruction"] = env_instruction
    return VoiceProfile(mode=mode, **base)


def apply_voice_instruction(text: str, mode_or_page: str | None = None) -> str:
    """给待合成文本加上 VoxCPM2 音色设计前缀；已带 `(` 自定义描述则原样保留。"""
    raw = str(text or "").strip()
    if not raw:
        return raw
    if raw.startswith("("):
        return raw
    instruction = voice_profile(mode_or_page).instruction.strip()
    if not instruction:
        return raw
    return f"{instruction} {raw}"