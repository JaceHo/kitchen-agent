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

# 管理台「通知与硬件」可选音色：默认项与 DEFAULT_PROFILES 完全一致（保证开箱默认
# 行为不变），其余为同一性别、可在 VoxCPM2 Voice Design 下稳定区分的风格选项；
# 每项带 description / example_text，管理台直接展示「默认怎么用」的示例句。
VOICE_CATALOG: dict[str, list[dict[str, str]]] = {
    "patrol": [
        {
            "id": "patrol_male_steady",
            "label": "沉稳男声",
            "gender": "male",
            "instruction": "(自然清晰的成年男声，语气沉稳可靠，语速适中)",
            "reference_audio": "",
            "description": "默认 · 巡检/告警：低沉可靠，适合安全提醒",
            "example_text": "巡检提醒：灶台还在加热，请留意。",
        },
        {
            "id": "patrol_male_clear",
            "label": "清亮男声",
            "gender": "male",
            "instruction": "(清亮自然的成年男声，吐字清晰，语气干脆，语速稍快)",
            "reference_audio": "",
            "description": "更明亮 · 适合厨房有油烟机噪声时听清",
            "example_text": "巡检提醒：灶台还在加热，请留意。",
        },
        {
            "id": "patrol_male_deep",
            "label": "浑厚男声",
            "gender": "male",
            "instruction": "(低沉浑厚的成年男声，语气坚定有力，语速稍慢)",
            "reference_audio": "",
            "description": "更有分量 · 适合危险告警强调",
            "example_text": "注意：灶台干烧风险，请立即关火。",
        },
    ],
    "recipe": [
        {
            "id": "recipe_female_warm",
            "label": "亲切女声",
            "gender": "female",
            "instruction": "(温柔亲切的成年女声，声音清晰明亮，语气自然温暖，语速适中)",
            "reference_audio": "",
            "description": "默认 · 做菜/菜谱：温柔清晰，像家人在旁边提醒",
            "example_text": "先热锅倒油，油热后下鸡蛋，小心别溅油。",
        },
        {
            "id": "recipe_female_clear",
            "label": "清亮女声",
            "gender": "female",
            "instruction": "(清亮自然的成年女声，吐字清晰，语气轻快，语速适中)",
            "reference_audio": "",
            "description": "更清爽 · 适合一边做菜一边听步骤",
            "example_text": "第二步：转中小火，翻炒两分钟就可以出锅。",
        },
        {
            "id": "recipe_female_lively",
            "label": "活泼女声",
            "gender": "female",
            "instruction": "(活泼亲切的年轻女声，语气轻快，带一点笑意，语速稍快)",
            "reference_audio": "",
            "description": "更轻快 · 适合轻松做饭场景",
            "example_text": "盐已经放好啦，尝一口看看咸淡。",
        },
    ],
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

_HOUSEHOLD_FILE = "household.json"
_HOUSEHOLD_DIR_ENV = "KITCHEN_HOUSEHOLD_DIR"
_HOUSEHOLD_FILE_ENV = "KITCHEN_HOUSEHOLD_FILE"


def _resolve_reference_audio(raw: object) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() in ("0", "off", "none", "false"):
        return ""
    p = Path(val).expanduser()
    if not p.is_absolute():
        p = _REPO_ROOT / p
    return str(p)


def voice_options(mode_or_page: str | None = None) -> dict[str, list[dict[str, str]]] | list[dict[str, str]]:
    """管理台可选音色列表（深拷贝，避免调用方改到全局目录）。"""
    import json

    if mode_or_page is None:
        return {m: json.loads(json.dumps(v, ensure_ascii=False))
                for m, v in VOICE_CATALOG.items()}
    mode = normalize_voice_mode(mode_or_page)
    return json.loads(json.dumps(VOICE_CATALOG[mode], ensure_ascii=False))


def find_voice_option(mode_or_page: str | None, voice_id: str) -> dict[str, str] | None:
    """按 id 在当前模式的可选音色里精确查找；非法/跨模式 id 返回 None。"""
    mode = normalize_voice_mode(mode_or_page)
    want = str(voice_id or "").strip()
    if not want:
        return None
    for opt in VOICE_CATALOG[mode]:
        if opt["id"] == want:
            return dict(opt)
    return None


def voice_selection_from_option(mode_or_page: str | None, voice_id: str) -> dict[str, str]:
    """生成写入 household.json 的音色对象（只含运行时真正使用的字段）。"""
    opt = find_voice_option(mode_or_page, voice_id)
    if opt is None:
        raise ValueError(f"不支持的音色：{voice_id!r}")
    return {
        "id": opt["id"],
        "label": opt["label"],
        "gender": opt["gender"],
        "instruction": opt["instruction"],
        "reference_audio": opt.get("reference_audio", ""),
    }


def _household_voice_setting(mode: str) -> dict | None:
    """读取管理台保存的 household.json 当前音色选择（只读，失败静默回默认）。

    板端 `board_run` 会把 `KITCHEN_HOUSEHOLD_DIR` 指向数据目录；管理台改完
    household.json 后，下一次 TTS 调用就能读到新选择，无需重启 App。
    """
    import json

    raw_file = os.environ.get(_HOUSEHOLD_FILE_ENV, "").strip()
    raw_dir = os.environ.get(_HOUSEHOLD_DIR_ENV, "").strip()
    path = Path(raw_file).expanduser() if raw_file else (
        Path(raw_dir).expanduser() / _HOUSEHOLD_FILE if raw_dir else None)
    if path is None:
        return None
    try:
        if not path.is_file() or path.stat().st_size > 256 * 1024:
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    active = obj.get("active") if isinstance(obj, dict) else None
    voice = active.get("voice") if isinstance(active, dict) else None
    choice = voice.get(mode) if isinstance(voice, dict) else None
    if not isinstance(choice, dict):
        return None
    instruction = str(choice.get("instruction") or "").strip()
    if not instruction:
        return None
    # 只用当前目录内已登记的选项 id；管理台已通过接口校验，这里再兜一层，
    # 防止手改 household.json 塞入畸形描述影响播报。
    opt = None
    cid = str(choice.get("id") or "").strip()
    for item in VOICE_CATALOG[mode]:
        if item["id"] == cid:
            opt = item
            break
    out = dict(opt) if opt else {
        "id": cid or DEFAULT_PROFILES[mode]["id"],
        "label": str(choice.get("label") or DEFAULT_PROFILES[mode]["label"]),
        "gender": str(choice.get("gender") or DEFAULT_PROFILES[mode]["gender"]),
        "instruction": instruction,
        "reference_audio": "",
    }
    if choice.get("reference_audio"):
        out["reference_audio"] = str(choice.get("reference_audio") or "").strip()
    return out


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
    # 管理台用户选择（household.json）介于 env yaml 默认与显式环境变量之间：
    # 改选中其他音色时必须丢掉默认音色的参考音频，否则参考音频会锁死原说话人、
    # 让「换音色」听不出变化；仍选默认音色则保留参考音频稳定短告警。
    hh_voice = _household_voice_setting(mode)
    if hh_voice is not None:
        hh_id = str(hh_voice.get("id") or "").strip()
        same_as_cfg = (not hh_id) or (hh_id == base["id"])
        base["id"] = hh_id or base["id"]
        base["label"] = str(hh_voice.get("label") or base["label"]).strip() or base["label"]
        base["gender"] = str(hh_voice.get("gender") or base["gender"]).strip() or base["gender"]
        inst = str(hh_voice.get("instruction") or "").strip()
        if inst:
            base["instruction"] = inst
        hh_ref = _resolve_reference_audio(hh_voice.get("reference_audio", ""))
        if hh_ref:
            base["reference_audio"] = hh_ref
        elif not same_as_cfg:
            base["reference_audio"] = ""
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