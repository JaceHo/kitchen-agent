"""dev/qa 本机音频设备探测与分离路由脚本 tests（不碰真实声卡）。

覆盖：虚拟设备过滤、USB 输入/输出候选、dev/qa env 键映射、600 权限 env 文件
读写合并、check_mode 对「设备存在且输入输出分离」的严格判定，以及 CLI 输出。
"""
from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import audio_setup as au  # noqa: E402


DEVICES = [
    {"index": 0, "name": "EMEET SmartCam C60E 4K", "max_input_channels": 2, "max_output_channels": 0},
    {"index": 1, "name": "UGREEN USB MIC-CM564", "max_input_channels": 0, "max_output_channels": 2},
    {"index": 2, "name": "UGREEN USB MIC-CM564", "max_input_channels": 2, "max_output_channels": 0},
    {"index": 3, "name": "Mac mini Speakers", "max_input_channels": 0, "max_output_channels": 2},
    {"index": 4, "name": "Cam.OnSoundBridge", "max_input_channels": 2, "max_output_channels": 2},
    {"index": 5, "name": "ToDesk Virtual Audio", "max_input_channels": 2, "max_output_channels": 2},
]


def test_virtual_and_usb_name_detection():
    assert au.is_virtual("Cam.OnSoundBridge")
    assert au.is_virtual("ToDesk Virtual Audio")
    assert not au.is_virtual("Mac mini Speakers")
    assert au.is_usb_name("EMEET SmartCam C60E 4K")
    assert au.is_usb_name("UGREEN USB MIC-CM564")
    assert not au.is_usb_name("Mac mini Speakers")


def test_candidates_filter_by_direction_and_virtual():
    ins = au.candidates(DEVICES, "in")
    outs = au.candidates(DEVICES, "out")
    assert [d["index"] for d in ins] == [0, 2]
    assert [d["index"] for d in outs] == [1, 3]
    usb_ins = au.candidates(DEVICES, "in", usb_only=True)
    assert [d["index"] for d in usb_ins] == [0, 2]
    assert "Mac mini Speakers" not in [d["name"] for d in usb_ins]


def test_env_values_for_mode_dev_separates_input_and_output():
    vals = au.env_values_for_mode("dev", {
        "out_name": "Mac mini Speakers", "in_name": "EMEET SmartCam C60E 4K"})
    assert vals["KITCHEN_VOICE_INPUT_DEVICE"] == "EMEET SmartCam C60E 4K"
    assert vals["KITCHEN_VOICE_OUTPUT_DEVICE"] == "Mac mini Speakers"
    assert vals["KITCHEN_OMNI_INPUT_DEVICE"] == "EMEET SmartCam C60E 4K"
    assert vals["KITCHEN_OMNI_OUTPUT_DEVICE"] == "Mac mini Speakers"
    assert vals["KITCHEN_TEST_SPEAKER_DEVICE"] == "Mac mini Speakers"
    assert "KITCHEN_QA_PLAYBACK_DEVICE" not in vals


def test_env_values_for_mode_qa_uses_playback_and_capture_pair():
    vals = au.env_values_for_mode("qa", {
        "out_name": "Mac mini Speakers", "in_name": "EMEET SmartCam C60E 4K"})
    assert vals == {
        "KITCHEN_QA_PLAYBACK_DEVICE": "Mac mini Speakers",
        "KITCHEN_QA_CAPTURE_DEVICE": "EMEET SmartCam C60E 4K",
    }


def test_env_values_rejects_unknown_mode():
    try:
        au.env_values_for_mode("prod", {"out_name": "a", "in_name": "b"})
    except ValueError as e:
        assert "prod" in str(e)
    else:
        raise AssertionError("unknown mode must raise")


