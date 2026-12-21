#!/usr/bin/env bash
# 部署 kitchen-agent 到松果CAM（qa profile）。默认 dry-run；--apply 才真的传。
#
# 用法：
#   ./scripts/deploy_qa.sh                 # dry-run（自动探测：USB 10.8.161.1 → WiFi JM301 mDNS/192.168.31.186）
#   ./scripts/deploy_qa.sh --apply         # 传仓库 + 安装 launcher 应用 + 注册 app.info
#
# 智能连接：未设置 PINECAM_SSH 时，依次探测 USB 虚拟网卡与 WiFi 的 SSH，
# 用先通的那条；拔掉 USB 后自动回落 LAN IP，不用改命令。
# 覆盖项：PINECAM_SSH=root@host 强制指定；PINECAM_USB_SSH / PINECAM_WIFI_SSH 覆盖候选
# （USB 默认 root@10.8.161.1；WiFi 默认依次 root@maixcam2-943c.local、root@192.168.31.186）。
#
# 前置（docs/DEPLOY.md）：凭证绑定、NTP 同步、退出占用摄像头的应用；
# 板端个人 Key 放 /root/.config/kitchen-agent/map.env（600，不入库）。
set -euo pipefail

APP_DIR="/maixapp/kitchen-agent"
APPS_DIR="/maixapp/apps"
APP_ID="kitchen_agent"   # 必须与 app.yaml id 一致，launcher 按 id 找目录/图标
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APPLY=0
for arg in "$@"; do [ "$arg" = "--apply" ] && APPLY=1; done
SSH_OPTS=(-o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new)
PROBE_OPTS=(-o ConnectTimeout=2 -o BatchMode=yes -o StrictHostKeyChecking=accept-new)

USB_HOST="${PINECAM_USB_SSH:-root@10.8.161.1}"
if [ -n "${PINECAM_WIFI_SSH:-}" ]; then
  WIFI_CANDIDATES=("${PINECAM_WIFI_SSH}")
else
  WIFI_CANDIDATES=("root@maixcam2-943c.local" "root@192.168.31.186")
fi
if [ -n "${PINECAM_SSH:-}" ]; then
  HOST="${PINECAM_SSH}"
  ROUTE="PINECAM_SSH"
else
  HOST=""
  ROUTE=""
  for cand in "$USB_HOST" "${WIFI_CANDIDATES[@]}"; do
    if ssh "${PROBE_OPTS[@]}" "$cand" true >/dev/null 2>&1; then
      HOST="$cand"
      [ "$cand" = "$USB_HOST" ] && ROUTE="USB" || ROUTE="WiFi"
      break
    fi
  done
  if [ -z "$HOST" ]; then
    if [ $APPLY = 0 ]; then
      HOST="$USB_HOST"; ROUTE="USB (不可达，dry-run 占位)"
    else
      echo "ERROR: camai 不可达：USB ${USB_HOST} / WiFi ${WIFI_CANDIDATES[*]} 都连不上。" >&2
      echo "       检查 USB 是否插好 / 设备是否已连 JM301；或用 PINECAM_SSH=root@<ip> 指定。" >&2
      exit 2
    fi
  fi
fi

echo "== kitchen-agent → ${HOST}:${APP_DIR} [$ROUTE] $([ $APPLY = 1 ] && echo '(APPLY)' || echo '(dry-run)')"

RSYNC_BASE=(rsync -az --delete)
RSYNC_BASE+=(-e "ssh ${SSH_OPTS[*]}")
RSYNC_BASE+=(--no-owner --no-group --chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r --exclude .git --exclude __pycache__ --exclude '*.pyc'
  --exclude data --exclude '.venv' --exclude env/local.yaml --exclude '.DS_Store'
  "$ROOT/" "${HOST}:${APP_DIR}/")
RSYNC_APP=(rsync -az --no-owner --no-group --chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r -e "ssh ${SSH_OPTS[*]}" "$ROOT/board_app/" "${HOST}:${APPS_DIR}/${APP_ID}/")

if [ $APPLY = 1 ]; then
  "${RSYNC_BASE[@]}"
  ssh "${SSH_OPTS[@]}" "$HOST" "mkdir -p '${APPS_DIR}/${APP_ID}' && chown root:root '${APPS_DIR}/${APP_ID}' '${APP_DIR}'"
  "${RSYNC_APP[@]}"
  ssh "${SSH_OPTS[@]}" "$HOST" "chown -R root:root '${APPS_DIR}/${APP_ID}' '${APP_DIR}'; chmod -R u+rwX,go+rX '${APPS_DIR}/${APP_ID}' '${APP_DIR}'"
else
  printf '  [dry-run] %s\n' "${RSYNC_BASE[*]}"
  printf '  [dry-run] %s\n' "${RSYNC_APP[*]}"
  echo "  （加 --apply 执行）"
fi

REMOTE_CHECKS=(
  "python3 -m compileall -q kitchen scripts"
  "test -f env/qa.yaml && test -f kitchen/settings.py && test -f kitchen/board.py && test -f scripts/board_run.py"
  "python3 -c \"import yaml\" || echo WARN: 设备缺 pyyaml，设置走环境变量回落"
  "test -f /root/.config/kitchen-agent/map.env || echo WARN: 缺 /root/.config/kitchen-agent/map.env（MAP_API_BASE/MAP_MODEL/MAP_API_KEY）"
)

for cmd in "${REMOTE_CHECKS[@]}"; do
  if [ $APPLY = 1 ]; then
    ssh "${SSH_OPTS[@]}" "$HOST" "cd ${APP_DIR} && $cmd"
  else
    printf '  [dry-run ssh] %s\n' "$cmd"
  fi
done

if [ $APPLY = 1 ]; then
  # 注册 launcher 应用（官方 gen_app_info.py；先备份 app.info，不动预装应用目录）
  ssh "${SSH_OPTS[@]}" "$HOST" "set -e; cd ${APPS_DIR}; cp -f app.info app.info.bak.\$(date +%Y%m%d-%H%M%S); python3 gen_app_info.py ${APPS_DIR}; grep -q '^\[kitchen_agent\]' app.info && echo APP_REGISTERED=kitchen_agent"
  echo "== 完成。板上冒烟："
  echo "   ssh camai 'cd ${APP_DIR} && KITCHEN_ENV=qa python3 scripts/board_run.py --env-file /root/.config/kitchen-agent/map.env --rounds 1 --targets stove --no-push'"
else
  echo "== dry-run 结束；无变更。"
fi
