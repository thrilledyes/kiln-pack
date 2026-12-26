#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# kiln-pack serve 验收：固定不可变 Image ID，严格检查所有命令退出码与统一状态汇总。
set -uo pipefail

PROJECT_DIR="$(cd "${1:?用法: verify.sh <项目目录>}" && pwd)"
ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../engine" && pwd)"
# shellcheck disable=SC1091
source "${ENGINE_DIR}/sensitive.sh"
# shellcheck disable=SC1091
source "${ENGINE_DIR}/verify_lib.sh"
# shellcheck disable=SC1090
source "$PROJECT_DIR/pack.conf"

TAG="${APP_NAME}:${VERSION}"
VERIFY_STRICT="${KILN_VERIFY_STRICT:-${VERIFY_STRICT:-off}}"
IMAGE_REF="${KILN_VERIFY_IMAGE_ID:-}"
CNAME="kiln-verify-serve-$$-$(( RANDOM % 9000 + 1000 ))"
HOST_PORT="${VERIFY_HOST_PORT:-0}" # 默认 0 表示由 Docker 动态分配到 127.0.0.1
VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-60}"
VERIFY_STOP_TIMEOUT="${VERIFY_STOP_TIMEOUT:-30}"
ORIGIN_MARKERS="${ORIGIN_MARKERS:-}"
FAIL=0
SAVE_TAR=""
SCAN_REPORT=""

cleanup() {
  docker rm -fv "$CNAME" >/dev/null 2>&1 || true
  docker rm -fv "${CNAME}-x" >/dev/null 2>&1 || true
  rm -f "${SAVE_TAR:-/nonexistent-kiln}" "${SCAN_REPORT:-/nonexistent-kiln}"
}
trap cleanup EXIT

if [[ -z "$IMAGE_REF" ]]; then
  if ! IMAGE_REF="$(kiln_resolve_image_id "$TAG")"; then
    err "无法将 ${TAG} 解析为不可变 Image ID"
    kiln_print_summary || true
    exit 1
  fi
fi
echo "== kiln serve verify: ${IMAGE_REF} (strict=${VERIFY_STRICT}) =="

echo "== 1. 镜像里的文件 =="
LISTING=""
if ! LISTING="$(docker run --rm --network none --entrypoint /bin/sh "$IMAGE_REF" -c 'find /app -type f | sort' 2>&1)"; then
  err "枚举镜像 /app 文件失败"
  echo "$LISTING" | sed 's/^/    /'
  kiln_print_summary || true
  exit 1
fi
echo "$LISTING" | sed 's/^/    /'

echo "== 2. 受保护的 .py 不在镜像里 =="
PROT_LIST=""
if ! PROT_LIST="$(docker run --rm --network none --entrypoint /bin/sh "$IMAGE_REF" -c 'cat /app/.kiln/protected.list 2>/dev/null' 2>&1)"; then
  err "读取 /app/.kiln/protected.list 失败"
elif [[ -z "$PROT_LIST" ]]; then
  bad "镜像里没有 /app/.kiln/protected.list（请用新版引擎重新打包）"
else
  while IFS= read -r rel; do
    [ -z "$rel" ] && continue
    base="${rel%.py}"
    if printf '%s\n' "$LISTING" | grep -qxF -- "/app/${rel}"; then
      bad "明文仍在: /app/${rel}"
    else
      ok "无明文: ${rel}"
    fi
    if printf '%s\n' "$LISTING" | grep -qE "^/app/${base}\..*\.so$"; then
      ok "有编译产物: ${base}*.so"
    else
      bad "缺编译产物: ${base}*.so"
    fi
  done <<< "$PROT_LIST"
fi
if printf '%s\n' "$LISTING" | grep -qE '\.(c|pyx)$'; then
  bad "镜像里有 .c/.pyx 中间产物"
else
  ok "无 .c/.pyx 中间产物"
fi
if printf '%s\n' "$LISTING" | grep -qxF '/app/pack.conf'; then
  bad "镜像里有 pack.conf"
else
  ok "无 pack.conf"
