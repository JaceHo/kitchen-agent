#!/usr/bin/env bash
# 灶灵 ZaoLing 一键部署（替换式 apply）：后端 + 前屏 App + 统一家庭站服务。
#
# 一次 --apply 幂等完成：
#   0) 路径迁移：旧 /maixapp/kitchen-agent → /maixapp/zaoling，旧配置目录 → /root/.config/zaoling，
#      旧 systemd 单元（含 8765 独立补拍服务）归档停用（不删除数据）
#   1) 后端：rsync 仓库 → /maixapp/zaoling（排除 data/.git/缓存，不碰板端数据）
#   2) 前屏 App：rsync board_app → /maixapp/apps/kitchen_agent + 注册 launcher app.info
#      （launcher app id 仍为 kitchen_agent，兼容已有图标/启动契约）
#   3) 统一家庭站：安装/刷新 zaoling-console.service（systemd；端口 8770 同时提供
#      管理台 `/` 与手机补拍 `/capture`，共用一套鉴权；不再启动 8765 第二服务）
#   4) 健康检查：本机回环检查管理台、统一补拍 API、App 进程，并打印唯一入口 URL
#   5) 前端 App 重启：重启 launcher.service → maix.app.switch_app("kitchen_agent") 拉起新版
#   5b) App 看门狗：安装 zaoling-watchdog.service（崩溃自动拉起、陈旧 busy 锁清理、指数退避）
#   6) 输出手机/电脑统一入口（http://<lan>:8770/ 与 /capture）
#
# 用法：
#   ./scripts/deploy_zaoling.sh                 # dry-run（只打印要做什么）
#   ./scripts/deploy_zaoling.sh --apply         # 真部署（可反复执行，等价升级/重装）
#   ./scripts/deploy_zaoling.sh --apply        # 自动选路：USB 10.8.161.1 → mDNS → WiFi
#   可选：--no-restart-app（只换代码/服务，不动正在跑的 App）
set -euo pipefail

APP_ID="kitchen_agent"
APP_DIR="/maixapp/zaoling"
LEGACY_APP_DIR="/maixapp/kitchen-agent"
CONFIG_DIR="/root/.config/zaoling"
LEGACY_CONFIG_DIR="/root/.config/kitchen-agent"
CONSOLE_SERVICE="zaoling-console.service"
WATCHDOG_SERVICE="zaoling-watchdog.service"
# 历史独立手机补拍服务（已合并进 8770 统一站；变量仅用于停用/归档/清理旧端口）
PHOTO_SERVICE="zaoling-photo-inbox.service"
APPS_DIR="/maixapp/apps"
CONSOLE_PORT="${KITCHEN_CONSOLE_PORT:-8770}"
LEGACY_PHOTO_PORT="${PHOTO_INBOX_PORT:-8765}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APPLY=0
RESTART_APP=1
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --no-restart-app) RESTART_APP=0 ;;
    -h|--help) sed -n '1,24p' "$0"; exit 0 ;;
    *) echo "未知参数：$arg（可用：--apply / --no-restart-app）" >&2; exit 2 ;;
  esac
done

SSH_OPTS=(-o ConnectTimeout="${DEPLOY_SSH_CONNECT_TIMEOUT:-8}" -o StrictHostKeyChecking=accept-new
          -o ProxyCommand=none -o HostKeyAlias=camai -i "${HOME:-/root}/.ssh/id_ed25519")
HOST=""
if [ -n "${PINECAM_SSH:-}" ]; then
  HOST="${PINECAM_SSH}"
else
  for cand in root@10.8.161.1 root@maixcam2-943c.local root@192.168.31.186; do
    if ssh "${SSH_OPTS[@]}" "$cand" true >/dev/null 2>&1; then HOST="$cand"; break; fi
  done
