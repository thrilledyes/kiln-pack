#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# 分区交付验收薄包装（统一逻辑见 engine/verify_lib.py）。
set -euo pipefail
ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${1:?用法: verify_partitioned.sh <项目目录> <交付目录>}"
DELIVERY_DIR="${2:?用法: verify_partitioned.sh <项目目录> <交付目录>}"
exec python3 "${ENGINE_DIR}/verify_lib.py" run-verify --mode partitioned "$PROJECT_DIR" "$DELIVERY_DIR"
