#!/usr/bin/env bash
# 松果CAM（maixcam2 / camai）统一控制入口：USB 虚拟网卡优先，WiFi 回落。
#
# 背景：设备同时有 USB gadget 网络（Mac en8 10.8.161.100 → 板端 usb1 10.8.161.1）
# 和 WiFi（192.168.31.186）。USB 延迟低、不依赖路由器 DHCP，必须作为首选通道；
# 只有 USB 不可达时才回落 mDNS/WiFi。
#
# 用法：
#   ./scripts/camai_ctl.sh host                 # 打印当前可用 host
#   ./scripts/camai_ctl.sh status               # uptime/load/内存/App/管理台
#   ./scripts/camai_ctl.sh run 'uptime'         # 在板端执行命令（也可直接 ssh camai）
#   ./scripts/camai_ctl.sh reboot               # 通过 SSH 远程重启（USB 优先）
#   ./scripts/camai_ctl.sh deploy --apply       # 调 deploy_zaoling.sh（同样 USB 优先）
#   ./scripts/camai_ctl.sh web /api/photo/health
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SSH_OPTS=(-o ProxyCommand=none -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new
          -o HostKeyAlias=camai -i "$HOME/.ssh/id_ed25519")
HOSTS="${CAMAI_HOSTS:-10.8.161.1 maixcam2-943c.local 192.168.31.186}"

find_host() {
  local ip
  for ip in $HOSTS; do
    if timeout 8 ssh "${SSH_OPTS[@]}" "root@${ip}" true >/dev/null 2>&1; then
      printf 'root@%s\n' "$ip"
      return 0
    fi
  done
  return 1
}

need_host() {
  local h
  if [ -n "${CAMAI_SSH:-}" ]; then
    printf '%s\n' "${CAMAI_SSH}"
    return 0
  fi
  if ! h="$(find_host)"; then
    echo "camai 不可达：USB 10.8.161.1 / mDNS / WiFi 均失败（检查 USB-C 与设备电源）" >&2
    return 1
  fi
  printf '%s\n' "$h"
}

cmd="${1:-status}"
case "$cmd" in
  host)
    need_host
    ;;
  status)
    host="$(need_host)"
    echo "host=$host"
    timeout 12 ssh "${SSH_OPTS[@]}" "$host" '
      echo "uptime: $(uptime)"
      echo "load: $(cat /proc/loadavg)"
      grep -E "MemAvailable|MemFree" /proc/meminfo
      app=$(pgrep -f "apps/kitchen_agent/main.py|board_run.py" | head -1 || true)
      if [ -n "$app" ]; then
        echo "app: pid=$app rss_kb=$(awk "/VmRSS/{print \$2}" /proc/$app/status 2>/dev/null)"
        ps -T -p "$app" -o tid,comm,pcpu 2>/dev/null | head -10
      else
        echo "app: not-running"
      fi
    ' 2>&1 || true
    ip="${host#root@}"
    for path in /api/photo/health /api/audit?limit=1; do
      printf 'http %s -> ' "$path"
      curl -sS -m 8 -o /dev/null -w 'http=%{http_code} t=%{time_total}s\n' \
        "http://${ip}:8770${path}" 2>&1 || echo FAIL
    done
    ;;
  run|ssh)
    shift
    if [ -n "${CAMAI_SSH:-}" ]; then host="${CAMAI_SSH}"; else host="$(need_host)"; fi
    exec ssh "${SSH_OPTS[@]}" "$host" "$@"
    ;;
  reboot)
    host="$(need_host)"
    echo "reboot via $host ..."
    timeout 12 ssh "${SSH_OPTS[@]}" "$host" 'sync; (reboot || /sbin/reboot || systemctl reboot) >/dev/null 2>&1 &' || true
    echo "reboot requested; use './scripts/camai_ctl.sh wait' to wait for SSH"
    ;;
  wait)
    for i in $(seq 1 90); do
      if h="$(find_host 2>/dev/null)"; then
        echo "board online: $h"
        timeout 12 ssh "${SSH_OPTS[@]}" "$h" 'uptime; cat /proc/loadavg; grep MemAvailable /proc/meminfo' || true
        exit 0
      fi
      sleep 2
    done
    echo "timeout waiting for camai SSH" >&2
    exit 1
    ;;
  web)
    shift
    path="${1:-/}"
    host="$(need_host)"
    ip="${host#root@}"
    shift || true
    exec curl -sS -m 20 "http://${ip}:8770${path}" "$@"
    ;;
  deploy)
    shift
    cd "$ROOT"
    exec ./scripts/deploy_zaoling.sh "$@"
    ;;
  -h|--help)
    sed -n '2,17p' "$0"
    ;;
  *)
    echo "未知命令：$cmd（host / status / run / reboot / wait / web / deploy）" >&2
    exit 2
    ;;
esac