fi
SENSITIVE_HITS="$(kiln_sensitive_in_listing "$LISTING" "${PACK_KEEP:-}")"
if [[ -n "$SENSITIVE_HITS" ]]; then
  bad "镜像里有敏感文件（确实要带上就写进 PACK_KEEP）:"
  echo "$SENSITIVE_HITS" | sed 's/^/    /'
else
  ok "无敏感文件"
fi

echo "== 3. 逐层扫描 docker save 归档（控制样本 + 机密标记） =="
SAVE_TAR="$(mktemp -t kiln-save-serve-XXXXXX.tar)"
SCAN_REPORT="$(mktemp -t kiln-scan-serve-XXXXXX.json)"
if ! docker save -o "$SAVE_TAR" "$IMAGE_REF"; then
  err "docker save 失败，无法扫描镜像层"
else
  SCAN_ARGS=(--archive "$SAVE_TAR" --control '[kiln] app=' --report-out "$SCAN_REPORT")
  if [[ -n "${SECRET_MARKER:-}" ]]; then
    SCAN_ARGS+=(--marker-env "SECRET_MARKER=KILN_VERIFY_SECRET_MARKER")
  fi
  if [[ "${CONFIG_ENCRYPT:-off}" == on && -n "${CONFIG_MARKER:-}" ]]; then
    SCAN_ARGS+=(--marker-env "CONFIG_MARKER=KILN_VERIFY_CONFIG_MARKER")
  fi
  if [[ "${CONFIG_ENCRYPT:-off}" == on ]]; then
    SCAN_ARGS+=(--marker-env "CONFIG_KEY=KILN_CONFIG_KEY")
  fi
  SCAN_RC=0
  KILN_VERIFY_SECRET_MARKER="${SECRET_MARKER:-}" \
  KILN_VERIFY_CONFIG_MARKER="${CONFIG_MARKER:-}" \
  python3 "${ENGINE_DIR}/verify_lib.py" scan-archive "${SCAN_ARGS[@]}" >/dev/null || SCAN_RC=$?
  if [[ "$SCAN_RC" -eq 0 ]]; then
    ok "控制样本扫到了，文件系统扫描有效"
    if [[ -z "${SECRET_MARKER:-}" ]]; then
      echo "  [WARN] 没设 SECRET_MARKER，跳过机密标记扫描，这一项没有验证过。"
    else
      ok "文本文件无标记"
    fi
  else
    err "镜像层扫描未通过（详见脱敏结果: $(cat "$SCAN_REPORT" 2>/dev/null || echo '无报告')）"
  fi
fi

echo "== 4. 镜像元数据不含来源痕迹 =="
kiln_check_origin "$IMAGE_REF" "$ORIGIN_MARKERS"

echo "== 5. 起服 + 健康检查 + 接口探针（仅绑定 127.0.0.1） =="
ENV_ARGS=()
for kv in ${VERIFY_ENV:-}; do ENV_ARGS+=(-e "$kv"); done
PORT_BIND="127.0.0.1::${EXPOSE_PORT:-8000}"
if [[ "$HOST_PORT" != "0" ]]; then
  PORT_BIND="127.0.0.1:${HOST_PORT}:${EXPOSE_PORT:-8000}"
fi
# shellcheck disable=SC2086
if ! docker run -d --name "$CNAME" ${VERIFY_DOCKER_ARGS:-} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} -p "$PORT_BIND" "$IMAGE_REF" >/dev/null; then
  err "启动验收容器失败"
  kiln_print_summary || true
  exit 1
fi
ACTUAL_PORT="$(docker port "$CNAME" "${EXPOSE_PORT:-8000}/tcp" 2>/dev/null | head -n1 | awk -F: '{print $NF}')"
if [[ -z "$ACTUAL_PORT" ]]; then
  err "未能解析容器实际映射端口"
  kiln_show_failure_log "$CNAME" || true
  kiln_print_summary || true
  exit 1
fi
echo "    实际绑定地址: http://127.0.0.1:${ACTUAL_PORT}"

