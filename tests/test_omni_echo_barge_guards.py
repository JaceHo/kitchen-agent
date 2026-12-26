"""2026-12-26 真板：AEC 残余回声 rms 0.065–0.07 在旧下限 0.06 下被误判打断。

默认下限抬到 0.12：残余回声不触发；真人较大声（rms≥0.2）持续 0.4s 仍可打断。
"""
import math
import struct

from kitchen import omni_barge, omni_realtime


def _pcm(amp: float, n: int = 320) -> bytes:
    return b"".join(
        struct.pack("<h", int(32767 * amp * math.sin(2 * math.pi * 440 * i / 16000)))
        for i in range(n)
    )


def test_default_barge_threshold_ignores_echo_residual_but_allows_real_speech():
    cfg = omni_realtime.OmniConfig()
    assert cfg.barge_threshold >= 0.12
    assert cfg.barge_min_aec_suppress_db >= 10.0
    v = omni_barge.BargeVad(
        threshold=cfg.barge_threshold,
        max_threshold=cfg.barge_max_threshold,
        echo_ratio=cfg.barge_echo_ratio,
        far_ratio=cfg.barge_far_ratio,
        min_speech_s=cfg.barge_min_speech_s,
        gap_s=cfg.barge_gap_s,
        warmup_s=cfg.barge_warmup_s,
        cooldown_s=cfg.barge_cooldown_s,
    )
    t = 100.0
    echo = _pcm(0.10)   # rms≈0.0707，真板残余回声 0.065–0.07
    for _ in range(60):
        t += 0.02
        assert v.feed(echo, now=t, playing=True, far_rms=0.0) is None
    real = _pcm(0.35)   # rms≈0.247，真人说话
    onset = None
    for _ in range(30):
        t += 0.02
        onset = v.feed(real, now=t, playing=True, far_rms=0.0)
        if onset is not None:
            break
    assert onset is not None


def test_from_settings_uses_guarded_barge_defaults(monkeypatch):
    """真板走 from_settings；默认下限必须同为 0.12 且 AEC 抑制门限 10dB。"""
    monkeypatch.setenv("KITCHEN_ENV", "qa")
    for k in ("KITCHEN_OMNI_BARGE_THRESHOLD",
              "KITCHEN_OMNI_BARGE_MIN_AEC_SUPPRESS_DB"):
        monkeypatch.delenv(k, raising=False)
    cfg = omni_realtime.OmniConfig.from_settings("qa")
    assert cfg.barge_threshold >= 0.12
    assert cfg.barge_min_aec_suppress_db >= 10.0
