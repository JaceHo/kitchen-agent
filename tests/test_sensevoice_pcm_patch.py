#!/usr/bin/env python3
"""SenseVoice /asr_pcm 幂等补丁脚本测试。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "patch_sensevoice_pcm.py"


def test_patch_sensevoice_pcm_idempotent_and_compiles(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        "from fastapi import FastAPI, HTTPException, Body\n"
        "app = FastAPI()\n\n"
        "if __name__ == '__main__':\n"
        "    print('run')\n",
        encoding="utf-8",
    )
    r1 = subprocess.run([sys.executable, str(SCRIPT), str(server)],
                        capture_output=True, text=True, check=True)
    assert "CHANGED=1" in r1.stdout, r1.stdout + r1.stderr
    src = server.read_text(encoding="utf-8")
    assert "KITCHEN_ASR_PCM_ENDPOINT_V1" in src
    assert "Request" in src.splitlines()[0]
    assert "/asr_pcm" in src
    assert src.index("/asr_pcm") < src.index("if __name__ == '__main__':")
    assert (tmp_path / "server.py.zaoling-bak").exists()
    compile(src, str(server), "exec")

    r2 = subprocess.run([sys.executable, str(SCRIPT), str(server)],
                        capture_output=True, text=True, check=True)
    assert "CHANGED=0" in r2.stdout, r2.stdout + r2.stderr
    assert server.read_text(encoding="utf-8") == src
