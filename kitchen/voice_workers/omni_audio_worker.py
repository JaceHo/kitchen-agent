#!/usr/bin/env python3
"""Mac dev Omni 音频 worker（在 ~/code/ai/voice-venv 里运行）。

stdin JSON lines（父进程 → worker）：
  {"cmd":"start_mic"}
  {"cmd":"play","pcm16_b64":"...","sample_rate":24000}
  {"cmd":"quit"}
stdout JSON lines（worker → 父进程）：
  {"event":"unit","pcm16_b64":"..."}      # 1 秒 16k mono S16
  {"event":"error","error":"..."}

只给 KITCHEN_ENV=dev 的 Mac 本机 Omni 会话用，不参与 qa/prod。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import sys
import threading
import time
from math import gcd

import numpy as np
import sounddevice as sd

try:
    from scipy.signal import resample_poly
except Exception:  # noqa: BLE001
    resample_poly = None

PROTO_OUT = sys.stdout
sys.stdout = sys.stderr  # 第三方 print 不得污染 JSON 协议流


def emit(obj: dict) -> None:
    PROTO_OUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    PROTO_OUT.flush()


def _pick_device(kind: str, explicit: str | None):
    if explicit in (None, ""):
        return None
    text = str(explicit).strip()
    if text.isdigit():
        return int(text)
    devs = list(sd.query_devices())
    key = "max_input_channels" if kind == "in" else "max_output_channels"
    exact = [i for i, d in enumerate(devs) if str(d["name"]) == text and int(d[key]) > 0]
    if exact:
        return exact[0]
    partial = [i for i, d in enumerate(devs) if text.lower() in str(d["name"]).lower()
               and int(d[key]) > 0]
    if len(partial) == 1:
        return partial[0]
    raise RuntimeError(f"找不到{kind}设备 {text!r}")


def _to_stereo_float(pcm16: bytes, src_sr: int, out_sr: int) -> np.ndarray:
    x = np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0
    if src_sr != out_sr and len(x):
        if resample_poly is not None:
            g = gcd(int(out_sr), int(src_sr))
            x = resample_poly(x, out_sr // g, src_sr // g).astype(np.float32)
        else:
            n = max(1, int(round(len(x) * out_sr / float(src_sr))))
            x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)
    return np.ascontiguousarray(np.stack([x, x], axis=1), dtype=np.float32)


def main() -> int:
    ap = argparse.ArgumentParser(description="Mac dev Omni duplex audio worker")
    ap.add_argument("--in-device", default=os.environ.get("KITCHEN_OMNI_INPUT_DEVICE")
                    or os.environ.get("KITCHEN_VOICE_INPUT_DEVICE") or "")
    ap.add_argument("--out-device", default=os.environ.get("KITCHEN_OMNI_OUTPUT_DEVICE")
                    or os.environ.get("KITCHEN_VOICE_OUTPUT_DEVICE") or "")
    ap.add_argument("--out-device-index", default=os.environ.get("KITCHEN_OMNI_OUTPUT_DEVICE_INDEX") or "")
    args = ap.parse_args()

    play_q: "queue.Queue[tuple[bytes, int] | None]" = queue.Queue()
    stop = threading.Event()
    started = threading.Event()

    def mic_loop() -> None:
        try:
            dev = _pick_device("in", args.in_device)
            # 允许外部按索引指定输入设备（Mac 上有多个同名输入设备时）
            in_idx = os.environ.get("KITCHEN_OMNI_INPUT_DEVICE_INDEX") or ""
            if in_idx.isdigit():
                dev = int(in_idx)
            started.wait(timeout=30.0)
            if stop.is_set():
                return
            with sd.InputStream(samplerate=16000, channels=1, dtype="int16",
                                device=dev) as ins:
                while not stop.is_set():
                    data, _overflow = ins.read(16000)
                    pcm = np.asarray(data, dtype="<i2").reshape(-1).tobytes()
                    if pcm:
                        emit({"event": "unit",
                              "pcm16_b64": base64.b64encode(pcm).decode("ascii")})
        except Exception as e:  # noqa: BLE001
            emit({"event": "error", "error": f"mic: {type(e).__name__}: {e}"})

    def speaker_loop() -> None:
        try:
            out_dev = _pick_device("out", args.out_device)
            if str(args.out_device_index).strip().isdigit():
                out_dev = int(str(args.out_device_index).strip())
            if out_dev is None:
                try:
                    out_dev = sd.default.device[1]
                except Exception:  # noqa: BLE001
                    out_dev = None
            out_sr = int(sd.query_devices(out_dev)["default_samplerate"]) or 48000
            with sd.OutputStream(samplerate=out_sr, channels=2, dtype="float32",
                                 device=out_dev) as outs:
                while not stop.is_set():
                    item = play_q.get()
                    if item is None:
                        break
                    pcm, src_sr = item
                    try:
                        arr = _to_stereo_float(pcm, int(src_sr or 24000), out_sr)
                        if len(arr):
                            outs.write(arr)
                    except Exception:  # noqa: BLE001 — 单个坏音频块不杀 worker
                        continue
        except Exception as e:  # noqa: BLE001
            emit({"event": "error", "error": f"speaker: {type(e).__name__}: {e}"})

    th_mic = threading.Thread(target=mic_loop, name="omni-mic", daemon=True)
    th_spk = threading.Thread(target=speaker_loop, name="omni-speaker", daemon=True)
    th_mic.start()
    th_spk.start()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        cmd = req.get("cmd")
        if cmd == "start_mic":
            started.set()
        elif cmd == "play":
            try:
                pcm = base64.b64decode(str(req.get("pcm16_b64") or ""))
            except Exception:  # noqa: BLE001
                continue
            if pcm:
                play_q.put((pcm, int(req.get("sample_rate") or 24000)))
        elif cmd == "quit":
            break
    stop.set()
    started.set()
    play_q.put(None)
    time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
