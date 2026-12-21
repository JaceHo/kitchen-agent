#!/usr/bin/env python3
"""dev 声学回环辅助：Mac mini 扬声器播放 + USB 麦克风录音。

必须用 ~/code/ai/voice-venv/bin/python 运行（依赖 sounddevice/numpy/soundfile）。
只用于 KITCHEN_ENV=dev 的本地测试/自检；qa/prod 不走本机模型与声学回环。

用法：
  python scripts/dev_audio_loop.py devices
  python scripts/dev_audio_loop.py play --wav a.wav --out-device "Mac mini Speakers"
  python scripts/dev_audio_loop.py roundtrip --wav a.wav --out rec.wav \\
      --out-device "Mac mini Speakers" --in-device "UGREEN USB MIC-CM564"

设备参数可写设备名（精确/唯一子串）或 sounddevice 索引；缺省用系统默认设备。
roundtrip 输出 JSON：录音 WAV 路径、峰值/RMS、保留时长、实际使用的输入/输出设备。
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf

RECORD_SR = 48000


def _devices() -> list[dict]:
    out = []
    for i, d in enumerate(sd.query_devices()):
        out.append({
            "index": i,
            "name": str(d["name"]),
            "max_input_channels": int(d["max_input_channels"]),
            "max_output_channels": int(d["max_output_channels"]),
            "default_samplerate": float(d["default_samplerate"]),
            "hostapi": sd.query_hostapis(d["hostapi"])["name"],
        })
    return out


def _resolve_device(spec: str | int | None, kind: str) -> tuple[int, str]:
    want_in = kind == "in"
    ch_key = "max_input_channels" if want_in else "max_output_channels"
    devs = _devices()
    if spec in (None, ""):
        try:
            idx = int(sd.default.device[0 if want_in else 1])
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"没有默认{kind}设备：{e}") from e
        d = next((x for x in devs if x["index"] == idx), None)
        if d is None or int(d[ch_key]) <= 0:
            raise RuntimeError(f"默认{kind}设备不可用：{idx}")
        return idx, d["name"]
    text = str(spec).strip()
    if text.isdigit():
        idx = int(text)
        d = next((x for x in devs if x["index"] == idx), None)
        if d is None or int(d[ch_key]) <= 0:
            raise RuntimeError(f"{kind} 设备索引不可用：{idx}")
        return idx, d["name"]
    exact = [x for x in devs if x["name"] == text and int(x[ch_key]) > 0]
    if exact:
        return exact[0]["index"], exact[0]["name"]
    partial = [x for x in devs
               if text.lower() in x["name"].lower() and int(x[ch_key]) > 0]
    if len(partial) == 1:
        return partial[0]["index"], partial[0]["name"]
    names = [f'{x["index"]}:{x["name"]}' for x in devs if int(x[ch_key]) > 0]
    raise RuntimeError(f"找不到{kind}设备 {text!r}；可用：{names}")


def _read_wav(path: str) -> tuple[np.ndarray, int]:
    wav, sr = sf.read(path, dtype="float32")
    if wav.ndim == 1:
        wav = np.stack([wav, wav], axis=1)
    elif wav.shape[1] == 1:
        wav = np.repeat(wav, 2, axis=1)
    elif wav.shape[1] > 2:
        wav = wav[:, :2]
    return np.asarray(wav, dtype="float32"), int(sr)


def _resample(wav: np.ndarray, sr: int, target_sr: int) -> np.ndarray:
    if sr == target_sr:
        return wav
    from scipy.signal import resample_poly
    from math import gcd
    g = gcd(int(target_sr), int(sr))
    out = resample_poly(wav, target_sr // g, sr // g, axis=0)
    return np.asarray(out, dtype="float32")


def _play(wav_path: str, out_device: str | int | None) -> None:
    out_idx, out_name = _resolve_device(out_device, "out")
    wav, sr = _read_wav(wav_path)
    out_sr = int(sd.query_devices(out_idx)["default_samplerate"]) or RECORD_SR
    wav = _resample(wav, sr, out_sr)
    with sd.OutputStream(device=out_idx, samplerate=out_sr, channels=2,
                         dtype="float32") as out:
        out.write(wav)


def _roundtrip(wav_path: str, out_path: str, *,
               out_device: str | int | None,
               in_device: str | int | None,
               lead: float, tail: float) -> dict:
    out_idx, out_name = _resolve_device(out_device, "out")
    in_idx, in_name = _resolve_device(in_device, "in")
    wav, sr = _read_wav(wav_path)
    out_sr = int(sd.query_devices(out_idx)["default_samplerate"]) or RECORD_SR
    wav = _resample(wav, sr, out_sr)
    played_sec = len(wav) / float(out_sr)
    rec_dur = max(1.0, float(lead) + played_sec + float(tail))
    frames = int(rec_dur * RECORD_SR)
    rec = np.zeros((frames, 1), dtype="float32")
    done = threading.Event()
    errors: list[str] = []

    with sd.InputStream(device=in_idx, samplerate=RECORD_SR, channels=1,
                        dtype="float32") as ins, \
         sd.OutputStream(device=out_idx, samplerate=RECORD_SR, channels=2,
                         dtype="float32") as outs:
        def record() -> None:
            try:
                got = 0
                while got < frames:
                    block, _ = ins.read(min(4096, frames - got))
                    rec[got:got + len(block)] = block
                    got += len(block)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(e).__name__}: {e}")
            finally:
                done.set()

        th = threading.Thread(target=record, name="dev-audio-rec", daemon=True)
        th.start()
        time.sleep(max(0.0, float(lead)))
        outs.write(wav)
        done.wait(timeout=rec_dur + 6.0)
        th.join(timeout=2.0)
    if errors:
        raise RuntimeError("录音失败：" + "; ".join(errors))
    x = rec.reshape(-1)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    thr = max(peak * 0.04, 0.0025)
    idx = np.where(np.abs(x) > thr)[0] if len(x) else np.array([], dtype=int)
    if len(idx):
        a = max(0, int(idx[0]) - 2400)
        b = min(len(x), int(idx[-1]) + 4800)
        y = x[a:b]
    else:
        y = x
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), y, RECORD_SR)
    return {
        "wav": str(out),
        "out_device": out_name,
        "in_device": in_name,
        "played_sec": round(played_sec, 2),
        "record_sec": round(rec_dur, 2),
        "kept_sec": round(len(y) / float(RECORD_SR), 2),
        "peak": round(peak, 4),
        "rms": round(rms, 5),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dev 声学回环：Mac 扬声器播放 + USB 麦克风录音")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices", help="列出音频设备（JSON）")
    p_play = sub.add_parser("play", help="播放 WAV 到指定输出设备")
    p_play.add_argument("--wav", required=True)
    p_play.add_argument("--out-device", default="")
    p_rt = sub.add_parser("roundtrip", help="扬声器播放并同时用麦克风录音")
    p_rt.add_argument("--wav", required=True)
    p_rt.add_argument("--out", required=True)
    p_rt.add_argument("--out-device", default="")
    p_rt.add_argument("--in-device", default="")
    p_rt.add_argument("--lead", type=float, default=0.18)
    p_rt.add_argument("--tail", type=float, default=1.4)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "devices":
            print(json.dumps({"default_input": sd.default.device[0],
                              "default_output": sd.default.device[1],
                              "devices": _devices()}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "play":
            _play(args.wav, args.out_device or None)
            print(json.dumps({"ok": True, "wav": args.wav}, ensure_ascii=False))
            return 0
        if args.cmd == "roundtrip":
            meta = _roundtrip(args.wav, args.out, out_device=args.out_device or None,
                              in_device=args.in_device or None,
                              lead=args.lead, tail=args.tail)
            print(json.dumps(meta, ensure_ascii=False))
            return 0
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
