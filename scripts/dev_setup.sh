#!/usr/bin/env bash
# Mac mini dev mimic 一键就绪：自动拉起本机 dev 模型服务 → 环境验证 →（可选）全量测试与演示；
# 退出时自动释放本次拉起的服务（释放内存与端口；已在运行的外部服务只复用不接管）。
#
# 用法：
#   ./scripts/dev_setup.sh          # 自动拉起本机服务 + verify_env.py all
#   ./scripts/dev_setup.sh --full   # 再跑 全量 pytest + 旅程演示 + 六角度演示
#   ./scripts/dev_setup.sh --mimic  # dev 全 mimic 回归：vlm→voice→omni 分阶段自动启停
#
# 服务默认 vlm + voice（MiniCPM-V :8081 + SenseVoice/VoxCPM2 :8095）；
# 可用 KITCHEN_DEV_SETUP_SERVICES="vlm" 或 "vlm voice omni" 覆盖（omni 约 8.3G，注意内存）。
# 排障想保留服务：KITCHEN_DEV_KEEP_SERVICES=1 ./scripts/dev_setup.sh
# 禁用自动启停：KITCHEN_DEV_AUTOSTART=0 ./scripts/dev_setup.sh（则需自行先起服务）
#
# 说明：
# - dev 默认用本地 llama.cpp :8081 + 夹具帧 + console sinks，不花 MAP 配额；
#   想用官方 MAP 做云模型 mimic：source ~/.config/zaoling/map.env 后再
#   export DEV_MODEL_API=https://api.modelbest.cn/v1 DEV_MODEL=MiniCPM-V-4.7-1B
# - qa/prod 的 MAP 校验只在 ~/.config/zaoling/map.env 存在时自动加载；
#   不存在则 verify_env.py 对 qa 的环境变量项诚实 SKIP。
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# dev 全 mimic 一键回归：交给 mimic_ctl 分 vlm→voice→omni 三阶段（每阶段自带租约/释放）
if [ "${1:-}" = "--mimic" ]; then
  shift
  exec "$ROOT/misc_service/dev.sh" mimic test "$@"
fi

# 外层由 misc_service/dev.sh run 持租约：自动拉起缺失服务，脚本退出（含失败）时自动 stop。
if [ "${KITCHEN_DEV_LEASE_ACTIVE:-}" != "1" ] && [ "${KITCHEN_DEV_AUTOSTART:-1}" != "0" ]; then
  SVCS="${KITCHEN_DEV_SETUP_SERVICES:-vlm voice}"
  exec "$ROOT/misc_service/dev.sh" run $SVCS -- "$0" "$@"
fi

PORT="${KITCHEN_VLM_PORT:-8081}"
BASE="http://127.0.0.1:$PORT"
PY="${KITCHEN_PYTHON:-/opt/homebrew/opt/python@3.12/bin/python3.12}"
[ -x "$PY" ] || PY="$(command -v python3)"
PYTEST="${KITCHEN_PYTEST:-/opt/homebrew/bin/pytest}"
[ -x "$PYTEST" ] || PYTEST="$(command -v pytest)"

FULL=0
[ "${1:-}" = "--full" ] && FULL=1

if curl -fsS --max-time 2 "$BASE/v1/models" >/dev/null 2>&1; then
  echo "[dev_setup] 本机模型服务已就绪：${BASE}（退出时由 dev 生命周期自动释放本次拉起的服务）"
elif [ "${KITCHEN_DEV_AUTOSTART:-1}" = "0" ]; then
  echo "[dev_setup][FAIL] KITCHEN_DEV_AUTOSTART=0 且本机模型不可达：${BASE}" >&2
  exit 1
fi

