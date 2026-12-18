#!/usr/bin/env bash
# 部署 kitchen-agent 到松果CAM（qa profile）。默认 dry-run；--apply 才真的传。
#
# 用法：
#   PINECAM_SSH=root@192.168.31.x ./scripts/deploy_qa.sh            # dry-run
#   PINECAM_SSH=root@192.168.31.x ./scripts/deploy_qa.sh --apply    # 真部署
#
# 前置（docs/DEPLOY.md）：凭证绑定、NTP 同步、退出占用摄像头的应用。
set -euo pipefail

HOST="${PINECAM_SSH:-root@pinecam.local}"
APP_DIR="/maixapp/kitchen-agent"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APPLY=0
[ "${1:-}" = "--apply" ] && APPLY=1

echo "== kitchen-agent → ${HOST}:${APP_DIR} $([ $APPLY = 1 ] && echo '(APPLY)' || echo '(dry-run)')"

RSYNC=(rsync -az --delete
  --exclude .git --exclude __pycache__ --exclude '*.pyc'
  --exclude data --exclude '.venv' --exclude env/local.yaml
  "$ROOT/" "${HOST}:${APP_DIR}/")

if [ $APPLY = 1 ]; then
  "${RSYNC[@]}"
else
  printf '  [dry-run] %s\n' "${RSYNC[*]}"
  echo "  （加 --apply 执行）"
fi

REMOTE_CHECKS=(
  "python3 -m compileall -q kitchen scripts"
  "test -f env/qa.yaml && test -f kitchen/settings.py"
  "python3 -c \"import yaml\" || echo WARN: 设备缺 pyyaml，设置走环境变量回落"
)

for cmd in "${REMOTE_CHECKS[@]}"; do
  if [ $APPLY = 1 ]; then
    ssh "$HOST" "cd ${APP_DIR} && $cmd"
  else
    printf '  [dry-run ssh] %s\n' "$cmd"
  fi
done

if [ $APPLY = 1 ]; then
  echo "== 完成。接下来人工过 docs/DEPLOY.md §1-3，再跑第一条判定。"
else
  echo "== dry-run 结束；无变更。"
fi