if [[ "${HEALTHCHECK_CMD:-true}" == true ]]; then
  if [[ "$VERIFY_STRICT" == on ]]; then
    bad "严格模式禁止 HEALTHCHECK_CMD=true 冒充服务可用"
  else
    echo "  [WARN] 没设 HEALTHCHECK_CMD，判断不了服务有没有真正起来。"
    skip "未设 HEALTHCHECK_CMD（非严格模式允许）"
  fi
fi

HEALTHY=0
SECONDS=0
while [[ "$SECONDS" -lt "$VERIFY_TIMEOUT" ]]; do
  if [[ "$(docker inspect -f '{{.State.Running}}' "$CNAME" 2>/dev/null)" != true ]]; then
    break
  fi
  if docker exec "$CNAME" /bin/sh /app/.kiln/healthcheck.sh >/dev/null 2>&1; then
    HEALTHY=1
    break
  fi
  sleep 1
done

if [[ "$HEALTHY" -eq 1 ]]; then
    ok "健康检查通过（等了 ${SECONDS} 秒）"
elif [[ "$(docker inspect -f '{{.State.Running}}' "$CNAME" 2>/dev/null)" != true ]]; then
  bad "服务提前退出（码 $(docker inspect -f '{{.State.ExitCode}}' "$CNAME" 2>/dev/null || echo unknown)）"
  kiln_show_failure_log "$CNAME" || true
else
  bad "${VERIFY_TIMEOUT} 秒内健康检查没有通过（模型加载慢的服务可以调大 VERIFY_TIMEOUT）"
  kiln_show_failure_log "$CNAME" || true
fi

if [[ -z "${VERIFY_CMD:-}" ]]; then
  if [[ "$VERIFY_STRICT" == on ]]; then
    bad "严格模式必须提供真实业务探针 VERIFY_CMD"
  else
    echo "  [WARN] 没设 VERIFY_CMD，只确认了服务健康，没有验证接口和受保护逻辑。"
    skip "未设 VERIFY_CMD，未验证业务接口"
  fi
elif [[ "$HEALTHY" -eq 1 ]]; then
  VERIFY_RC=0
  VERIFY_OUT="$(VERIFY_BASE_URL="http://127.0.0.1:${ACTUAL_PORT}" VERIFY_CONTAINER="$CNAME" VERSION="$VERSION" PROJECT_DIR="$PROJECT_DIR" \
    timeout 60 bash -euo pipefail -c "$VERIFY_CMD" 2>&1)" || VERIFY_RC=$?
  [[ -n "$VERIFY_OUT" ]] && echo "$VERIFY_OUT" | sed 's/^/    /'
  if [[ "$VERIFY_RC" -eq 0 ]]; then
    ok "接口探针通过"
  else
    bad "接口探针失败（码 ${VERIFY_RC}）"
  fi
fi

echo "== 6. 停止信号 =="
if [[ "$(docker inspect -f '{{.State.Running}}' "$CNAME" 2>/dev/null)" == true ]]; then
  STOP_RC=0
  docker stop -t "$VERIFY_STOP_TIMEOUT" "$CNAME" >/dev/null 2>&1 || STOP_RC=$?
  INSPECT_RC=0
  EXIT_CODE="$(docker inspect -f '{{.State.ExitCode}}' "$CNAME" 2>/dev/null)" || INSPECT_RC=$?
  if [[ "$STOP_RC" -ne 0 || "$INSPECT_RC" -ne 0 || -z "$EXIT_CODE" ]]; then
    err "docker stop/inspect 异常（stop_rc=${STOP_RC}, inspect_rc=${INSPECT_RC}, exit=${EXIT_CODE}）"
  elif [[ "$EXIT_CODE" == "137" ]]; then
    bad "docker stop 后服务被强杀（退出码 137）"
  else
    ok "docker stop 后服务正常退出（码 ${EXIT_CODE}）"
  fi
else
  unknown "服务已不在运行，无法验证停止信号"
fi

echo
if kiln_print_summary; then
  echo "验收通过"
  exit 0
else
  echo "验收失败" >&2
  exit 1
fi