def test_write_env_file_merges_existing_keys_and_chmod_600(tmp_path):
    path = tmp_path / "audio.env"
    path.write_text('KITCHEN_VOICE_INPUT_DEVICE="old-mic"\nKITCHEN_QA_CAPTURE_DEVICE="old-cap"\n',
                    encoding="utf-8")
    au.write_env_file({"KITCHEN_QA_PLAYBACK_DEVICE": 'Mac "mini" Speakers'},
                      path=path)
    data = au.read_env_file(path)
    assert data["KITCHEN_VOICE_INPUT_DEVICE"] == "old-mic"
    assert data["KITCHEN_QA_CAPTURE_DEVICE"] == "old-cap"
    assert data["KITCHEN_QA_PLAYBACK_DEVICE"] == 'Mac "mini" Speakers'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_check_mode_dev_ok_and_same_device_rejected(monkeypatch):
    monkeypatch.setattr(au, "list_devices", lambda: {"devices": DEVICES})
    env = {
        "KITCHEN_VOICE_INPUT_DEVICE": "EMEET SmartCam C60E 4K",
        "KITCHEN_VOICE_OUTPUT_DEVICE": "Mac mini Speakers",
    }
    res = au.check_mode("dev", env)
    assert res["ok"] is True
    assert res["separate_devices"] is True
    same = au.check_mode("dev", {
        "KITCHEN_VOICE_INPUT_DEVICE": "UGREEN USB MIC-CM564",
        "KITCHEN_VOICE_OUTPUT_DEVICE": "UGREEN USB MIC-CM564",
    })
    # 同名设备在输入/输出方向各自解析到不同 index，但 spec 相同仍判未分离。
    assert same["separate_devices"] is False
    assert same["ok"] is False


def test_check_mode_qa_missing_device_rejected(monkeypatch):
    monkeypatch.setattr(au, "list_devices", lambda: {"devices": DEVICES})
    res = au.check_mode("qa", {
        "KITCHEN_QA_PLAYBACK_DEVICE": "Mac mini Speakers",
        "KITCHEN_QA_CAPTURE_DEVICE": "No Such Mic",
    })
    assert res["in_found"] is False
    assert res["out_found"] is True
    assert res["ok"] is False


def test_cli_check_reads_env_file_and_returns_exit_code(tmp_path, monkeypatch, capsys):
    path = tmp_path / "audio.env"
    au.write_env_file({
        "KITCHEN_QA_PLAYBACK_DEVICE": "Mac mini Speakers",
        "KITCHEN_QA_CAPTURE_DEVICE": "EMEET SmartCam C60E 4K",
    }, path=path)
    monkeypatch.setattr(au, "list_devices", lambda: {"devices": DEVICES})
    for k in list(au.DEV_ENV_KEYS) + list(au.QA_ENV_KEYS):
        monkeypatch.delenv(k, raising=False)
    rc = au.main(["check", "--mode", "qa", "--env-file", str(path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    au.write_env_file({"KITCHEN_QA_CAPTURE_DEVICE": "Mac mini Speakers"}, path=path)
    rc = au.main(["check", "--mode", "qa", "--env-file", str(path)])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["separate_devices"] is False


def test_cli_env_prints_exports_for_qa_mode(tmp_path, capsys):
    path = tmp_path / "audio.env"
    au.write_env_file({
        "KITCHEN_QA_PLAYBACK_DEVICE": "Mac mini Speakers",
        "KITCHEN_QA_CAPTURE_DEVICE": "EMEET SmartCam C60E 4K",
    }, path=path)
    # 只传 --env-file 会走默认 audio.env；临时替换模块默认常量
    orig = au.DEFAULT_ENV_FILE
    try:
        au.DEFAULT_ENV_FILE = path
        rc = au.main(["env", "--mode", "qa"])
    finally:
        au.DEFAULT_ENV_FILE = orig
    assert rc == 0
    out = capsys.readouterr().out
    assert 'export KITCHEN_QA_PLAYBACK_DEVICE="Mac mini Speakers"' in out
    assert 'export KITCHEN_QA_CAPTURE_DEVICE="EMEET SmartCam C60E 4K"' in out


def test_env_yaml_declares_audio_routing_fields():
    dev_yaml = (ROOT / "env" / "dev.yaml").read_text(encoding="utf-8")
    qa_yaml = (ROOT / "env" / "qa.yaml").read_text(encoding="utf-8")
    assert "scripts/audio_setup.py" in dev_yaml
    assert "KITCHEN_QA_PLAYBACK_DEVICE" in dev_yaml
    assert "audio:" in qa_yaml
    assert "KITCHEN_QA_PLAYBACK_DEVICE" in qa_yaml
