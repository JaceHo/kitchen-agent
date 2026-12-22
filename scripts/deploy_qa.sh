#!/usr/bin/env bash
# 兼容旧入口：统一委托给 deploy_zaoling.sh（后端 + 前屏 App + 管理台 systemd + 手机补拍 + App 重启）。
# 推荐直接使用：./scripts/deploy_zaoling.sh --apply
set -euo pipefail
exec "$(cd "$(dirname "$0")" && pwd)/deploy_zaoling.sh" "$@"