# 本机私密 MAP env（chmod 600，仓库外）；已显式设置的环境变量优先
if [ -f "$HOME/.config/zaoling/map.env" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$HOME/.config/zaoling/map.env"
  set +a
  echo "[dev_setup] 已加载 ~/.config/zaoling/map.env（MAP key 已脱敏，不打印）"
fi

# 本机声卡路由（dev/qa 分离输入输出；scripts/audio_setup.py 探测生成，600 权限）。
# 默认 auto：缺失/失效时自动探测一次；KITCHEN_AUDIO_SETUP=0 关闭，=require 时校验失败即退出。
AUDIO_SETUP="${KITCHEN_AUDIO_SETUP:-auto}"
AUDIO_ENV_FILE="${KITCHEN_AUDIO_ENV_FILE:-$HOME/.config/zaoling/audio.env}"
if [ "$AUDIO_SETUP" != "0" ]; then
  _audio_check() {
    "$PY" scripts/audio_setup.py check --mode "$1" --env-file "$AUDIO_ENV_FILE" >/dev/null 2>&1
  }
  _audio_source() {
    if [ -f "$AUDIO_ENV_FILE" ]; then
      set -a
      # shellcheck disable=SC1090
      . "$AUDIO_ENV_FILE"
      set +a
      echo "[dev_setup] 已加载 ${AUDIO_ENV_FILE}（本机音频设备路由）"
      return 0
    fi
    return 1
  }
  if ! _audio_source; then
    if [ "$AUDIO_SETUP" = "auto" ]; then
      echo "[dev_setup] 未找到 ${AUDIO_ENV_FILE}，自动探测本机音频设备（dev/qa）…"
      "$PY" scripts/audio_setup.py probe --mode dev --write-env --env-file "$AUDIO_ENV_FILE" >/dev/null || true
      "$PY" scripts/audio_setup.py probe --mode qa --write-env --env-file "$AUDIO_ENV_FILE" >/dev/null || true
      _audio_source || true
    fi
  fi
  if [ -f "$AUDIO_ENV_FILE" ]; then
    for _am in dev qa; do
      if ! _audio_check "$_am"; then
        if [ "$AUDIO_SETUP" = "auto" ]; then
          echo "[dev_setup] ${_am} 音频路由失效，重新探测…"
          "$PY" scripts/audio_setup.py probe --mode "$_am" --write-env --env-file "$AUDIO_ENV_FILE" >/dev/null || true
          _audio_source || true
        fi
      fi
      if _audio_check "$_am"; then
        echo "[dev_setup] 音频路由 ok（${_am}：输入/输出已分离）"
      else
        echo "[dev_setup][WARN] 音频路由校验未通过（${_am}）；运行 python3 scripts/audio_setup.py check --mode ${_am}" >&2
        if [ "$AUDIO_SETUP" = "require" ]; then
          exit 1
        fi
      fi
    done
  elif [ "$AUDIO_SETUP" = "require" ]; then
    echo "[dev_setup][FAIL] 缺少 ${AUDIO_ENV_FILE}（KITCHEN_AUDIO_SETUP=require）" >&2
    exit 1
  else
    echo "[dev_setup][WARN] 未配置本机音频设备路由；语音走系统默认设备" >&2
  fi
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
  # 一键验证不污染工作区：黄金路径/证据包/preflight 的产物写到临时目录，
  # 避免 `dev_setup.sh --full` 把已提交的证据文件改成 dirty。
  VERIFY_DIR="$(mktemp -d "${TMPDIR:-/tmp}/kitchen-dev-setup.XXXXXX")"
  trap 'rm -rf "$VERIFY_DIR"' EXIT
  echo "[dev_setup] 全量 pytest"
  KITCHEN_ENV=dev "$PYTEST" tests/ -q || exit 1
  echo "[dev_setup] 用户旅程演示（dev mimic）"
  KITCHEN_ENV=dev "$PY" scripts/journey_demo.py || exit 1
  echo "[dev_setup] 六角度演示"
  KITCHEN_ENV=dev "$PY" scripts/demo_dev_angles.py || exit 1
  echo "[dev_setup] 黄金路径 + 断网降级 + 证据链"
  KITCHEN_ENV=dev "$PY" scripts/golden_path_demo.py \
    --log "$VERIFY_DIR/golden_path.dev.jsonl" \
    --json "$VERIFY_DIR/golden_path.dev.json" || exit 1
  echo "[dev_setup] 口径守卫（隐私/效果表述 + 菜谱数字一致）"
  KITCHEN_ENV=dev "$PY" scripts/claims_lint.py || exit 1
  echo "[dev_setup] 评审证据包（dev 硬闸 + PENDING 清单）"
  KITCHEN_ENV=dev "$PY" scripts/review_packet.py \
    --out "$VERIFY_DIR/REVIEW-PACKET.md" \
    --log "$VERIFY_DIR/golden_path.review.jsonl" || exit 1
  echo "[dev_setup] 板端 preflight 演练（dev-host：板专属项如实 SKIP）"
  KITCHEN_ENV=dev "$PY" scripts/board_preflight.py \
    --output "$VERIFY_DIR/board_preflight.dev.json" || exit 1
fi

echo "[dev_setup] 完成：Mac mini dev mimic 就绪（退出时自动释放本次拉起的本机服务）"