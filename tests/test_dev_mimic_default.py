#!/usr/bin/env python3
"""普通 dev pytest 默认全 mimic + 服务智能按需计划。

不额外设置 KITCHEN_DEV_MIMIC / KITCHEN_TEST_SERVICES 时：
- conftest 在 collection 前已套用本机模型 + 虚拟设备 env（无云端）；
- 纯单测不拉任何本机模型服务；mimic 用例按名精确拉起对应服务。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import dev_mimic, settings  # noqa: E402
from misc_service import pytest_plan  # noqa: E402


def test_plain_pytest_defaults_to_dev_full_mimic_env():
    assert os.environ.get("KITCHEN_DEV_MIMIC") == "full"
    assert dev_mimic.full_enabled()
    assert settings.profile() == "dev"
    assert os.environ.get("DEV_MODEL_API", "").startswith("http://127.0.0.1:8081")
    assert os.environ.get("KITCHEN_VOICE_WAV", "").endswith(
        "ingredients_xi_hongshi_egg.wav")
    assert os.environ.get("KITCHEN_VOICE_OUTPUT_CAPTURE_DIR")
    assert os.environ.get("KITCHEN_VOICE_TTS_PRELOAD") == "0"
    assert os.environ.get("KITCHEN_VOXCPM_DEVICE") == "cpu"
    assert os.environ.get("KITCHEN_TEST_HARDWARE") == "0"
    assert not any(k in os.environ for k in dev_mimic._CLOUD_KEYS)


def test_pytest_plan_prestart_is_smart_per_selection():
    # 全量/整目录：collection 前预拉 vlm 满足 LIVE import 期探测
    assert pytest_plan.prestart_services(args=["tests"], keyword="") == ["vlm"]
    assert pytest_plan.prestart_services(args=[], keyword="") == ["vlm"]
    # 含 :8081 LIVE 探测/verify_env dev 的文件
    assert pytest_plan.prestart_services(
        args=["tests/test_z_delivery.py"], keyword="") == ["vlm"]
    assert pytest_plan.prestart_services(
        args=["tests/test_devious_edges.py"], keyword="") == ["vlm"]
    # 纯单测文件：零服务
    assert pytest_plan.prestart_services(
        args=["tests/test_local_voice_dev.py"], keyword="") == []
    assert pytest_plan.prestart_services(
        args=["tests/test_misc_service_dev.py"], keyword="") == []
    # 全 mimic 文件：import 期不探测服务，交给用例级按需
    assert pytest_plan.prestart_services(
        args=["tests/test_dev_mimic_full.py"], keyword="") == []
    assert pytest_plan.prestart_services(
        args=["tests"], keyword="local_omni_protocol") == []
    assert pytest_plan.prestart_services(
        args=["tests"], keyword="virtual_mic") == []
    # 显式覆盖 / 显式退出全 mimic
    assert pytest_plan.prestart_services(
        args=["tests"], explicit="voice omni") == ["voice", "omni"]
    assert pytest_plan.prestart_services(
        args=["tests/test_local_voice_dev.py"], mimic=False) == ["vlm"]


def test_pytest_plan_item_services_by_test_name():
    f = "test_dev_mimic_full.py"
    assert pytest_plan.item_services(
        f, "test_full_mimic_virtual_mic_wav_through_real_sensevoice") == ["voice"]
    assert pytest_plan.item_services(
        f, "test_full_mimic_local_vlm_fixture_and_rule_recommend") == ["vlm"]
    assert pytest_plan.item_services(
        f, "test_full_mimic_local_voxcpm2_captured_by_virtual_speaker") == []
    assert pytest_plan.item_services(
        f, "test_full_mimic_live_voxcpm2_synth_to_virtual_speaker") == []
    assert pytest_plan.item_services(
        f, "test_full_mimic_live_voxcpm2_synth_to_virtual_speaker",
        live_tts=True) == ["voice"]
    assert pytest_plan.item_services(
        f, "test_full_mimic_local_omni_protocol_and_file_audio") == ["omni"]
    assert pytest_plan.item_services(
        f, "test_full_mimic_env_contract_and_cloud_escape_guard") == []
    assert pytest_plan.item_services(
        "test_local_voice_dev.py", "test_anything") == []