#!/bin/sh
# 兼容入口：路径与旧用法保留，实际统一走 misc_service/dev.sh voice。
# 用法：scripts/voice_dev.sh {prepare|start|stop|restart|status|env|mic|logs}
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec "$ROOT/misc_service/dev.sh" voice "$@"