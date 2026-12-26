"""按功能模式分配 VoxCPM2 音色（Voice Design 前缀 + 可选参考音频锁定）。

官方文档（VoxCPM2 · 2026-12-26 核对）：
  https://openbmb.cn/docs/guides/voxcpm/voxcpm-2
  https://voxcpm.readthedocs.io/en/latest/usage_guide.html

Voice Design 把音色/年龄/情绪/语速描述放在目标文本最前面的圆括号里，例如
`(自然清晰的成年男声，语气沉稳可靠，语速适中)巡检提醒…`。但 Voice Design
每次生成都会重新采样音色：同一段描述给一句短告警（如「巡检提醒：药品瓶。」）
可能落到极低沉的音高，听起来像另一个「可怕男声」。官方用法指南的建议是：
要稳定音色必须提供参考音频（reference_wav_path / MAP `ref_audio`），参考音频
决定「谁在说」，括号描述只控制情绪/语速等风格。

约定：
- 巡检/告警 = 成年男声，正常音高、清晰自然（参考音频锁定音色，避免短句漂移）；
- 烹饪/做菜 = 温柔亲切的成年女声；
- 参考音频配置在 env/<profile>.yaml 的 `voice.profiles.<mode>.reference_audio`
  或环境变量 `KITCHEN_VOICE_<MODE>_REFERENCE_AUDIO`；相对路径按仓库根解析；
- 配置覆盖优先级：环境变量 > env/<profile>.yaml > 内置默认值。
显式以 `(` 开头的文本视为调用方已指定音色/风格，不再重复加前缀。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import settings

_REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PROFILES: dict[str, dict[str, str]] = {
    "patrol": {
        "id": "patrol_male_steady",
        "label": "沉稳男声",
        "gender": "male",
        "instruction": "(自然清晰的成年男声，语气沉稳可靠，语速适中)",
        "reference_audio": "",
    },
    "recipe": {
        "id": "recipe_female_warm",
        "label": "亲切女声",
        "gender": "female",
        "instruction": "(温柔亲切的成年女声，声音清晰明亮，语气自然温暖，语速适中)",
        "reference_audio": "",
    },
}

_ENV_KEYS = {
    "patrol": "KITCHEN_VOICE_PATROL_INSTRUCTION",
    "recipe": "KITCHEN_VOICE_RECIPE_INSTRUCTION",
}
_ENV_REF_KEYS = {
    "patrol": "KITCHEN_VOICE_PATROL_REFERENCE_AUDIO",
    "recipe": "KITCHEN_VOICE_RECIPE_REFERENCE_AUDIO",
}

_RECIPE_ALIASES = {"recipe", "cook", "cooking", "烹饪", "菜谱", "做菜"}


def _resolve_reference_audio(raw: object) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() in ("0", "off", "none", "false"):
        return ""
    p = Path(val).expanduser()
    if not p.is_absolute():
        p = _REPO_ROOT / p
    return str(p)


@dataclass(frozen=True)
class VoiceProfile:
    mode: str
    id: str
    label: str
    gender: str
    instruction: str
    reference_audio: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "mode": self.mode,
            "id": self.id,
            "label": self.label,
            "gender": self.gender,
            "instruction": self.instruction,
            "reference_audio": self.reference_audio,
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
    # env 配置（可能含 `${VAR}` 展开）与 env 变量覆盖 instruction / 参考音频
    cfg_id = settings.get(f"voice.profiles.{mode}.id", None)
    cfg_label = settings.get(f"voice.profiles.{mode}.label", None)
    cfg_gender = settings.get(f"voice.profiles.{mode}.gender", None)
    cfg_instruction = settings.get(f"voice.profiles.{mode}.instruction", None)
    cfg_ref = settings.get(f"voice.profiles.{mode}.reference_audio", None)
    if cfg_id:
        base["id"] = str(cfg_id).strip()
    if cfg_label:
        base["label"] = str(cfg_label).strip()
    if cfg_gender:
        base["gender"] = str(cfg_gender).strip()
    if cfg_instruction:
        base["instruction"] = str(cfg_instruction).strip()
    if cfg_ref is not None:
        base["reference_audio"] = _resolve_reference_audio(cfg_ref)
    env_instruction = os.environ.get(_ENV_KEYS[mode], "").strip()
    if env_instruction:
        base["instruction"] = env_instruction
    env_ref = os.environ.get(_ENV_REF_KEYS[mode], "").strip()
    if env_ref:
        base["reference_audio"] = _resolve_reference_audio(env_ref)
    return VoiceProfile(mode=mode, **base)


def apply_voice_instruction(text: str, mode_or_page: str | None = None) -> str:
    """给待合成文本加上 VoxCPM2 音色/风格前缀；已带 `(` 自定义描述则原样保留。"""
    raw = str(text or "").strip()
    if not raw:
        return raw
    if raw.startswith("("):
        return raw
    instruction = voice_profile(mode_or_page).instruction.strip()
    if not instruction:
        return raw
    return f"{instruction} {raw}"