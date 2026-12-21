#!/usr/bin/env python3
"""SenseVoiceSmall ONNX worker（在 ~/code/ai/voice-venv 里运行）。

stdin/stdout JSON lines：
  {"id":1,"cmd":"transcribe_wav","wav":"/path/a.wav"}
  {"id":2,"cmd":"transcribe_pcm","pcm16_b64":"...","sample_rate":16000}
  {"id":3,"cmd":"record","seconds":3.5}
  {"id":4,"cmd":"ping"} / {"cmd":"quit"}
库日志全部走 stderr，stdout 只输出协议 JSON。
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import time
from math import gcd

import numpy as np
import sherpa_onnx
import soundfile as sf
from scipy.signal import resample_poly

PROTO_OUT = sys.stdout
sys.stdout = sys.stderr  # 库/第三方 print 不得污染 JSON 协议流


def emit(obj: dict) -> None:
    PROTO_OUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    PROTO_OUT.flush()


def _mono_16k(samples: np.ndarray, sr: int) -> np.ndarray:
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    sr = int(sr or 16000)
    if sr != 16000 and len(x):
        g = gcd(16000, sr)
        x = resample_poly(x, 16000 // g, sr // g).astype(np.float32)
    return np.ascontiguousarray(x, dtype=np.float32)


def main() -> int:
    ap = argparse.ArgumentParser(description="SenseVoice ONNX JSON-lines worker")
    ap.add_argument("--model-dir", default="/Users/jace/code/ai/sensevoice")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--language", default="zh")
    args = ap.parse_args()

    from pathlib import Path
    root = Path(args.model_dir).expanduser()
    model = root / "model.int8.onnx"
    if not model.exists():
        model = root / "model.onnx"
    tokens = root / "tokens.txt"
    if not model.exists() or not tokens.exists():
        emit({"event": "error", "error": f"缺 SenseVoice 模型文件：{root}"})
        return 1

    t0 = time.time()
    try:
        rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model), tokens=str(tokens),
            num_threads=max(1, int(args.threads)),
            use_itn=True, language=args.language, provider="cpu",
        )
    except Exception as e:  # noqa: BLE001
        emit({"event": "error", "error": f"{type(e).__name__}: {e}"})
        return 1
    emit({"event": "ready", "ok": True, "model": str(model),
          "load_sec": round(time.time() - t0, 2)})

    def decode(x: np.ndarray, sr: int) -> tuple[str, float]:
        x = _mono_16k(x, sr)
        if len(x) == 0:
            return "", 0.0
        stream = rec.create_stream()
        stream.accept_waveform(16000, x)
        rec.decode_stream(stream)
        return str(stream.result.text or "").strip(), len(x) / 16000.0

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as e:
            emit({"ok": False, "error": f"bad json: {e}"})
            continue
        rid = req.get("id")
        cmd = req.get("cmd")
        if cmd == "quit":
            break
        if cmd == "ping":
            emit({"id": rid, "ok": True, "event": "pong"})
            continue
        try:
            if cmd == "transcribe_wav":
                wav, sr = sf.read(str(req["wav"]), dtype="float32")
                text, dur = decode(wav, int(sr))
                emit({"id": rid, "ok": True, "text": text, "duration": round(dur, 3)})
            elif cmd == "transcribe_pcm":
                pcm = base64.b64decode(str(req.get("pcm16_b64", "")))
                arr = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                text, dur = decode(arr, int(req.get("sample_rate") or 16000))
                emit({"id": rid, "ok": True, "text": text, "duration": round(dur, 3)})
            elif cmd == "record":
                import sounddevice as sd  # 懒导入：没有麦克风的测试机不影响 ASR
                seconds = max(0.2, float(req.get("seconds") or 4.0))
                sr = int(req.get("sample_rate") or 16000)
                rec_kwargs = dict(samplerate=sr, channels=1, dtype="int16")
                device = req.get("device")
                if device not in (None, ""):
                    rec_kwargs["device"] = (int(device) if str(device).isdigit()
                                           else str(device))
                data = sd.rec(int(seconds * sr), **rec_kwargs)
                sd.wait()
                pcm = np.asarray(data, dtype="<i2").tobytes()
                emit({"id": rid, "ok": True, "pcm16_b64": base64.b64encode(pcm).decode(),
                      "sample_rate": sr})
            else:
                emit({"id": rid, "ok": False, "error": f"unknown cmd: {cmd}"})
        except Exception as e:  # noqa: BLE001
            emit({"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())