fi
if [ -z "$HOST" ]; then
  if [ "$APPLY" = 0 ]; then
    HOST="camai"
    echo "WARN: 未探测到在线设备，dry-run 使用占位 HOST=camai（可设 PINECAM_SSH）"
  else
    echo "ERROR: camai 不可达（已试过 USB 10.8.161.1 / mDNS maixcam2-943c.local / WiFi 192.168.31.186）；可用 PINECAM_SSH 覆盖，或先跑 ./scripts/camai_ctl.sh status。" >&2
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
  echo "[dry-run] 路径迁移：${LEGACY_APP_DIR} → ${APP_DIR}；${LEGACY_CONFIG_DIR} → ${CONFIG_DIR}；停用旧 kitchen-* systemd 单元"
  echo "[dry-run] 后端同步：${RSYNC_BASE[*]}"
  echo "[dry-run] 前屏 App 同步：${RSYNC_APP[*]}"
  echo "[dry-run] 安装并重启统一站服务：${CONSOLE_SERVICE} (:${CONSOLE_PORT}，管理台 / + 手机补拍 /capture)"
  echo "[dry-run] 退役旧独立补拍服务：${PHOTO_SERVICE} (:$LEGACY_PHOTO_PORT) 与 kitchen-photo-inbox.service"
  echo "[dry-run] 重启 launcher + 拉起 ${APP_ID}，安装并启动 ${WATCHDOG_SERVICE}（可用 --no-restart-app 跳过）"
  echo "== dry-run 结束；加 --apply 执行（每次执行都会替换为新版，可反复跑）"
  exit 0
fi

echo "-- 0/6 迁移旧路径与 systemd 单元（幂等，保留数据）"
ssh "${SSH_OPTS[@]}" "$HOST" "set -e
  # 后端目录：旧 → 新（保留 data 与板端证据链）
  if [ -d '${LEGACY_APP_DIR}' ] && [ ! -d '${APP_DIR}' ]; then
    mv '${LEGACY_APP_DIR}' '${APP_DIR}'
    echo MIGRATED_APP_DIR=${APP_DIR}
  fi
  mkdir -p '${APP_DIR}'
  # 配置目录：旧 → 新（保留 MAP key 与补拍 token）
  if [ -d '${LEGACY_CONFIG_DIR}' ] && [ ! -d '${CONFIG_DIR}' ]; then
    mv '${LEGACY_CONFIG_DIR}' '${CONFIG_DIR}'
    echo MIGRATED_CONFIG_DIR=${CONFIG_DIR}
  fi
  mkdir -p '${CONFIG_DIR}'
  chmod 700 '${CONFIG_DIR}' || true
  # 若旧 map.env 里 KITCHEN_PHOTO_INBOX 等仍指向旧目录，原地改到新目录（保留密钥与其它配置）
  python3 - <<'PY'
from pathlib import Path
p = Path('${CONFIG_DIR}/map.env')
try:
    s = p.read_text(encoding='utf-8')
    s2 = s.replace('/maixapp/kitchen-agent', '/maixapp/zaoling').replace('/root/.config/kitchen-agent', '/root/.config/zaoling')
    if s2 != s:
        p.write_text(s2, encoding='utf-8')
        print('UPDATED_MAP_ENV_PATHS')
except FileNotFoundError:
    pass
