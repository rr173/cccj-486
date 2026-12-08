#!/usr/bin/env bash
# 一键运行端到端可重跑验收（会清空 runtime/acceptance 后重建）。
set -euo pipefail
cd "$(dirname "$0")"
python3 scripts/make_samples.py
exec python3 scripts/acceptance.py "$@"
