#!/usr/bin/env python3
"""VoxCPM2 本地 TTS worker（在 ~/code/ai/voice-venv 里运行，Apple Silicon MPS/CPU）。

stdin/stdout JSON lines：
  {"id":1,"cmd":"speak","text":"灶台有明火","out_wav":"/tmp/a.wav","timesteps":4}
  {"id":2,"cmd":"ping"} / {"cmd":"quit"}
加载一次约 20s+，之后按句合成；库日志全部走 stderr。
"""
from __future__ import annotations

import argparse
import json
import sys
import time

PROTO_OUT = sys.stdout
sys.stdout = sys.stderr


def emit(obj: dict) -> None:
    PROTO_OUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    PROTO_OUT.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="VoxCPM2 local TTS JSON-lines worker")
    ap.add_argument("--model-dir", default="/Users/jace/code/ai/voxcpm2")
    ap.add_argument("--device", default="auto", choices=["auto", "mps", "cpu"])
    ap.add_argument("--timesteps", type=int, default=4)
    args = ap.parse_args()

    t0 = time.time()
    try:
        from voxcpm import VoxCPM
        model = VoxCPM.from_pretrained(
            args.model_dir,
            device=None if args.device == "auto" else args.device,
            optimize=False,
            load_denoiser=False,
        )
        sr = int(getattr(model.tts_model, "sample_rate", 48000))
    except Exception as e:  # noqa: BLE001
        emit({"event": "error", "error": f"{type(e).__name__}: {e}"})
        return 1
    emit({"event": "ready", "ok": True, "sample_rate": sr,
          "load_sec": round(time.time() - t0, 2),
          "device": args.device})

    from pathlib import Path
    import soundfile as sf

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
        if cmd != "speak":
            emit({"id": rid, "ok": False, "error": f"unknown cmd: {cmd}"})
            continue
        try:
            text = str(req.get("text") or "").strip()
            if not text:
                raise ValueError("empty text")
            out = Path(str(req.get("out_wav") or ""))
            if not str(out):
                raise ValueError("empty out_wav")
            out.parent.mkdir(parents=True, exist_ok=True)
            steps = max(1, int(req.get("timesteps") or args.timesteps))
            t1 = time.time()
            wav = model.generate(text, inference_timesteps=steps)
            sf.write(str(out), wav, sr)
            dur = len(wav) / float(sr)
            emit({"id": rid, "ok": True, "wav": str(out),
                  "sample_rate": sr, "seconds": round(dur, 3),
                  "gen_sec": round(time.time() - t1, 2)})
        except Exception as e:  # noqa: BLE001
            emit({"id": rid, "ok": False, "error": f"{type(e).__name__}: {e}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())