PY
  # 若旧后端目录又出现/两边并存：归档到 attic，不留在正式路径也不删除
  if [ -d '${LEGACY_APP_DIR}' ]; then
    mkdir -p '${CONFIG_DIR}/attic'
    DEST='${CONFIG_DIR}/attic/legacy-app-dir.$(date +%H%M%S)'
    mv '${LEGACY_APP_DIR}' \"\$DEST\"
    echo ARCHIVED_LEGACY_APP_DIR=\$DEST
  fi
  if [ -d '${LEGACY_CONFIG_DIR}' ]; then
    for f in map.env photo_inbox.env run_photo_inbox.sh; do
      if [ -f '${LEGACY_CONFIG_DIR}'/\$f ] && [ ! -f '${CONFIG_DIR}'/\$f ]; then
        cp -p '${LEGACY_CONFIG_DIR}'/\$f '${CONFIG_DIR}'/\$f
      fi
    done
  fi
  # TTS 缓存：旧 → 新（保留已有音频缓存）
  if [ -d /root/.cache/kitchen-agent/tts ] && [ ! -d /root/.cache/zaoling/tts ]; then
    mkdir -p /root/.cache/zaoling
    mv /root/.cache/kitchen-agent/tts /root/.cache/zaoling/tts
  fi
  # 停用旧 systemd 单元并归档文件（不删除旧 unit，放 config/attic）
  # 包含 8765 独立补拍服务：统一站上线后由 8770 同端口 /capture 接管，不再保留第二入口/第二套 token
  systemctl disable --now kitchen-console.service kitchen-photo-inbox.service 2>/dev/null || true
  systemctl disable --now '${PHOTO_SERVICE}' 2>/dev/null || true
  mkdir -p '${CONFIG_DIR}/attic'
  for u in kitchen-console.service kitchen-photo-inbox.service '${PHOTO_SERVICE}'; do
    if [ -f /etc/systemd/system/\$u ]; then
      mv /etc/systemd/system/\$u '${CONFIG_DIR}/attic/'\"\$u\".legacy.\$(date +%Y%m%d-%H%M%S)
    fi
  done
  systemctl daemon-reload"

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

echo "-- 3/6 安装/刷新统一家庭站 systemd 服务（:${CONSOLE_PORT} 管理台 + 手机补拍 /capture；退役 :${LEGACY_PHOTO_PORT}）"
ssh "${SSH_OPTS[@]}" "$HOST" "set -e
  mkdir -p '${CONFIG_DIR}'
  cat > /etc/systemd/system/${CONSOLE_SERVICE} <<'UNIT'
