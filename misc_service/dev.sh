#!/bin/sh
# kitchen-agent dev-only 本机模型服务统一入口。
#
# 只服务 Mac 本地 dev（KITCHEN_ENV=dev）；qa/prod 一律拒绝。
# 服务：
#   vlm    MiniCPM-V 4.6（llama-server）        端口 8081
#   voice  SenseVoice(ASR) + VoxCPM2(TTS)      端口 8095
#   omni   MiniCPM-o 4.5（llama-omni-server）  端口 19080
#
# 用法：
#   misc_service/dev.sh <vlm|voice|omni> {prepare|start|stop|restart|status|env|logs|...}
#   misc_service/dev.sh up [vlm voice omni all ...] [--keep]   # 拉起并保留（排障/手动）
#   misc_service/dev.sh down [vlm voice omni all ...]           # 停止（默认 all）
#   misc_service/dev.sh run [--keep] [services...] -- <cmd...>  # 自动拉起 → 跑命令 → 自动释放
#   misc_service/dev.sh test [--keep] [pytest 参数...]          # run + pytest（默认拉 vlm）
#   misc_service/dev.sh mimic {env|check|test} [...]           # dev 全 mimic：三模型 + 虚拟设备
#   misc_service/dev.sh status-all                              # 三个服务运行态总览
#   misc_service/dev.sh {prepare|start|stop|restart|status|env|mic|logs} ...
#     ↑ 省略服务名时默认 voice（兼容旧 scripts/voice_dev.sh 用法）
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

usage() {
  cat <<'EOF'
用法：
  misc_service/dev.sh <vlm|voice|omni> <prepare|start|stop|restart|status|env|logs> [选项]
  misc_service/dev.sh <prepare|start|stop|restart|status|env|mic|logs> [选项]   # 默认 voice（兼容）
  misc_service/dev.sh up [vlm voice omni all ...] [--keep]
  misc_service/dev.sh down [vlm voice omni all ...]
  misc_service/dev.sh run [--keep] [services...] -- <command...>
  misc_service/dev.sh test [--keep] [pytest 参数...]
  misc_service/dev.sh mimic {env|check|test} [选项]
  misc_service/dev.sh status-all
  misc_service/dev.sh list

仅支持 KITCHEN_ENV=dev；qa/prod 返回码 2。
  vlm  : MiniCPM-V 4.6 本机 llama-server（:8081）
  voice: SenseVoice ASR + VoxCPM2 TTS（:8095）
  omni : MiniCPM-o 4.5 本机 llama-omni-server（:19080，smoke 验证 omni_init）
  mimic: 全 mimic 环境：强制三模型都走本机 + 虚拟麦克风/扬声器/相机/手机 + 无云端
EOF
}

dev_only() {
  case "${KITCHEN_ENV:-dev}" in
    ""|dev) ;;
    *)
      echo "misc_service/dev.sh 仅支持 dev 模式（当前 KITCHEN_ENV=${KITCHEN_ENV}）；qa/prod 走板端 / 官方 MAP 链路，不启动 Mac 本机模型" >&2
      exit 2
      ;;
  esac
}

if [ $# -eq 0 ]; then
  usage >&2
  exit 2
fi

if [ -n "${KITCHEN_PYTHON:-}" ]; then
  PY="$KITCHEN_PYTHON"
elif [ -x /opt/homebrew/opt/python@3.12/bin/python3.12 ]; then
  PY=/opt/homebrew/opt/python@3.12/bin/python3.12
else
  PY=python3
fi

case "$1" in
  -h|--help|help)
    usage
    exit 0
    ;;
  list)
    printf '%s\n' voice omni vlm
    exit 0
    ;;
  up|down|run)
    dev_only
    exec "$PY" -m misc_service.lifecycle "$@"
    ;;
  status-all)
    dev_only
    exec "$PY" -m misc_service.lifecycle status
    ;;
  mimic)
    dev_only
    shift
    exec "$PY" -m misc_service.mimic_ctl "$@"
    ;;
  test)
    dev_only
    shift
    if [ -n "${KITCHEN_PYTEST:-}" ]; then
      PYTEST="$KITCHEN_PYTEST"
    elif [ -x /opt/homebrew/bin/pytest ]; then
      PYTEST=/opt/homebrew/bin/pytest
    else
      PYTEST="$(command -v pytest)"
    fi
    SVCS="${KITCHEN_DEV_TEST_SERVICES:-vlm}"
    if [ "${1:-}" = "--keep" ]; then
      shift
      exec "$PY" -m misc_service.lifecycle run --keep $SVCS -- "$PYTEST" "$@"
    fi
    exec "$PY" -m misc_service.lifecycle run $SVCS -- "$PYTEST" "$@"
    ;;
  prepare|start|stop|restart|status|env|mic|logs)
    set -- voice "$@"
    ;;
  vlm|voice|omni)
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

case "$SVC" in
  vlm)   exec "$PY" -m misc_service.vlm_ctl "$@" ;;
  voice) exec "$PY" -m kitchen.voice_ctl "$@" ;;
  omni)  exec "$PY" -m misc_service.omni_ctl "$@" ;;
esac