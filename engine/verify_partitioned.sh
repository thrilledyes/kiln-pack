#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# 分区交付验收：校验四件套、扫描 Runtime 层、装配后跑真实业务探针。
set -uo pipefail

PROJECT_DIR="$(cd "${1:?用法: verify_partitioned.sh <项目目录> <交付目录>}" && pwd)"
DELIVERY_DIR="$(cd "${2:?用法: verify_partitioned.sh <项目目录> <交付目录>}" && pwd)"
ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${ENGINE_DIR}/verify_lib.sh"
# shellcheck disable=SC1090
source "$PROJECT_DIR/pack.conf"

FAIL=0
PROFILE="${PROFILE:-serve}"
CNAME="kiln-verify-part-$$-$(( RANDOM % 9000 + 1000 ))"
INSTANCE_ID="verify-$$"
BASE_DIR="${KILN_ASSEMBLE_BASE:-}"
ALLOW_DISK_ARGS=()
START_JSON=""
HOST_OUT=""
RUN_LOG=""

cleanup() {
  python3 "${ENGINE_DIR}/kiln_cli.py" stop --name "$CNAME" --timeout "${VERIFY_STOP_TIMEOUT:-30}" >/dev/null 2>&1 || true
  if [[ -n "${INSTANCE_ID:-}" && -n "${BASE_DIR:-}" ]]; then
    python3 "${ENGINE_DIR}/kiln_cli.py" cleanup --base-dir "$BASE_DIR" --instance-id "$INSTANCE_ID" >/dev/null 2>&1 || true
  fi
  rm -f "${START_JSON:-/nonexistent-kiln}" "${RUN_LOG:-/nonexistent-kiln}"
  if [[ -n "${HOST_OUT:-}" && -d "$HOST_OUT" ]]; then
    rm -rf "$HOST_OUT"
  fi
}
trap cleanup EXIT

if [[ -z "$BASE_DIR" ]]; then
  if [[ -d /dev/shm ]]; then
    BASE_DIR=/dev/shm
  else
    BASE_DIR="${TMPDIR:-/tmp}"
    ALLOW_DISK_ARGS=(--allow-disk)
    echo "  [WARN] 当前环境没有 /dev/shm，验收装配使用 --allow-disk。"
  fi
fi

echo "== kiln partitioned verify: ${DELIVERY_DIR} =="

echo "== 1. 校验签名、摘要与兼容标识 =="
if python3 "${ENGINE_DIR}/kiln_cli.py" verify "$DELIVERY_DIR" --trusted-pubkey "${KILN_TRUSTED_PUBKEY}"; then
  ok "交付清单签名与分区摘要通过"
else
  err "交付清单校验失败"
  kiln_print_summary || true
  exit 1
fi

IMAGE_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image_id"])' "${DELIVERY_DIR}/manifest.json")"
if ! docker load -i "${DELIVERY_DIR}/runtime.tar" >/dev/null; then
  err "docker load runtime.tar 失败"
  kiln_print_summary || true
  exit 1
fi

echo "== 2. Runtime 不含受保护源码、扩展和策略明文 =="
LISTING=""
if ! LISTING="$(docker run --rm --network none --entrypoint /bin/sh "$IMAGE_ID" -c 'find /app -type f | sort' 2>&1)"; then
  err "枚举 Runtime /app 失败"
else
  echo "$LISTING" | sed 's/^/    /'
  while IFS= read -r rel; do
    [ -z "$rel" ] && continue
    if printf '%s\n' "$LISTING" | grep -qxF -- "/app/${rel}"; then
      bad "Runtime 仍有受保护源码: ${rel}"
    else
      ok "Runtime 无受保护源码: ${rel}"
    fi
    base="${rel%.py}"
    if printf '%s\n' "$LISTING" | grep -qE "^/app/${base}\\..*\\.so$"; then
      bad "Runtime 含受保护扩展: ${base}*.so"
    else
      ok "Runtime 无受保护扩展: ${base}"
    fi
  done < <(python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1]))["protected"]))' "${KILN_EXPECTED_MANIFEST}")
  while IFS= read -r rel; do
    [ -z "$rel" ] && continue
    if printf '%s\n' "$LISTING" | grep -qxF -- "/app/${rel}"; then
      bad "Runtime 仍有策略明文: ${rel}"
    else
      ok "Runtime 无策略明文: ${rel}"
    fi
  done < <(python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1])).get("policy",[])))' "${KILN_EXPECTED_MANIFEST}")
fi

echo "== 3. 扫描 runtime.tar 层与配套包 =="
SCAN_ARGS=(--archive "${DELIVERY_DIR}/runtime.tar" --control '[kiln] app=')
if [[ -n "${SECRET_MARKER:-}" ]]; then
  SCAN_ARGS+=(--marker-env "SECRET_MARKER=KILN_VERIFY_SECRET_MARKER")
fi
if [[ -n "${CONFIG_MARKER:-}" ]]; then
  SCAN_ARGS+=(--marker-env "CONFIG_MARKER=KILN_VERIFY_CONFIG_MARKER")
fi
SCAN_RC=0
KILN_VERIFY_SECRET_MARKER="${SECRET_MARKER:-}" \
KILN_VERIFY_CONFIG_MARKER="${CONFIG_MARKER:-}" \
python3 "${ENGINE_DIR}/verify_lib.py" scan-archive "${SCAN_ARGS[@]}" >/dev/null || SCAN_RC=$?
if [[ "$SCAN_RC" -eq 0 ]]; then
  ok "控制样本扫到了，Runtime 层扫描有效"
else
  err "Runtime 层扫描未通过"
