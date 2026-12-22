#!/usr/bin/env bash
# 灶灵 ZaoLing 一键部署（替换式 apply）：后端 + 前屏 App + 管理台服务 + 手机补拍服务。
#
# 一次 --apply 幂等完成：
#   1) 后端：rsync 仓库 → /maixapp/kitchen-agent（排除 data/.git/缓存，不碰板端数据）
#   2) 前屏 App：rsync board_app → /maixapp/apps/kitchen_agent + 注册 launcher app.info
#   3) 管理台：安装/刷新 kitchen-console.service（systemd，替代手工 nohup；端口 8770）
#   4) 手机补拍/回看：确保 kitchen-photo-inbox.service 启用并重启（端口 8765，沿用已有 token）
#   5) 前端 App 重启：重启 launcher.service → maix.app.switch_app("kitchen_agent") 拉起新版
#   6) 健康检查：本机 curl 管理台 / 手机补拍 / App 进程，并打印手机可直接打开的两个 URL
#
# 用法：
#   ./scripts/deploy_zaoling.sh                 # dry-run（只打印要做什么）
#   ./scripts/deploy_zaoling.sh --apply         # 真部署（可反复执行，等价升级/重装）
#   PINECAM_SSH=root@192.168.31.186 ./scripts/deploy_zaoling.sh --apply
#   可选：--no-restart-app（只换代码/服务，不动正在跑的 App）
set -euo pipefail

APP_ID="kitchen_agent"
APP_DIR="/maixapp/kitchen-agent"
APPS_DIR="/maixapp/apps"
CONSOLE_PORT="${KITCHEN_CONSOLE_PORT:-8770}"
PHOTO_PORT="${PHOTO_INBOX_PORT:-8765}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APPLY=0
RESTART_APP=1
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --no-restart-app) RESTART_APP=0 ;;
    -h|--help) sed -n '1,22p' "$0"; exit 0 ;;
    *) echo "未知参数：$arg（可用：--apply / --no-restart-app）" >&2; exit 2 ;;
  esac
done

SSH_OPTS=(-o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new)
HOST=""
if [ -n "${PINECAM_SSH:-}" ]; then
  HOST="${PINECAM_SSH}"
else
  for cand in camai root@192.168.31.186 root@maixcam2-943c.local root@10.8.161.1; do
    if ssh "${SSH_OPTS[@]}" "$cand" true >/dev/null 2>&1; then HOST="$cand"; break; fi
  done
fi
if [ -z "$HOST" ]; then
  if [ "$APPLY" = 0 ]; then
    HOST="camai"
    echo "WARN: 未探测到在线设备，dry-run 使用占位 HOST=camai（可设 PINECAM_SSH）"
  else
    echo "ERROR: camai 不可达（已试过 camai / 192.168.31.186 / maixcam2-943c.local / 10.8.161.1）；用 PINECAM_SSH 指定。" >&2
    exit 2
  fi
fi

echo "== 灶灵一键部署 → ${HOST} [$([ "$APPLY" = 1 ] && echo APPLY || echo dry-run)]"

RSYNC_BASE=(rsync -az --delete)
RSYNC_BASE+=(-e "ssh ${SSH_OPTS[*]}")
RSYNC_BASE+=(--no-owner --no-group --chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r
  --exclude .git --exclude __pycache__ --exclude '*.pyc' --exclude data --exclude '.venv'
  --exclude env/local.yaml --exclude '.DS_Store' --exclude 'scratch'
  --exclude 'docs/S2-EDGE-SOTA-AUDIT-*.md' --exclude 'tests/test_latest_user_*'
  "$ROOT/" "${HOST}:${APP_DIR}/")
RSYNC_APP=(rsync -az --delete)
RSYNC_APP+=(-e "ssh ${SSH_OPTS[*]}")
RSYNC_APP+=(--no-owner --no-group --chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r
  --exclude __pycache__ --exclude '*.pyc'
  "$ROOT/board_app/" "${HOST}:${APPS_DIR}/${APP_ID}/")

