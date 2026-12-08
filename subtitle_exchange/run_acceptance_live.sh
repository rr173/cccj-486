#!/usr/bin/env bash
# 一键运行直播房间端到端验收（会清空 runtime/acceptance-live 后重建）。
set -euo pipefail
cd "$(dirname "$0")"
exec python3 scripts/acceptance_live.py "$@"
