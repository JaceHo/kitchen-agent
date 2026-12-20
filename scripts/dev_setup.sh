#!/usr/bin/env bash
# Mac mini dev mimic 一键就绪：确保本机 MiniCPM-V llama.cpp 在跑 → 环境验证 →（可选）全量测试与演示。
#
# 用法：
#   ./scripts/dev_setup.sh          # 起/复用本地模型 + verify_env.py all
#   ./scripts/dev_setup.sh --full   # 再跑 全量 pytest + 旅程演示 + 六角度演示
#
# 说明：
# - dev 默认用本地 llama.cpp :8081 + 夹具帧 + console sinks，不花 MAP 配额；
#   想用官方 MAP 做云模型 mimic：source ~/.config/kitchen-agent/map.env 后再
#   export DEV_MODEL_API=https://api.modelbest.cn/v1 DEV_MODEL=MiniCPM-V-4.7-1B
# - qa/prod 的 MAP 校验只在 ~/.config/kitchen-agent/map.env 存在时自动加载；
#   不存在则 verify_env.py 对 qa 的环境变量项诚实 SKIP。
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

LLAMA_BIN="${LLAMA_SERVER_BIN:-/opt/homebrew/opt/llama.cpp/bin/llama-server}"
MODEL="${LLAMA_MODEL:-$HOME/code/ai/minicpm-v-4.6/models/MiniCPM-V-4_6-Q4_K_M.gguf}"
MMPROJ="${LLAMA_MMPROJ:-$HOME/code/ai/minicpm-v-4.6/models/mmproj-model-f16.gguf}"
LOG_DIR="${LLAMA_LOG_DIR:-$HOME/code/ai/minicpm-v-4.6/logs}"
LOG="$LOG_DIR/server.log"
PORT="${LLAMA_PORT:-8081}"
BASE="http://127.0.0.1:$PORT"
PY="${KITCHEN_PYTHON:-/opt/homebrew/opt/python@3.12/bin/python3.12}"
[ -x "$PY" ] || PY="$(command -v python3)"
PYTEST="${KITCHEN_PYTEST:-/opt/homebrew/bin/pytest}"
[ -x "$PYTEST" ] || PYTEST="$(command -v pytest)"

FULL=0
[ "${1:-}" = "--full" ] && FULL=1

alive() {
  curl -fsS --max-time 2 "$BASE/v1/models" >/dev/null 2>&1
}

if alive; then
  echo "[dev_setup] llama.cpp 已在运行：${BASE}"
else
  if [ ! -x "${LLAMA_BIN}" ]; then
    echo "[dev_setup][FAIL] 找不到 llama-server：${LLAMA_BIN}" >&2
    exit 1
  fi
  if [ ! -f "$MODEL" ] || [ ! -f "${MMPROJ}" ]; then
    echo "[dev_setup][FAIL] 缺模型文件：${MODEL} / ${MMPROJ}" >&2
    exit 1
  fi
  mkdir -p "$LOG_DIR"
  echo "[dev_setup] 启动 llama.cpp :${PORT}（日志 ${LOG}）"
  nohup "${LLAMA_BIN}" -m "$MODEL" --mmproj "${MMPROJ}" \
    --host 127.0.0.1 --port "$PORT" --ctx-size 4096 \
    --temp 0.7 --top-p 0.9 --repeat-penalty 1.1 \
    --n-gpu-layers 99 --flash-attn on --cache-ram 512 \
    --log-file "${LOG}" >>"${LOG}" 2>&1 &
  PID=$!
  echo "$PID" > "$LOG_DIR/server.pid"
  READY=0
  for _ in $(seq 1 90); do
    if alive; then READY=1; break; fi
    if ! kill -0 "$PID" 2>/dev/null; then break; fi
    sleep 1
  done
  if [ "$READY" != "1" ]; then
    echo "[dev_setup][FAIL] llama.cpp 90s 内未就绪，查看 ${LOG}" >&2
    tail -5 "${LOG}" >&2 || true
    exit 1
  fi
  echo "[dev_setup] llama.cpp 就绪（pid ${PID}）"
fi

# 本机私密 MAP env（chmod 600，仓库外）；已显式设置的环境变量优先
if [ -f "$HOME/.config/kitchen-agent/map.env" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$HOME/.config/kitchen-agent/map.env"
  set +a
  echo "[dev_setup] 已加载 ~/.config/kitchen-agent/map.env（MAP key 已脱敏，不打印）"
fi

export KITCHEN_ENV="${KITCHEN_ENV:-dev}"
echo "[dev_setup] verify_env.py all（当前 KITCHEN_ENV=${KITCHEN_ENV}）"
"$PY" scripts/verify_env.py all
RC=$?
if [ "$RC" != "0" ]; then
  echo "[dev_setup][FAIL] 环境验证有 FAIL" >&2
  exit "$RC"
fi

if [ "$FULL" = "1" ]; then
  echo "[dev_setup] 全量 pytest"
  KITCHEN_ENV=dev "$PYTEST" tests/ -q || exit 1
  echo "[dev_setup] 用户旅程演示（dev mimic）"
  KITCHEN_ENV=dev "$PY" scripts/journey_demo.py || exit 1
  echo "[dev_setup] 六角度演示"
  KITCHEN_ENV=dev "$PY" scripts/demo_dev_angles.py || exit 1
  echo "[dev_setup] 黄金路径 + 断网降级 + 证据链"
  KITCHEN_ENV=dev "$PY" scripts/golden_path_demo.py || exit 1
  echo "[dev_setup] 口径守卫（隐私/效果表述 + 菜谱数字一致）"
  KITCHEN_ENV=dev "$PY" scripts/claims_lint.py || exit 1
  echo "[dev_setup] 评审证据包（dev 硬闸 + PENDING 清单）"
  KITCHEN_ENV=dev "$PY" scripts/review_packet.py || exit 1
  echo "[dev_setup] 板端 preflight 演练（dev-host：板专属项如实 SKIP）"
  KITCHEN_ENV=dev "$PY" scripts/board_preflight.py --output data/board_preflight.dev.json || exit 1
fi

echo "[dev_setup] 完成：Mac mini dev mimic 就绪"