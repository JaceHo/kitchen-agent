#!/usr/bin/env python3
"""QA USB 音频输入采集：从 Mac USB 麦克风采一段人声，转成板端 16k PCM。

背景：板端没有可用的 USB 音频 host/card（板载只有 card 0），Mac 的 USB 声卡
输出也不可靠；因此 QA 用 Mac USB 麦克风（EMEET 等）作为「模拟人声输入」，
录成 16k S16 单声道 PCM，再注入板端 AEC 之后、duck 之前的近端探针，验证
VAD → interrupted → force_listen → 重放 → 新回答闭环。

依赖：用 ~/code/ai/voice-venv/bin/python 运行。

用法：
  python scripts/qa_usb_capture.py --device "EMEET SmartCam C60E 4K" \\
      --seconds 2.5 --out-wav /tmp/zaoling_audit/usb_r1.wav \\
      --out-pcm /tmp/zaoling_audit/usb_r1.pcm
  # 可选 --play-wav fixture.wav：先由 Mac 扬声器播夹具、USB 麦采集（自动测试）
"""
from __future__ import annotations

import argparse
import json
import math
import threading
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf

RECORD_SR = 48000
OUT_SR = 16000


def _resolve(spec: str, kind: str) -> tuple[int, str]:
    want_in = kind == "in"
    ch = "max_input_channels" if want_in else "max_output_channels"
    for i, d in enumerate(sd.query_devices()):
        if str(d["name"]) == spec and int(d[ch]) > 0:
            return i, str(d["name"])
    for i, d in enumerate(sd.query_devices()):
        if spec.lower() in str(d["name"]).lower() and int(d[ch]) > 0:
            return i, str(d["name"])
    raise RuntimeError(f"找不到 {kind} 设备: {spec!r}")


def _play_fixture(wav_path: str, device: str) -> None:
    idx, _ = _resolve(device, "out")
    wav, sr = sf.read(wav_path, dtype="float32")
    if wav.ndim == 1:
        wav = np.stack([wav, wav], axis=1)
    elif wav.shape[1] == 1:
        wav = np.repeat(wav, 2, axis=1)
    elif wav.shape[1] > 2:
        wav = wav[:, :2]
    out_sr = int(sd.query_devices(idx)["default_samplerate"]) or RECORD_SR
    if sr != out_sr:
        from scipy.signal import resample_poly
        g = math.gcd(out_sr, sr)
        wav = resample_poly(wav, out_sr // g, sr // g, axis=0)
    with sd.OutputStream(device=idx, samplerate=out_sr, channels=2,
                         dtype="float32") as out:
        out.write(wav.astype("float32"))


def _resample(x: np.ndarray, sr: int, target: int) -> np.ndarray:
    if sr == target:
        return x
    from scipy.signal import resample_poly
    g = math.gcd(target, sr)
    return np.asarray(resample_poly(x, target // g, sr // g), dtype="float32")


def _trim(x: np.ndarray, sr: int) -> np.ndarray:
    win = max(1, int(0.02 * sr))
    n = len(x) // win
    if n == 0:
        return x
    env = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1))
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak <= 1e-5:
        return x
    thr = max(0.008, peak * 0.08)
    idx = np.flatnonzero(env >= thr)
    if len(idx) == 0:
        return x
    a = max(0, int(idx[0] * win - 0.08 * sr))
    b = min(len(x), int((idx[-1] + 1) * win + 0.12 * sr))
    return x[a:b]


def _normalize(x: np.ndarray, target_rms: float = 0.30) -> np.ndarray:
    x = np.asarray(x, dtype="float32")
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    if rms <= 1e-6:
        return x
    gain = target_rms / rms
    # 软限幅只削掉录音尖峰，保持目标 RMS，避免过轻的 USB 采音进不了 VAD 门限。
    return np.clip(x * gain, -0.95, 0.95).astype("float32")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="EMEET SmartCam C60E 4K")
    ap.add_argument("--seconds", type=float, default=2.5)
    ap.add_argument("--out-wav", required=True)
    ap.add_argument("--out-pcm", required=True)
    ap.add_argument("--target-rms", type=float, default=0.30)
    ap.add_argument("--play-wav", default="")
    ap.add_argument("--play-device", default="Mac mini Speakers")
    args = ap.parse_args()

    in_idx, in_name = _resolve(args.device, "in")
    frames = int(args.seconds * RECORD_SR)
    rec = np.zeros(frames, dtype="float32")
    got = 0
    play_thread = None
    if args.play_wav:
        def _play() -> None:
            import time
            time.sleep(0.35)
            _play_fixture(args.play_wav, args.play_device)
        play_thread = threading.Thread(target=_play, daemon=True)
        play_thread.start()
    with sd.InputStream(device=in_idx, samplerate=RECORD_SR, channels=1,
                        dtype="float32") as ins:
        while got < frames:
            block, _ = ins.read(min(2048, frames - got))
            rec[got:got + len(block)] = block[:, 0]
            got += len(block)
    if play_thread is not None:
        play_thread.join(timeout=8.0)

    x = _trim(rec, RECORD_SR)
    x = _resample(x, RECORD_SR, OUT_SR)
    x = _normalize(x, args.target_rms)
    pcm = np.rint(x * 32767.0).astype("<i2").tobytes()
    wav_path = Path(args.out_wav)
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(wav_path), x, OUT_SR, subtype="PCM_16")
    pcm_path = Path(args.out_pcm)
    pcm_path.parent.mkdir(parents=True, exist_ok=True)
    pcm_path.write_bytes(pcm)
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    print(json.dumps({
        "in_device": in_name, "out_wav": str(wav_path), "out_pcm": str(pcm_path),
        "seconds": round(len(x) / OUT_SR, 3), "bytes": len(pcm),
        "rms": round(rms, 4), "peak": round(peak, 4),
        "played": args.play_wav or None,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())