if [ "$APPLY" = 0 ]; then
  echo "[dry-run] 后端同步：${RSYNC_BASE[*]}"
  echo "[dry-run] 前屏 App 同步：${RSYNC_APP[*]}"
  echo "[dry-run] 安装并重启 systemd 服务：kitchen-console.service (:$CONSOLE_PORT) + kitchen-photo-inbox.service (:$PHOTO_PORT)"
  echo "[dry-run] 重启 launcher + 拉起 ${APP_ID}（可用 --no-restart-app 跳过）"
  echo "== dry-run 结束；加 --apply 执行（每次执行都会替换为新版，可反复跑）"
  exit 0
fi

echo "-- 1/6 同步后端代码 → ${APP_DIR}"
"${RSYNC_BASE[@]}"
ssh "${SSH_OPTS[@]}" "$HOST" "chown -R root:root '${APP_DIR}' && chmod -R u+rwX,go+rX '${APP_DIR}'"

echo "-- 2/6 同步前屏 App → ${APPS_DIR}/${APP_ID} 并注册 launcher"
ssh "${SSH_OPTS[@]}" "$HOST" "mkdir -p '${APPS_DIR}/${APP_ID}' && chown root:root '${APPS_DIR}/${APP_ID}'"
"${RSYNC_APP[@]}"
ssh "${SSH_OPTS[@]}" "$HOST" "set -e
  chown -R root:root '${APPS_DIR}/${APP_ID}' '${APP_DIR}'
  chmod -R u+rwX,go+rX '${APPS_DIR}/${APP_ID}' '${APP_DIR}'
  cd '${APPS_DIR}'
  cp -f app.info app.info.bak.\$(date +%Y%m%d-%H%M%S)
  python3 gen_app_info.py '${APPS_DIR}'
  grep -q '^\[${APP_ID}\]' app.info && echo APP_REGISTERED=${APP_ID}
  cd '${APP_DIR}' && python3 -m compileall -q kitchen scripts && echo COMPILE_OK"

echo "-- 3/6 安装/刷新厨房管理台 systemd 服务（替代手工 nohup，端口 ${CONSOLE_PORT}）"
ssh "${SSH_OPTS[@]}" "$HOST" "set -e
  mkdir -p /root/.config/kitchen-agent
  cat > /etc/systemd/system/kitchen-console.service <<'UNIT'
