#!/usr/bin/env python3
"""dev 全 mimic 端到端回归（KITCHEN_DEV_MIMIC=full）。

验证 dev 下全部 I/O / 环境都走 `~/code/ai` 本机模型替身 + 虚拟设备：
- 环境契约：VLM :8081 / SenseVoice+VoxCPM2 :8095 / MiniCPM-o :19080，无云端；
- 虚拟麦克风：离线 16k WAV → 真 SenseVoice → 文本；
- 虚拟扬声器：VoxCPM2 真实输出夹具 → 捕获 WAV（不物理播放）；真合成可选；
- 虚拟相机/屏幕/触控：夹具图 + VirtualDisplay/VirtualTouch；
- 虚拟手机：127.0.0.1 HTTP 补图上传 → 收件箱 → 食材合并；
- 虚拟 omni 通道：local WS 配置 + FileOmniAudio WAV 回放 + 扬声器计数。
"""
from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitchen import (board, cooking, dev_mimic, local_omni, local_voice,  # noqa: E402
                     omni_realtime, photo_inbox, settings)


@pytest.fixture()
def full_mimic(tmp_path):
    """套用全 mimic env，并把虚拟扬声器捕获目录指到 tmp。"""
    saved = dict(os.environ)
    capture = tmp_path / "tts-capture"
    try:
        dev_mimic.apply_env(capture_dir=capture)
        os.environ["KITCHEN_TTS_CACHE"] = "off"
        os.environ["KITCHEN_TTS_FALLBACK_BEEP"] = "0"
        yield capture
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _jpeg(color=(180, 60, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (160, 120), color).save(buf, format="JPEG")
    return buf.getvalue()


def _fail_items(result: dict) -> list[str]:
    return [c["item"] for c in result["checks"] if c["status"] == "FAIL"]


def test_full_mimic_env_contract_and_cloud_escape_guard(full_mimic):
    assert dev_mimic.full_enabled()
    assert settings.profile() == "dev"
    result = dev_mimic.audit()
    assert result["ok"], _fail_items(result)

    cfg = settings.load("dev")
    assert cfg["camera"]["kind"] == "fixture"
    assert cfg["sinks"]["push"] == "none"
    assert cfg["notify"]["channel"] == "none"
    assert cfg["secrets_required"] == []
    assert cfg["voice"]["tts"] == "local_voxcpm2"
    assert cfg["omni"]["protocol"] == "local"

    endpoint = settings.model_endpoint()
    assert endpoint.startswith("http://127.0.0.1:8081")
    oc = omni_realtime.OmniConfig.from_settings("dev")
    assert oc.protocol == "local"
    ws = omni_realtime.resolve_ws_url(oc, profile_name="dev")
    assert ws == "ws://127.0.0.1:19080/backend"

    # 任一云端出口重开，守卫必须 FAIL，不能假绿。
    os.environ["DEV_MODEL_API"] = "https://api.modelbest.cn/v1"
    os.environ["KITCHEN_OMNI_URL"] = "wss://api.modelbest.cn/v1/realtime"
    os.environ["KITCHEN_OMNI_PROTOCOL"] = "map"
    bad = dev_mimic.audit()
    assert not bad["ok"]
    fails = _fail_items(bad)
    assert any("VLM 端点" in x or "无云端" in x for x in fails), fails
    assert any("omni" in x.lower() and "本机" in x for x in fails), fails


def test_full_mimic_virtual_mic_wav_through_real_sensevoice(full_mimic):
    wav = dev_mimic.DEFAULT_VOICE_WAV
    info = dev_mimic.wav_info(wav)
    assert info["ok"] and info["rate"] == 16000 and info["channels"] == 1

    voice = local_voice.LocalVoiceInput(seconds=2.0, preload=True)
    assert voice.ready, voice.error
    text = voice.listen(wav_path=wav)
    assert "西红柿" in text and "鸡蛋" in text, text
    danger = voice.listen(wav_path=dev_mimic.DEFAULT_DANGER_WAV)
    assert "明火" in danger or "关火" in danger, danger


def test_full_mimic_local_vlm_fixture_and_rule_recommend(full_mimic):
    frame = ROOT / "tests" / "fixtures" / "ingredients3.jpg"
    r = cooking.recognize_ingredients(str(frame))
    assert set(r) >= {"ingredients", "notes"}
    assert isinstance(r["ingredients"], list)
    assert r["ingredients"], f"本机 VLM 对夹具帧识别为空：{r}"
    assert r["notes"] != "解析失败", r
    out = cooking.recommend_or_tell(r["ingredients"])
    assert isinstance(out.get("dishes"), list)
    if out["dishes"]:
        names = {d["name"] for d in cooking.load_recipes()}
        assert all(d["name"] in names for d in out["dishes"])


def test_full_mimic_virtual_screen_touch_and_phone_upload(full_mimic, tmp_path):
    ui, touch, display = dev_mimic.make_virtual_ui()
    assert display.width() == 640 and display.height() == 480
    ui.page = "recipe"
    rect = ui.button_rects().get("recipe_voice_btn")
    assert rect, "recipe 页应有随口说按钮"
    touch.events = dev_mimic.press(rect)
    assert touch.read()[2] is True
    assert touch.read()[2] is False
    ui.render()
    assert display.last is not None
    assert any("随口说" in t[2] for t in display.last.texts)

    with dev_mimic.VirtualPhoneServer(tmp_path / "phone", token="mimic-tok") as phone:
        status, page = phone.get("/")
        assert status == 200 and "上传照片" in page
        s1, r1 = phone.upload("fridge.jpg", _jpeg((200, 30, 20)))
        assert s1 == 200 and r1["ok"] is True and r1["duplicate"] is False
        s2, r2 = phone.upload("fridge.jpg", _jpeg((200, 30, 20)))
        assert s2 == 200 and r2["duplicate"] is True
        merged = photo_inbox.merge_uploads(
            phone.box, [],
            recognize=lambda p, **kw: {"ingredients": ["西红柿", "鸡蛋"]})
        assert set(merged["ingredients"]) == {"西红柿", "鸡蛋"}
        assert merged["sources"] == 1
        st = phone.box.status()
        assert st["received"] == 1 and st["duplicates"] == 1


def test_full_mimic_local_voxcpm2_captured_by_virtual_speaker(full_mimic):
    """虚拟扬声器：real VoxCPM2 48k 输出夹具走 VoiceSink → capture WAV/manifest（秒级）。"""
    capture_dir = Path(full_mimic)
    ok_wav, detail = local_voice.voxcpm2_status()
    assert ok_wav, detail
    fixture = dev_mimic.DEFAULT_TTS_FIXTURE
    assert fixture.is_file() and fixture.stat().st_size > 1000
    assert os.environ.get("KITCHEN_VOICE_TTS_PRELOAD") == "0"
    assert os.environ.get("KITCHEN_VOXCPM_DEVICE") == "cpu"

    # 用真实 VoxCPM2 输出夹具替代重模型推理，完整走 board.VoiceSink →
    # local_voice.play_wav_mac → 虚拟扬声器目录（不物理发声、不加载 11GB 模型）。
    def synth_fixture(_msg: str, out: Path) -> str:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(fixture.read_bytes())
        return str(out)

    sink = local_voice.make_local_voice_sink(
        tmp_dir=str(capture_dir / "tmp"), synth=synth_fixture)
    assert sink("请先关火。") is True
    rows = dev_mimic.captured_tts(capture_dir)
    assert rows, f"虚拟扬声器目录无捕获：{capture_dir}"
    last = rows[-1]
    cap = Path(last["capture"])
    assert cap.is_file() and cap.stat().st_size == fixture.stat().st_size
    info = dev_mimic.wav_info(cap)
    assert info["channels"] == 1 and info["width"] == 2
    assert info["rate"] == 48000 and info["seconds"] > 0.2, info
    assert last.get("text", "") == "请先关火。" or last.get("bytes") == fixture.stat().st_size


def test_full_mimic_live_voxcpm2_synth_to_virtual_speaker(full_mimic):
    """可选：真 VoxCPM2 合成（CPU 首载约 158s + 生成约 34s，约 11GB 内存）。

    默认跳过，避免 24GB 且已有外部 vlm/omni 的机器被挤到卡死；
    需要时：`KITCHEN_TEST_LIVE_TTS=1 ./misc_service/dev.sh mimic test ...`。
    """
    if (os.environ.get("KITCHEN_TEST_LIVE_TTS") or "").strip().lower() not in (
            "1", "true", "yes", "on"):
        pytest.skip("真实 VoxCPM2 合成需显式 KITCHEN_TEST_LIVE_TTS=1（内存约11GB）")
    capture_dir = Path(full_mimic)
    ok_wav, detail = local_voice.voxcpm2_status()
    assert ok_wav, detail
    sink = board.make_voice_sink(tmp_dir=str(capture_dir / "tmp"))
    t0 = time.time()
    ok = sink("请先关火。")
    assert ok is True, f"本机 VoxCPM2 合成/虚拟扬声器捕获失败（{time.time()-t0:.1f}s）"
    rows = dev_mimic.captured_tts(capture_dir)
    assert rows, f"虚拟扬声器目录无捕获：{capture_dir}"
    last = rows[-1]
    info = dev_mimic.wav_info(Path(last["capture"]))
    assert Path(last["capture"]).stat().st_size > 1000
    assert info["rate"] == 48000 and info.get("seconds", 0) > 0.2, info


def test_full_mimic_local_omni_protocol_and_file_audio(full_mimic):
    cfg = omni_realtime.OmniConfig.from_settings("dev")
    assert cfg.protocol == "local"
    assert cfg.model == "MiniCPM-o-4.5-GGUF"
    assert omni_realtime.resolve_ws_url(cfg, profile_name="dev") == \
        "ws://127.0.0.1:19080/backend"

    factory = local_omni.make_local_audio_factory()
    assert callable(factory), "全 mimic 应提供 FileOmniAudio 虚拟音频工厂"
    audio = factory()
    assert isinstance(audio, local_omni.FileOmniAudio)
    units: list[bytes] = []
    audio.set_on_unit(units.append)
    audio.start_mic()
    deadline = time.time() + 4.0
    try:
        while not units and time.time() < deadline:
            time.sleep(0.05)
    finally:
        audio.stop_mic()
    assert units, "虚拟麦克风应产出 1s PCM unit"
    assert len(units[0]) == 32000  # 1s · 16k mono S16

    speaker = audio.start_speaker()
    speaker.put(b"\x00\x00" * 24000, sample_rate=24000)
    assert audio.played_bytes == 48000 and audio.play_chunks == 1

    frame_fn = local_omni.make_dev_frame_fn()
    jpeg = frame_fn()
    assert isinstance(jpeg, bytes) and jpeg.startswith(b"\xff\xd8")
    assert jpeg.endswith(b"\xff\xd9")