fi
if [[ -n "${CONFIG_MARKER:-}" ]]; then
  if grep -aFq -- "$CONFIG_MARKER" "${DELIVERY_DIR}/core.kpkg" "${DELIVERY_DIR}/policy.kpkg" "${DELIVERY_DIR}/manifest.json" 2>/dev/null; then
    bad "配套包或清单中出现策略明文标记"
  else
    ok "配套包与清单无策略明文标记"
  fi
fi

echo "== 4. 启动装配后的业务 =="
START_JSON="$(mktemp -t kiln-start-XXXXXX.json)"
START_ARGS=(
  "$DELIVERY_DIR"
  --trusted-pubkey "${KILN_TRUSTED_PUBKEY}"
  --core-key-file "${KILN_CORE_KEY_FILE}"
  --base-dir "$BASE_DIR"
  --instance-id "$INSTANCE_ID"
  --name "$CNAME"
  --detach
  ${ALLOW_DISK_ARGS[@]+"${ALLOW_DISK_ARGS[@]}"}
)
if [[ -n "${KILN_POLICY_KEY_FILE:-}" ]]; then
  START_ARGS+=(--policy-key-file "${KILN_POLICY_KEY_FILE}")
fi
for kv in ${VERIFY_ENV:-}; do START_ARGS+=(-e "$kv"); done

if [[ "$PROFILE" == serve ]]; then
  HOST_PORT="${VERIFY_HOST_PORT:-0}"
  if [[ "$HOST_PORT" == "0" ]]; then
    START_ARGS+=(--port "127.0.0.1::${EXPOSE_PORT:-8000}")
  else
    START_ARGS+=(--port "127.0.0.1:${HOST_PORT}:${EXPOSE_PORT:-8000}")
  fi
  if ! python3 "${ENGINE_DIR}/kiln_cli.py" start "${START_ARGS[@]}" >"$START_JSON"; then
    err "分区 serve 启动失败"
    kiln_print_summary || true
    exit 1
  fi
  ACTUAL_PORT="$(docker port "$CNAME" "${EXPOSE_PORT:-8000}/tcp" 2>/dev/null | awk -F: 'NR==1{print $NF}')"
  if [[ -z "$ACTUAL_PORT" ]]; then
    err "未能解析容器实际映射端口"
  else
    echo "    实际绑定地址: http://127.0.0.1:${ACTUAL_PORT}"
  fi
  HEALTHY=0
  SECONDS=0
  VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-60}"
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
    bad "分区模式必须提供真实业务探针 VERIFY_CMD"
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
  if [[ "$(docker inspect -f '{{.State.Running}}' "$CNAME" 2>/dev/null)" == true ]]; then
    docker stop -t "${VERIFY_STOP_TIMEOUT:-30}" "$CNAME" >/dev/null 2>&1 || true
    EXIT_CODE="$(docker inspect -f '{{.State.ExitCode}}' "$CNAME" 2>/dev/null || true)"
    if [[ "$EXIT_CODE" == "137" ]]; then
      bad "docker stop 后服务被强杀（码 137）"
    elif [[ -n "$EXIT_CODE" ]]; then
      ok "docker stop 后服务正常退出（码 ${EXIT_CODE}）"
    else
      err "无法读取停止后的退出码"
    fi
  fi
else
  HOST_OUT="$(mktemp -d -t kiln-part-train-XXXXXX)"
  chown "${RUNTIME_UID:-10001}:${RUNTIME_GID:-10001}" "$HOST_OUT" 2>/dev/null || chmod 0775 "$HOST_OUT"
  START_ARGS+=(-v "$HOST_OUT:${OUTPUT_DIR:-/workspace/output}")
  RUN_LOG="$(mktemp -t kiln-part-train-log-XXXXXX)"
  if ! python3 "${ENGINE_DIR}/kiln_cli.py" start "${START_ARGS[@]}" >"$START_JSON"; then
    err "分区 train 启动失败"
    kiln_print_summary || true
    exit 1
  fi
  SECONDS=0
  VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-300}"
  while [[ "$SECONDS" -lt "$VERIFY_TIMEOUT" ]]; do
    if [[ "$(docker inspect -f '{{.State.Running}}' "$CNAME" 2>/dev/null)" != true ]]; then
      break
    fi
    sleep 1
  done
  docker logs "$CNAME" >"$RUN_LOG" 2>&1 || true
  EXIT_CODE="$(docker inspect -f '{{.State.ExitCode}}' "$CNAME" 2>/dev/null || true)"
  echo "    作业退出码: ${EXIT_CODE}"
  if [[ "$EXIT_CODE" == "0" ]]; then
    ok "训练作业正常退出（码 0）"
  else
    bad "训练作业异常退出（码 ${EXIT_CODE}）"
    kiln_show_failure_log "$CNAME" || true
  fi
  CKPT_RC=0
  python3 "${ENGINE_DIR}/verify_lib.py" checkpoint --dir "$HOST_OUT" --glob "${CKPT_GLOB:-*.pt}" >/dev/null || CKPT_RC=$?
  if [[ "$CKPT_RC" -eq 0 ]]; then
    ok "checkpoint 校验通过"
  else
    bad "checkpoint 校验失败"
  fi
  LOSS_RC=0
  python3 "${ENGINE_DIR}/verify_lib.py" loss --log-file "$RUN_LOG" --loss-tag "${LOSS_TAG:-loss=}" >/dev/null || LOSS_RC=$?
  if [[ "$LOSS_RC" -eq 0 ]]; then
    ok "loss 校验通过"
  else
    bad "loss 校验失败"
  fi
fi

echo
if kiln_print_summary; then
  echo "验收通过"
  exit 0
else
  echo "验收失败" >&2
  exit 1
fi
