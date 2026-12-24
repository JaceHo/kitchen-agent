#!/usr/bin/env python3
"""给板上 SenseVoice 服务幂等补 `/asr_pcm` 原始 PCM 端点。

背景：maix.sensevoice 客户端 refer() 会把 56k 采样转成 Python float list 再
json.dumps 成 ~1.1MB JSON 发给本机服务，板端实测单次约 0.3–0.6s CPU；改为
POST raw PCM 可把这部分 CPU 从 App 常驻线程去掉。部署脚本会在重启 App 前
调用本脚本；服务端若已是新版则原样退出（CHANGED=0）。
"""
from __future__ import annotations

import os
import py_compile
import re
import shutil
import sys
import tempfile
from pathlib import Path

MARKER = "# KITCHEN_ASR_PCM_ENDPOINT_V1"
DEFAULT_SERVER = "/root/models/sensevoice-maixcam2/server.py"

ENDPOINT = f'''

{MARKER}
@app.post("/asr_pcm")
async def recognize_speech_pcm(request: Request):
    """Raw 16k/16bit mono PCM in, JSON text out (avoids float-list JSON)."""
    try:
        if asr_model is None:
            raise HTTPException(status_code=503, detail="ASR model not loaded")
        pcm_bytes = await request.body()
        if not pcm_bytes or len(pcm_bytes) % 2:
            raise HTTPException(status_code=400, detail="Expected 16-bit mono PCM bytes")
        np_audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        result = asr_model.infer_waveform(np_audio, "auto")
        return JSONResponse(content={{"text": result}})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"PCM recognition error: {{str(e)}}")
        raise HTTPException(status_code=500, detail=str(e))
'''


def resolve_server(arg: str | None = None) -> Path:
    if arg:
        return Path(arg)
    env_file = Path("/tmp/sensevoice.service.env")
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("SERVER_FILE="):
                val = line.split("=", 1)[1].strip()
                if val:
                    return Path(val)
    except OSError:
        pass
    return Path(DEFAULT_SERVER)


def patch_text(src: str) -> str:
    if MARKER in src:
        return src
    if "from fastapi import" in src:
        if not re.search(r"from fastapi import[^\n]*\bRequest\b", src):
            src = re.sub(
                r"(from fastapi import[^\n]*)",
                lambda m: m.group(1) + ", Request",
                src, count=1,
            )
    else:
        src = "from fastapi import Request\n" + src
    m = re.search(r'if\s+__name__\s*==\s*[\'"]__main__[\'"]\s*:', src)
    if m:
        src = src[:m.start()] + ENDPOINT + "\n\n" + src[m.start():]
    else:
        src = src + ENDPOINT
    return src


def main() -> int:
    server = resolve_server(sys.argv[1] if len(sys.argv) > 1 else None)
    if not server.exists():
        print(f"ERROR=missing_server path={server}")
        return 2
    src = server.read_text(encoding="utf-8")
    if MARKER in src:
        print(f"CHANGED=0 path={server}")
        return 0
    new_src = patch_text(src)
    try:
        compile(new_src, str(server), "exec")
    except SyntaxError as e:
        print(f"ERROR=syntax path={server} detail={e}")
        return 3
    backup = server.with_name(server.name + ".zaoling-bak")
    if not backup.exists():
        shutil.copy2(server, backup)
    fd, tmp = tempfile.mkstemp(prefix=server.name + ".", dir=str(server.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_src)
        os.replace(tmp, server)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        py_compile.compile(str(server), doraise=True)
    except Exception:
        # 理论上不会发生：上面已 compile 通过；保留原文件安全网
        shutil.copy2(backup, server)
        print(f"ERROR=py_compile_restored path={server}")
        return 4
    print(f"CHANGED=1 path={server} bytes={len(new_src)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
