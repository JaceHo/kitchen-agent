#!/bin/sh
# kitchen-agent dev-only 本机模型服务统一入口。
#
# 只服务 Mac 本地 dev（KITCHEN_ENV=dev）；qa/prod 一律拒绝。
# 服务：
#   voice  SenseVoice(ASR) + VoxCPM2(TTS)      端口 8095
#   omni   MiniCPM-o 4.5（llama-omni-server）  端口 19080
#
# 用法：
#   misc_service/dev.sh <voice|omni> {prepare|start|stop|restart|status|env|logs|...}
#   misc_service/dev.sh {prepare|start|stop|restart|status|env|mic|logs} ...
#     ↑ 省略服务名时默认 voice（兼容旧 scripts/voice_dev.sh 用法）
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

usage() {
  cat <<'EOF'
用法：
  misc_service/dev.sh <voice|omni> <prepare|start|stop|restart|status|env|logs> [选项]
  misc_service/dev.sh <prepare|start|stop|restart|status|env|mic|logs> [选项]   # 默认 voice（兼容）
  misc_service/dev.sh list

仅支持 KITCHEN_ENV=dev；qa/prod 返回码 2。
  voice: SenseVoice ASR + VoxCPM2 TTS（:8095）
  omni : MiniCPM-o 4.5 本机 llama-omni-server（:19080，smoke 验证 omni_init）
EOF
}

if [ $# -eq 0 ]; then
  usage >&2
  exit 2
fi

case "$1" in
  -h|--help|help)
    usage
    exit 0
    ;;
  list)
    printf '%s\n' voice omni
    exit 0
    ;;
  prepare|start|stop|restart|status|env|mic|logs)
    set -- voice "$@"
    ;;
  voice|omni)
    if [ $# -lt 2 ]; then
      usage >&2
      exit 2
    fi
    ;;
  *)
    echo "misc_service/dev.sh: 未知服务或子命令：$1" >&2
    usage >&2
    exit 2
    ;;
esac

SVC=$1
shift

if [ -n "${KITCHEN_PYTHON:-}" ]; then
  PY="$KITCHEN_PYTHON"
elif [ -x /opt/homebrew/opt/python@3.12/bin/python3.12 ]; then
  PY=/opt/homebrew/opt/python@3.12/bin/python3.12
else
  PY=python3
fi

case "$SVC" in
  voice) exec "$PY" -m kitchen.voice_ctl "$@" ;;
  omni)  exec "$PY" -m misc_service.omni_ctl "$@" ;;
esac