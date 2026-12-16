#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"

# 仅更新页面既有“核心关注”87只；质量因子21只和主题30只保持原样。
# RSI、技术指标和预计快照在 update_all 内复用同一批数据帧；不调用 LLM。
CORE_CATEGORIES=(dividend bond_tier1 global us_stock broad private bond hk commodity cn_stock)
"$PYTHON" update_all.py --force --no-open --no-llm --categories "${CORE_CATEGORIES[@]}" "$@"
