#!/bin/sh
# dev 本机语音模型生命周期入口：SenseVoice(ASR) + VoxCPM2(TTS)，模型在 ~/code/ai/。
# 用法：scripts/voice_dev.sh {prepare|start|stop|restart|status|env|mic|logs}
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
if [ -n "${KITCHEN_PYTHON:-}" ]; then
  PY="$KITCHEN_PYTHON"
elif [ -x /opt/homebrew/opt/python@3.12/bin/python3.12 ]; then
  PY=/opt/homebrew/opt/python@3.12/bin/python3.12
else
  PY=python3
fi
exec "$PY" -m kitchen.voice_ctl "$@"