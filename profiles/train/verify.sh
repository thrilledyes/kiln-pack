#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# kiln-pack train 验收薄包装（统一逻辑见 engine/verify_lib.py）。
set -euo pipefail
ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../engine" && pwd)"
PROJECT_DIR="${1:?用法: verify.sh <项目目录>}"
exec python3 "${ENGINE_DIR}/verify_lib.py" run-verify --mode train "$PROJECT_DIR"