[Unit]
Description=ZaoLing Admin Console (LAN, ${CONSOLE_PORT})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
ExecStart=/usr/bin/env python3 ${APP_DIR}/scripts/console.py --lan --port ${CONSOLE_PORT} --data-dir ${APP_DIR}/data
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT
  # 清掉历史上手工 nohup 的管理台进程（占端口的），统一交给 systemd 托管
  systemctl stop kitchen-console.service 2>/dev/null || true
  for pid in \$(ss -ltnp 2>/dev/null | grep ':${CONSOLE_PORT} ' | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do
    [ -n \"\$pid\" ] && kill \"\$pid\" 2>/dev/null || true
  done
  sleep 1
  # 手机补拍服务：沿用已有 token；仅首次缺文件时补默认配置
  if [ ! -f /root/.config/kitchen-agent/photo_inbox.env ]; then
    umask 077
    printf 'PHOTO_INBOX_TOKEN=%s\\nPHOTO_INBOX_ROOT=%s/data/photo_inbox\\nPHOTO_INBOX_PORT=%s\\n' \
      \"camai\$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \\n')\" '${APP_DIR}' '${PHOTO_PORT}' \
      > /root/.config/kitchen-agent/photo_inbox.env
  fi
  cat > /root/.config/kitchen-agent/run_photo_inbox.sh <<'SH'
#!/bin/sh
set -eu
set -a
. /root/.config/kitchen-agent/photo_inbox.env
set +a
cd ${APP_DIR}
P=8765
[ -n \"\${PHOTO_INBOX_PORT:-}\" ] && P=\"\$PHOTO_INBOX_PORT\"
exec /usr/bin/env python3 -m kitchen.photo_inbox --root \"\${PHOTO_INBOX_ROOT:-${APP_DIR}/data/photo_inbox}\" --lan --port \"\$P\" --token \"\${PHOTO_INBOX_TOKEN:-}\"
SH
  chmod 700 /root/.config/kitchen-agent/run_photo_inbox.sh
  cat > /etc/systemd/system/kitchen-photo-inbox.service <<'UNIT'
[Unit]
Description=ZaoLing mobile photo inbox (LAN)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/root/.config/kitchen-agent/run_photo_inbox.sh
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now kitchen-console.service kitchen-photo-inbox.service
  systemctl restart kitchen-console.service kitchen-photo-inbox.service
  echo SERVICES_RESTARTED=kitchen-console,kitchen-photo-inbox"

echo "-- 4/6 健康检查（本机回环）"
ssh "${SSH_OPTS[@]}" "$HOST" "set -e
  python3 - <<'PY'
import json, time, urllib.request
for _ in range(20):
    try:
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/api/dashboard', timeout=4) as r:
            d = json.loads(r.read().decode())
        assert 'patrol_rounds' in d
        print('CONSOLE_OK patrol_rounds=%s chain_ok=%s' % (d.get('patrol_rounds'), (d.get('chain') or {}).get('ok')))
        break
    except Exception:
        time.sleep(0.5)
else:
    raise SystemExit('CONSOLE_HEALTH_FAIL')
PY
  python3 - <<'PY'
import time, urllib.request, urllib.parse
from pathlib import Path
token = ''
try:
    for line in Path('/root/.config/kitchen-agent/photo_inbox.env').read_text().splitlines():
        if line.startswith('PHOTO_INBOX_TOKEN='):
            token = line.split('=', 1)[1].strip()
except Exception:
    pass
url = 'http://127.0.0.1:${PHOTO_PORT}/health'
if token:
    url += '?token=' + urllib.parse.quote(token)
for _ in range(20):
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            assert r.status == 200
        print('PHOTO_INBOX_OK')
        break
    except Exception:
        time.sleep(0.5)
else:
    raise SystemExit('PHOTO_INBOX_HEALTH_FAIL')
PY"

if [ "$RESTART_APP" = 1 ]; then
  echo "-- 5/6 重启 launcher 并拉起新版前屏 App"
  ssh "${SSH_OPTS[@]}" "$HOST" "set -e
    systemctl restart launcher.service
    sleep 2
    python3 - <<'PY'
from maix import app as maix_app
fn = getattr(maix_app, 'switch_app', None)
if not callable(fn):
    raise SystemExit('maix.app.switch_app unavailable')
fn('kitchen_agent')
print('APP_SWITCH_REQUESTED')
PY
    sleep 8
    pgrep -af 'apps/kitchen_agent/main.py' | grep -v grep | head -1 || true
    systemctl is-active launcher.service"
else
  echo "-- 5/6 跳过 App 重启（--no-restart-app）"
fi

echo "-- 6/6 输出手机 / 局域网入口"
ssh "${SSH_OPTS[@]}" "$HOST" "python3 - <<'PY'
import re, subprocess
from pathlib import Path
ips = subprocess.run(['hostname','-I'], capture_output=True, text=True).stdout.split()
lan = next((x for x in ips if x.startswith('192.168.')), next((x for x in ips if x.startswith('10.')), '127.0.0.1'))
token = ''
try:
    for line in Path('/root/.config/kitchen-agent/photo_inbox.env').read_text().splitlines():
        if line.startswith('PHOTO_INBOX_TOKEN='): token = line.split('=',1)[1].strip()
except Exception: pass
print('前端 App（板载前屏）: launcher 应用 ${APP_ID}（桌面向左/找到 灶灵）')
print('手机查看 / 管理台 : http://%s:${CONSOLE_PORT}/' % lan)
print('手机补拍 / 回看   : http://%s:${PHOTO_PORT}/?token=%s' % (lan, token))
PY"

echo "== 灶灵部署完成（可反复执行 ./scripts/deploy_zaoling.sh --apply 覆盖升级）"