[Unit]
Description=ZaoLing Unified Family Site (LAN, ${CONSOLE_PORT}; console + mobile capture)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment=KITCHEN_ENV=qa
EnvironmentFile=-/root/.config/zaoling/map.env
ExecStart=/usr/bin/env python3 ${APP_DIR}/scripts/console.py --lan --port ${CONSOLE_PORT} --data-dir ${APP_DIR}/data
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT
  # 清掉历史上手工 nohup / 旧服务残留的占端口进程（8770 主入口 + 8765 旧补拍端口），统一交给 systemd 托管
  systemctl stop '${CONSOLE_SERVICE}' 2>/dev/null || true
  systemctl stop '${PHOTO_SERVICE}' 2>/dev/null || true
  systemctl disable '${PHOTO_SERVICE}' 2>/dev/null || true
  if [ -f /etc/systemd/system/${PHOTO_SERVICE} ]; then
    mv /etc/systemd/system/${PHOTO_SERVICE} '${CONFIG_DIR}/attic/${PHOTO_SERVICE}.legacy.'\$(date +%Y%m%d-%H%M%S)
  fi
  for port in ${CONSOLE_PORT} ${LEGACY_PHOTO_PORT}; do
    for pid in \$(ss -ltnp 2>/dev/null | grep \":\$port \" | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do
      [ -n \"\$pid\" ] && kill \"\$pid\" 2>/dev/null || true
    done
  done
  sleep 1
  systemctl daemon-reload
  systemctl enable '${CONSOLE_SERVICE}' >/dev/null 2>&1 || true
  systemctl restart '${CONSOLE_SERVICE}'
  echo SERVICES_RESTARTED=${CONSOLE_SERVICE}"

echo "-- 4/6 健康检查（本机回环：管理台与手机补拍同一端口）"
ssh "${SSH_OPTS[@]}" "$HOST" "set -e
  python3 - <<'PY'
import json, time, urllib.request
for _ in range(20):
    try:
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/api/dashboard', timeout=8) as r:
            d = json.loads(r.read().decode())
        assert 'patrol_rounds' in d
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/api/photo/health', timeout=8) as r:
            h = json.loads(r.read().decode())
        assert h.get('ok') is True
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/capture', timeout=10) as r:
            page = r.read().decode('utf-8')
        assert '拍照入本' in page and '/api/photo/upload' in page
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/api/report/daily.md', timeout=25) as r:
            md = r.read().decode('utf-8')
        assert '家庭日报' in md and '巡检' in md
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/api/export.csv', timeout=25) as r:
            csv_text = r.read().decode('utf-8-sig')
        assert csv_text.startswith('record_type,')
        with urllib.request.urlopen('http://127.0.0.1:${CONSOLE_PORT}/api/export.html?limit=1', timeout=30) as r:
            report_html = r.read().decode('utf-8')
        assert '灶灵 ZaoLing' in report_html and '<html' in report_html
        print('CONSOLE_OK patrol_rounds=%s chain_ok=%s' % (d.get('patrol_rounds'), (d.get('chain') or {}).get('ok')))
        print('PHOTO_INBOX_OK unified_port=%s waiting=%s' % (${CONSOLE_PORT}, h.get('waiting', 0)))
        print('CAPTURE_PAGE_OK')
        print('REPORTS_OK daily_csv_html')
        break
    except Exception:
        time.sleep(0.5)
else:
    raise SystemExit('UNIFIED_SITE_HEALTH_FAIL')
PY"

if [ "$RESTART_APP" = 1 ]; then
  echo "-- 5/6 重启 launcher 并拉起新版前屏 App（优雅停旧→等 AX 资源释放→等预览/语音就绪）"
  ssh "${SSH_OPTS[@]}" "$HOST" "set -e
    systemctl stop '${WATCHDOG_SERVICE}' 2>/dev/null || true
    OLDS=\$(pgrep -f '^python3 /maixapp/apps/kitchen_agent/main.py' || true)
    if [ -n \"\$OLDS\" ]; then
      # 只等待「旧 PID」退出：launcher 会在 App 正常退出后自动再拉起一个新
      # PID，旧实现用 pgrep 判存活会把新 App 误判成旧 App 未退出并 kill -9。
      kill -TERM \$OLDS 2>/dev/null || true
      ALIVE=\"\$OLDS\"
      for i in \$(seq 1 20); do
        ALIVE=''
        for p in \$OLDS; do
          if kill -0 \"\$p\" 2>/dev/null; then ALIVE=\"\$ALIVE \$p\"; fi
        done
        ALIVE=\$(echo \$ALIVE)
        if [ -z \"\$ALIVE\" ]; then break; fi
        sleep 1
      done
      if [ -n \"\$ALIVE\" ]; then
        echo 'APP_STOP_TIMEOUT：SIGTERM 20s 未退出，强制结束并等待设备释放'
        kill -9 \$ALIVE 2>/dev/null || true; sleep 5
      fi
      sleep 2
    fi
    PATCH_OUT=\$(python3 /maixapp/zaoling/scripts/patch_sensevoice_pcm.py 2>&1 || true)
    echo \"\$PATCH_OUT\"
    if echo \"\$PATCH_OUT\" | grep -q 'CHANGED=1'; then
      echo 'SENSEVOICE_PATCH_APPLIED：重启 sensevoice 服务加载 /asr_pcm'
      systemctl restart sensevoice.service
      i=0
      while [ \$i -lt 30 ]; do
        if python3 -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:12347/status", timeout=2).read()' >/dev/null 2>&1; then break; fi
        i=\$((i+1)); sleep 0.5
      done
    fi
    : > /maixapp/tmp/last_run.log 2>/dev/null || true
    systemctl restart launcher.service
    sleep 6
    for attempt in 1 2 3; do
      python3 - <<'PY'
from maix import app as maix_app
fn = getattr(maix_app, 'switch_app', None)
if not callable(fn):
    raise SystemExit('maix.app.switch_app unavailable')
fn('kitchen_agent')
print('APP_SWITCH_REQUESTED')
PY
      for i in \$(seq 1 12); do
        if pgrep -f '^python3 /maixapp/apps/kitchen_agent/main.py' >/dev/null 2>&1; then break; fi
        sleep 1
      done
      if pgrep -f '^python3 /maixapp/apps/kitchen_agent/main.py' >/dev/null 2>&1; then break; fi
      echo \"launcher 尚未拉起 App，重试（\$attempt/3）\"
      systemctl restart launcher.service
      sleep 5
    done
    PID=\$(pgrep -f '^python3 /maixapp/apps/kitchen_agent/main.py' | head -1 || true)
    if [ -z \"\$PID\" ]; then echo 'APP_NOT_RUNNING'; exit 1; fi
    echo \"APP_RUNNING pid=\$PID cwd=\$(readlink /proc/\$PID/cwd)\"
    READY=0
    for i in \$(seq 1 60); do
      if grep -aq '首帧预览已就绪' /maixapp/tmp/last_run.log 2>/dev/null && \
         grep -aq '常驻模式语音监听 已启动' /maixapp/tmp/last_run.log 2>/dev/null; then
        READY=1; break
      fi
      sleep 1
    done
    if [ \"\$READY\" != 1 ]; then
      echo 'APP_NOT_READY：首帧预览/常驻语音未就绪，部署判失败（不是成功）'
      tail -n 30 /maixapp/tmp/last_run.log 2>/dev/null || true
      if grep -aq 'AX_POOL_CreatePool failed' /maixapp/tmp/last_run.log 2>/dev/null; then
        echo 'AX_POOL_EXHAUSTED：板端媒体内存池异常，需要断电/重启一次释放后再部署'
      fi
      exit 1
    fi
    echo \"APP_READY preview=ok voice_watch=ok\"
    systemctl is-active launcher.service"
  echo "-- 5b/6 安装/刷新并启动 App 看门狗（${WATCHDOG_SERVICE}）"
  ssh "${SSH_OPTS[@]}" "$HOST" "set -e
    cat > /etc/systemd/system/${WATCHDOG_SERVICE} <<'UNIT'
[Unit]
Description=ZaoLing Board App Watchdog (auto-restart kitchen_agent with backoff)
After=launcher.service
[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment=KITCHEN_ENV=qa
Environment=LD_LIBRARY_PATH=/usr/local/lib:/usr/lib:/opt/lib:/opt/usr/lib:/soc/lib
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/env python3 ${APP_DIR}/scripts/board_watchdog.py --loop --interval 5 --out ${APP_DIR}/data/board_watchdog.json --event-log ${APP_DIR}/data/board_watchdog.jsonl --busy-lock /maixapp/modelbest/run/busy --dead-threshold 1 --backoff-base 5 --backoff-max 60
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable '${WATCHDOG_SERVICE}' >/dev/null 2>&1 || true
    systemctl restart '${WATCHDOG_SERVICE}'
    sleep 2
    systemctl is-active '${WATCHDOG_SERVICE}'
    python3 - <<'PY'
import json
from pathlib import Path
p = Path('${APP_DIR}/data/board_watchdog.json')
try:
    d = json.loads(p.read_text(encoding='utf-8'))
    print('WATCHDOG_OK checks=%s restarts=%s last_action=%s' % (d.get('checks'), d.get('restarts'), d.get('last_action')))
except Exception as e:
    print('WATCHDOG_STATUS_PENDING', type(e).__name__, e)
PY"
else
  echo "-- 5/6 跳过 App 重启（--no-restart-app）；看门狗不启动，避免维护期间自动拉起"
fi

echo "-- 6/6 输出手机 / 局域网统一入口"
ssh "${SSH_OPTS[@]}" "$HOST" "python3 - <<'PY'
import subprocess
ips = subprocess.run(['hostname','-I'], capture_output=True, text=True).stdout.split()
lan = next((x for x in ips if x.startswith('192.168.')), next((x for x in ips if x.startswith('10.')), '127.0.0.1'))
print('前端 App（板载前屏）: launcher 应用 ${APP_ID}（桌面向左/找到 灶灵）')
print('手机/电脑统一入口 : http://%s:${CONSOLE_PORT}/' % lan)
print('手机补拍直达      : http://%s:${CONSOLE_PORT}/capture' % lan)
print('说明：管理台与手机补拍同一端口、同一鉴权；旧 8765 独立补拍服务已停用归档')
PY"

echo "== 灶灵部署完成（可反复执行 ./scripts/deploy_zaoling.sh --apply 覆盖升级）"