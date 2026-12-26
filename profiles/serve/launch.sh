#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# 统一启动入口。真正的起服命令写死在镜像里（build 时注入），
# 这样 docker run 不需要带命令，运维侧只管 up/down/日志。
set -eu
if [ -f /app/.kiln/profile.conf ]; then
  # shellcheck disable=SC1091
  . /app/.kiln/profile.conf
  export CONFIG_ENCRYPT KILN_CONFIG_ENCRYPT="${CONFIG_ENCRYPT:-off}"
fi
echo "[kiln] app=${KILN_APP} version=${KILN_VERSION} build_id=${KILN_BUILD_ID} built_at=${KILN_BUILT_AT}"

# 校验运行必需的环境变量（敏感常量外置后，缺了就拒绝起服，避免用空值裸奔）。
REQ_LIST=/app/.kiln/required_env.list
if [ -f "$REQ_LIST" ]; then
  _missing=0
  while IFS= read -r _name; do
    [ -z "$_name" ] && continue
    if [ -z "$(printenv "$_name" 2>/dev/null)" ]; then
      echo "[kiln] 缺少必需环境变量: $_name" >&2
      _missing=1
    fi
  done < "$REQ_LIST"
  if [ "$_missing" = 1 ]; then
    echo "[kiln] 启动中止：请用 docker run -e 注入上述变量后重试。" >&2
    exit 1
  fi
fi

. /app/.kiln/runtime_env.sh

# kiln_init 当 PID 1，docker stop 的信号才到得了服务。详见 kiln_init.py。
KILN_PY="$(command -v python || command -v python3 || true)"
if [ -z "${KILN_PY}" ]; then
  echo "[kiln] 找不到 python，无法转发停止信号，docker stop 时服务可能被强杀。" >&2
  exec /bin/sh /app/.kiln/start_cmd.sh
fi
exec "${KILN_PY}" -I -S /app/.kiln/kiln_init.py /bin/sh /app/.kiln/start_cmd.sh
