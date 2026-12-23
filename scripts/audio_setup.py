#!/usr/bin/env python3
"""按模式探测 / 校验 Mac 音频输入输出设备（dev / qa 分离设备）。

背景：Mac 系统默认输出可能被虚拟声卡（ToDesk Virtual Audio / Cam.OnSoundBridge）
占住；dev 本机语音与 qa 声学回环都需要「显式设备 + 输入/输出分离」：
- dev：本机语音 ASR 输入（USB 麦克风）与 TTS 输出（Mac mini 扬声器）分离；
- qa ：Mac 侧测试夹具播放「模拟人声」给松果CAM 板载麦克风听，同时可用
       另一只 USB 麦克风采集/监听房间与板端扬声器（播放/采集设备分离）。
  qa 板自身的音频仍走板载 card 0（plughw:0,1 / 内置麦），不改 env/qa.yaml。

用法（用系统 Python 即可，内部自动调 ~/code/ai/voice-venv 里的 sounddevice）：
  python3 scripts/audio_setup.py devices
  python3 scripts/audio_setup.py probe --mode dev --write-env
  python3 scripts/audio_setup.py probe --mode qa  --write-env
  python3 scripts/audio_setup.py check --mode dev
  python3 scripts/audio_setup.py env   --mode qa
  source ~/.config/zaoling/audio.env   # 或由 scripts/dev_setup.sh 自动加载

探测方式：播放 tests/fixtures/audio/voxcpm2_guantuo_48k.wav 到候选输出设备、
用候选输入设备同时录音（scripts/dev_audio_loop.py roundtrip），选 RMS 最大的
非虚拟设备对；设备名带 USB/麦克风/摄像头等均作为 USB 候选参与实测，不靠猜。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "scripts" / "dev_audio_loop.py"
DEFAULT_PROBE_WAV = ROOT / "tests" / "fixtures" / "audio" / "voxcpm2_guantuo_48k.wav"
DEFAULT_ENV_FILE = Path.home() / ".config" / "zaoling" / "audio.env"

# 虚拟/回环设备：不作为「人声模仿」或「麦克风采集」的首选
VIRTUAL_KEYWORDS = ("soundbridge", "todesk", "virtual", "blackhole", "loopback",
                    "soundflower", "aggregate", "multi-output")

DEV_ENV_KEYS = (
    "KITCHEN_VOICE_INPUT_DEVICE",
    "KITCHEN_VOICE_OUTPUT_DEVICE",
    "KITCHEN_OMNI_INPUT_DEVICE",
    "KITCHEN_OMNI_OUTPUT_DEVICE",
    "KITCHEN_TEST_MIC_DEVICE",
    "KITCHEN_TEST_SPEAKER_DEVICE",
)
QA_ENV_KEYS = (
    "KITCHEN_QA_PLAYBACK_DEVICE",
    "KITCHEN_QA_CAPTURE_DEVICE",
)


def voice_python() -> str:
    cand = os.environ.get("KITCHEN_VOICE_PYTHON")
    if cand:
        return str(Path(cand).expanduser())
    p = Path.home() / "code" / "ai" / "voice-venv" / "bin" / "python"
    if p.is_file():
        return str(p)
    return sys.executable


def is_virtual(name: str) -> bool:
    low = str(name or "").lower()
    return any(k in low for k in VIRTUAL_KEYWORDS)


def is_usb_name(name: str) -> bool:
    low = str(name or "").lower()
    return ("usb" in low or "ugreen" in low or "emeet" in low
            or "webcam" in low or "smartcam" in low)


def _run_helper(args: list[str], timeout: float = 30.0) -> dict:
    proc = subprocess.run(
        [voice_python(), str(HELPER), *args],
        capture_output=True, text=True, timeout=timeout, cwd=str(ROOT))
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(err or f"dev_audio_loop failed rc={proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"dev_audio_loop 输出非 JSON：{proc.stdout[:200]!r}") from e


def list_devices() -> dict:
    return _run_helper(["devices"])


def candidates(devices: list[dict], kind: str, *,
               include_virtual: bool = False,
               usb_only: bool = False) -> list[dict]:
    ch = "max_input_channels" if kind == "in" else "max_output_channels"
    out = []
    for d in devices:
        if int(d.get(ch) or 0) <= 0:
            continue
        name = str(d.get("name") or "").strip()
        if not include_virtual and is_virtual(name):
            continue
        if usb_only and not is_usb_name(name):
            continue
        out.append(d)
    return out


def _candidate_specs(devices: list[dict], kind: str, explicit: str,
                     *, usb_only: bool = False) -> list[str]:
    if explicit:
        return [explicit]
    cands = candidates(devices, kind, usb_only=usb_only)
    if not cands:
        cands = candidates(devices, kind, include_virtual=False)
    # 去重同名同方向的设备，优先索引小的（输入/输出同名设备由 helper 按能力过滤）
    seen: set[str] = set()
    specs: list[str] = []
    for d in cands:
        nm = str(d["name"]).strip()
        if nm in seen:
            continue
        seen.add(nm)
        specs.append(nm)
    return specs


def probe_pairs(wav: str, out_specs: list[str], in_specs: list[str],
                lead: float = 0.12, tail: float = 0.5) -> dict:
    """逐对播放/录音测 RMS，返回 best + 每对明细。"""
    results = []
    with tempfile.TemporaryDirectory(prefix="zaoling-audio-probe-") as td:
        for oi, out_dev in enumerate(out_specs):
            for ii, in_dev in enumerate(in_specs):
                rec = str(Path(td) / f"probe_{oi}_{ii}.wav")
                try:
                    meta = _run_helper([
                        "roundtrip", "--wav", str(wav), "--out", rec,
                        "--out-device", str(out_dev), "--in-device", str(in_dev),
                        "--lead", str(lead), "--tail", str(tail),
                    ], timeout=25.0)
                    results.append({
                        "out_device": str(out_dev),
                        "in_device": str(in_dev),
                        "out_name": meta.get("out_device"),
                        "in_name": meta.get("in_device"),
                        "peak": float(meta.get("peak") or 0.0),
                        "rms": float(meta.get("rms") or 0.0),
                        "ok": True,
                    })
                except Exception as e:  # noqa: BLE001
                    results.append({
                        "out_device": str(out_dev),
                        "in_device": str(in_dev),
                        "ok": False,
                        "error": str(e)[:200],
                    })
    ok = [r for r in results if r.get("ok") and r.get("rms", 0.0) > 0.0]
    best = max(ok, key=lambda r: (r["rms"], r["peak"])) if ok else None
    return {"best": best, "trials": results}


def env_values_for_mode(mode: str, best: dict) -> dict[str, str]:
    out_name = str(best.get("out_name") or best.get("out_device") or "")
    in_name = str(best.get("in_name") or best.get("in_device") or "")
    if mode == "dev":
        return {
            "KITCHEN_VOICE_INPUT_DEVICE": in_name,
            "KITCHEN_VOICE_OUTPUT_DEVICE": out_name,
            "KITCHEN_OMNI_INPUT_DEVICE": in_name,
            "KITCHEN_OMNI_OUTPUT_DEVICE": out_name,
            "KITCHEN_TEST_MIC_DEVICE": in_name,
            "KITCHEN_TEST_SPEAKER_DEVICE": out_name,
        }
    if mode == "qa":
        return {
            "KITCHEN_QA_PLAYBACK_DEVICE": out_name,
            "KITCHEN_QA_CAPTURE_DEVICE": in_name,
        }
    raise ValueError(f"不支持的 mode：{mode!r}（只支持 dev/qa）")


def _quote(val: str) -> str:
    return '"' + str(val).replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_env_file(values: dict[str, str], path: Path = DEFAULT_ENV_FILE) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    merged = read_env_file(path)
    merged.update(values)
    lines = ["# ZaoLing 本机音频设备路由（scripts/audio_setup.py 生成，600 权限）"]
    for k in (*DEV_ENV_KEYS, *QA_ENV_KEYS):
        if k in merged:
            lines.append(f"{k}={_quote(merged[k])}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def read_env_file(path: Path = DEFAULT_ENV_FILE) -> dict[str, str]:
    out: dict[str, str] = {}
    path = Path(path)
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] == '"':
            # 与 shell source 语义一致：双引号内还原 \" / \\ 转义
            v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        elif len(v) >= 2 and v[0] == v[-1] == "'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def _find_device(devices: list[dict], spec: str, kind: str) -> dict | None:
    ch = "max_input_channels" if kind == "in" else "max_output_channels"
    spec = str(spec or "").strip()
    if not spec:
        return None
    if spec.isdigit():
        idx = int(spec)
        d = next((x for x in devices if int(x.get("index", -1)) == idx), None)
        return d if d and int(d.get(ch) or 0) > 0 else None
    exact = [x for x in devices
             if str(x.get("name", "")).strip() == spec and int(x.get(ch) or 0) > 0]
    if exact:
        return exact[0]
    partial = [x for x in devices
               if spec.lower() in str(x.get("name", "")).lower()
               and int(x.get(ch) or 0) > 0]
    return partial[0] if len(partial) == 1 else None


def check_mode(mode: str, env: dict[str, str] | None = None) -> dict:
    env = dict(os.environ) | dict(env or {})
    devices = list_devices().get("devices", [])
    if mode == "dev":
        in_spec = env.get("KITCHEN_VOICE_INPUT_DEVICE") or env.get("KITCHEN_OMNI_INPUT_DEVICE") or ""
        out_spec = env.get("KITCHEN_VOICE_OUTPUT_DEVICE") or env.get("KITCHEN_OMNI_OUTPUT_DEVICE") or ""
        in_key, out_key = "KITCHEN_VOICE_INPUT_DEVICE", "KITCHEN_VOICE_OUTPUT_DEVICE"
    elif mode == "qa":
        in_spec = env.get("KITCHEN_QA_CAPTURE_DEVICE") or ""
        out_spec = env.get("KITCHEN_QA_PLAYBACK_DEVICE") or ""
        in_key, out_key = "KITCHEN_QA_CAPTURE_DEVICE", "KITCHEN_QA_PLAYBACK_DEVICE"
    else:
        raise ValueError(f"不支持的 mode：{mode!r}（只支持 dev/qa）")
    in_dev = _find_device(devices, in_spec, "in")
    out_dev = _find_device(devices, out_spec, "out")
    checks = {
        "mode": mode,
        "in_key": in_key, "in_spec": in_spec,
        "in_found": bool(in_dev), "in_name": (in_dev or {}).get("name"),
        "out_key": out_key, "out_spec": out_spec,
        "out_found": bool(out_dev), "out_name": (out_dev or {}).get("name"),
        "separate_devices": bool(in_spec and out_spec and in_spec != out_spec),
    }
    checks["ok"] = bool(checks["in_found"] and checks["out_found"]
                        and checks["separate_devices"])
    return checks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ZaoLing dev/qa Mac 音频设备探测与分离路由")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices", help="列出本机音频设备（JSON）")
    p_probe = sub.add_parser("probe", help="播放夹具人声实测并选最佳输入/输出设备对")
    p_probe.add_argument("--mode", choices=("dev", "qa"), default="dev")
    p_probe.add_argument("--out-device", default="")
    p_probe.add_argument("--in-device", default="")
    p_probe.add_argument("--wav", default=str(DEFAULT_PROBE_WAV))
    p_probe.add_argument("--write-env", action="store_true")
    p_probe.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    p_chk = sub.add_parser("check", help="校验当前环境/audio.env 的设备分离配置")
    p_chk.add_argument("--mode", choices=("dev", "qa"), default="dev")
    p_chk.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    p_env = sub.add_parser("env", help="打印可 source 的 shell export（不探测）")
    p_env.add_argument("--mode", choices=("dev", "qa"), default="dev")
    p_env.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    args = ap.parse_args(argv)

    try:
        if args.cmd == "devices":
            data = list_devices()
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "probe":
            data = list_devices()
            devs = data.get("devices", [])
            wav = Path(args.wav).expanduser()
            if not wav.is_file():
                raise RuntimeError(f"探测 WAV 不存在：{wav}")
            out_specs = _candidate_specs(devs, "out", args.out_device)
            in_specs = _candidate_specs(devs, "in", args.in_device)
            if not out_specs or not in_specs:
                raise RuntimeError("没有可用的输入/输出设备（或全是虚拟设备）")
            res = probe_pairs(str(wav), out_specs, in_specs)
            best = res.get("best")
            if not best:
                raise RuntimeError(f"探测无有效信号：{json.dumps(res['trials'], ensure_ascii=False)[:500]}")
            values = env_values_for_mode(args.mode, best)
            out = {"mode": args.mode, "best": best,
                   "env": values, "trials": res["trials"]}
            if args.write_env:
                p = write_env_file(values, Path(args.env_file).expanduser())
                out["env_file"] = str(p)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "check":
            # 先读 audio.env 再叠加当前 env（当前 env 优先）
            file_env = read_env_file(Path(args.env_file).expanduser())
            merged = file_env | {k: v for k, v in os.environ.items() if k in (*DEV_ENV_KEYS, *QA_ENV_KEYS)}
            res = check_mode(args.mode, merged)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        if args.cmd == "env":
            file_env = read_env_file(Path(args.env_file).expanduser())
            keys = DEV_ENV_KEYS if args.mode == "dev" else QA_ENV_KEYS
            for k in keys:
                if k in file_env:
                    print(f"export {k}={_quote(file_env[k])}")
            return 0
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
