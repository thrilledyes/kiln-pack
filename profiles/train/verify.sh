#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# kiln-pack train 验收：固定不可变 Image ID，独立临时目录，严格检查所有命令退出码与统一汇总。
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
ORIGIN_MARKERS="${ORIGIN_MARKERS:-}"
VERIFY_STOP_TIMEOUT="${VERIFY_STOP_TIMEOUT:-30}"
VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-300}"
OUTPUT_DIR="${OUTPUT_DIR:-/workspace/output}"
CKPT_GLOB="${CKPT_GLOB:-*.pt}"
LOSS_TAG="${LOSS_TAG:-loss=}"
RUNTIME_UID="${RUNTIME_UID:-10001}"
RUNTIME_GID="${RUNTIME_GID:-$RUNTIME_UID}"
FAIL=0

SMOKE_OUT=""; WRONG_OUT=""; STOP_OUT=""; RUN_LOG=""; SAVE_TAR=""; SCAN_REPORT=""
STOP_NAME="kiln-verify-stop-$$-$(( RANDOM % 9000 + 1000 ))"

cleanup() {
  docker rm -fv "$STOP_NAME" >/dev/null 2>&1 || true
  for d in "${SMOKE_OUT:-}" "${WRONG_OUT:-}" "${STOP_OUT:-}"; do
    if [[ -n "$d" && -d "$d" ]]; then
      if [[ -n "${IMAGE_REF:-}" ]]; then
        docker run --rm --user 0 --network none --entrypoint /bin/sh -v "$d:/kiln-out" "$IMAGE_REF" \
          -c 'rm -rf /kiln-out/* /kiln-out/.[!.]*' >/dev/null 2>&1 || true
      fi
      rm -rf "$d"
    fi
  done
  rm -f "${RUN_LOG:-/nonexistent-kiln}" "${SAVE_TAR:-/nonexistent-kiln}" "${SCAN_REPORT:-/nonexistent-kiln}"
}
trap cleanup EXIT

if [[ -z "$IMAGE_REF" ]]; then
  if ! IMAGE_REF="$(kiln_resolve_image_id "$TAG")"; then
    err "无法将 ${TAG} 解析为不可变 Image ID"
    kiln_print_summary || true
    exit 1
  fi
fi
echo "== kiln train verify: ${IMAGE_REF} (strict=${VERIFY_STRICT}) =="

echo "== 1. 镜像里的文件 =="
if ! LISTING="$(docker run --rm --network none --entrypoint /bin/sh "$IMAGE_REF" -c 'find /app -type f | sort' 2>&1)"; then
  err "枚举镜像 /app 文件失败"
  kiln_print_summary || true
  exit 1
fi
echo "$LISTING" | sed 's/^/    /'

echo "== 2. 受保护的 .py 不在镜像里 =="
PROT_LIST=""
if ! PROT_LIST="$(docker run --rm --network none --entrypoint /bin/sh "$IMAGE_REF" -c 'cat /app/.kiln/protected.list 2>/dev/null' 2>&1)"; then
  err "读取 /app/.kiln/protected.list 失败"
elif [[ -z "$PROT_LIST" ]]; then
  bad "镜像里没有 /app/.kiln/protected.list"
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
  bad "镜像里有敏感文件:"
  echo "$SENSITIVE_HITS" | sed 's/^/    /'
else
  ok "无敏感文件"
fi

if [[ -z "${SECRET_MARKER:-}" ]]; then
  echo "  [WARN] 没设 SECRET_MARKER，跳过机密标记扫描，这一项没有验证过。"
fi

echo "== 3. 镜像元数据不含来源痕迹 =="
kiln_check_origin "$IMAGE_REF" "$ORIGIN_MARKERS"

echo "== 4. 冒烟训练（独立临时目录 + 硬超时）=="
ENV_ARGS=()
for kv in ${VERIFY_ENV:-}; do ENV_ARGS+=(-e "$kv"); done
KEY_ARGS=()
[ "${CONFIG_ENCRYPT:-off}" = on ] && KEY_ARGS=(-e KILN_CONFIG_KEY)
SMOKE_ARGS=()
if [[ -n "${VERIFY_START_CMD:-}" ]]; then
  SMOKE_ARGS=(-e "KILN_VERIFY_START_CMD=${VERIFY_START_CMD}")
fi

SMOKE_OUT="$(mktemp -d -t kiln-train-smoke-XXXXXX)"
# 使用匹配运行用户的属主或组权限，绝不使用 chmod 777
chown "${RUNTIME_UID}:${RUNTIME_GID}" "$SMOKE_OUT" 2>/dev/null || chmod 0775 "$SMOKE_OUT"
RUN_LOG="$(mktemp -t kiln-train-log-XXXXXX)"
START_NS="$(python3 -c 'import time; print(time.time_ns())')"

# shellcheck disable=SC2086
timeout "$VERIFY_TIMEOUT" docker run --rm ${VERIFY_DOCKER_ARGS:-} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} ${KEY_ARGS[@]+"${KEY_ARGS[@]}"} ${SMOKE_ARGS[@]+"${SMOKE_ARGS[@]}"} -v "$SMOKE_OUT:$OUTPUT_DIR" "$IMAGE_REF" 2>&1 | tee "$RUN_LOG"
PIPE_RCS=("${PIPESTATUS[@]}")
RC="${PIPE_RCS[0]}"
TEE_RC="${PIPE_RCS[1]}"
if [[ "$TEE_RC" -ne 0 ]]; then
  err "写入验收日志失败（tee rc=${TEE_RC}）"
fi
echo "    作业退出码: $RC"
if [[ "$RC" -eq 0 ]]; then
  ok "训练作业正常退出（码 0）"
else
  bad "训练作业异常退出或超时（码 ${RC}）"
fi

if [[ -n "${VERIFY_LOG_CONTAINS:-}" ]]; then
  if grep -qF -- "$VERIFY_LOG_CONTAINS" "$RUN_LOG"; then
    ok "日志里有 ${VERIFY_LOG_CONTAINS}"
  else
    bad "日志里没有 ${VERIFY_LOG_CONTAINS}"
  fi
fi

# checkpoint 校验：本次产生、非链接、非空普通文件
CKPT_RES="$(python3 "${ENGINE_DIR}/verify_lib.py" checkpoint --dir "$SMOKE_OUT" --glob "$CKPT_GLOB" --after-ns "$START_NS" 2>&1)"
CKPT_RC=$?
if [[ "$CKPT_RC" -eq 0 ]]; then
  ok "checkpoint 校验通过: ${CKPT_RES}"
else
  bad "checkpoint 校验失败: ${CKPT_RES}"
fi

# loss 趋势校验：所有采样有限、至少两点、首末不升
LOSS_ARGS=(--log-file "$RUN_LOG" --loss-tag "$LOSS_TAG")
if [[ "${VERIFY_LOSS:-on}" == off ]]; then
  LOSS_ARGS+=(--disabled)
fi
LOSS_RES="$(python3 "${ENGINE_DIR}/verify_lib.py" loss "${LOSS_ARGS[@]}" 2>&1)"
LOSS_RC=$?
python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import verify_lib; s=verify_lib.parse_losses(open(sys.argv[2],encoding="utf-8",errors="replace").read(), sys.argv[3]);
print("    loss first=%s last=%s" % (s[0][0], s[-1][0]) if s else "    loss first= last=")' "${ENGINE_DIR}" "$RUN_LOG" "$LOSS_TAG"
if [[ "${VERIFY_LOSS:-on}" == off ]]; then
  echo "  [WARN] VERIFY_LOSS=off，跳过 loss 检查，这一项没有验证过。"
  skip "VERIFY_LOSS=off，跳过 loss 趋势检查"
elif [[ "$LOSS_RC" -eq 0 ]]; then
  ok "loss 校验通过: ${LOSS_RES}"
else
  bad "loss 校验失败: ${LOSS_RES}"
fi

echo "== 5. 配置加密与逐层扫描 =="
if [[ "${CONFIG_ENCRYPT:-off}" != on ]]; then
  skip "CONFIG_ENCRYPT=off，配置按明文交付"
elif [[ -z "$(printenv KILN_CONFIG_KEY 2>/dev/null)" ]]; then
  err "CONFIG_ENCRYPT=on 但未设置 KILN_CONFIG_KEY"
else
  NOKEY_LOG="$(timeout 60 docker run --rm ${VERIFY_DOCKER_ARGS:-} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} "$IMAGE_REF" 2>&1)"; NOKEY_RC=$?
  if [[ "$NOKEY_RC" -ne 0 ]] && printf '%s\n' "$NOKEY_LOG" | grep -qF '缺少必需环境变量: KILN_CONFIG_KEY'; then
    ok "缺密钥时拒绝起训（码 ${NOKEY_RC}）"
  else
    bad "缺密钥时未被正确拒绝（码 ${NOKEY_RC}）"
  fi
  WRONG_OUT="$(mktemp -d -t kiln-train-wrong-XXXXXX)"
  chown "${RUNTIME_UID}:${RUNTIME_GID}" "$WRONG_OUT" 2>/dev/null || chmod 0775 "$WRONG_OUT"
  WRONG_KEY="$(head -c 32 /dev/urandom | base64)"
  WRONG_LOG="$(timeout 60 docker run --rm ${VERIFY_DOCKER_ARGS:-} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} ${SMOKE_ARGS[@]+"${SMOKE_ARGS[@]}"} -e "KILN_CONFIG_KEY=${WRONG_KEY}" -v "$WRONG_OUT:$OUTPUT_DIR" "$IMAGE_REF" 2>&1)"; WRONG_RC=$?
  if [[ "$WRONG_RC" -ne 0 ]] && printf '%s\n' "$WRONG_LOG" | grep -qF '解密失败'; then
    ok "错误密钥时解密失败，作业中止（码 ${WRONG_RC}）"
  else
    bad "错密钥时未按预期解密失败（码 ${WRONG_RC}）"
  fi

  SAVE_TAR="$(mktemp -t kiln-save-train-XXXXXX.tar)"
  SCAN_REPORT="$(mktemp -t kiln-scan-train-XXXXXX.json)"
  if ! docker save -o "$SAVE_TAR" "$IMAGE_REF"; then
    err "docker save 失败，无法扫描镜像层"
  else
    SCAN_ARGS=(--archive "$SAVE_TAR" --control 'KILNCFG1' --report-out "$SCAN_REPORT" --marker-env "CONFIG_KEY=KILN_CONFIG_KEY")
    if [[ -n "${CONFIG_MARKER:-}" ]]; then
      SCAN_ARGS+=(--marker-env "CONFIG_MARKER=KILN_VERIFY_CONFIG_MARKER")
    fi
    if [[ -n "${SECRET_MARKER:-}" ]]; then
      SCAN_ARGS+=(--marker-env "SECRET_MARKER=KILN_VERIFY_SECRET_MARKER")
    fi
    SCAN_RC=0
    KILN_VERIFY_SECRET_MARKER="${SECRET_MARKER:-}" \
    KILN_VERIFY_CONFIG_MARKER="${CONFIG_MARKER:-}" \
    python3 "${ENGINE_DIR}/verify_lib.py" scan-archive "${SCAN_ARGS[@]}" >/dev/null || SCAN_RC=$?
    if [[ "$SCAN_RC" -eq 0 ]]; then
      ok "控制样本扫到了，镜像层扫描有效"
      ok "所有镜像层里无配置明文"
    else
      err "镜像层扫描未通过（详见脱敏结果: $(cat "$SCAN_REPORT" 2>/dev/null || echo '无报告')）"
    fi
  fi
fi

echo "== 6. 停止信号（独立临时目录）=="
STOP_OUT="$(mktemp -d -t kiln-train-stop-XXXXXX)"
chown "${RUNTIME_UID}:${RUNTIME_GID}" "$STOP_OUT" 2>/dev/null || chmod 0775 "$STOP_OUT"
# shellcheck disable=SC2086
if ! docker run -d --name "$STOP_NAME" ${VERIFY_DOCKER_ARGS:-} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} ${KEY_ARGS[@]+"${KEY_ARGS[@]}"} ${SMOKE_ARGS[@]+"${SMOKE_ARGS[@]}"} -v "$STOP_OUT:$OUTPUT_DIR" "$IMAGE_REF" >/dev/null; then
  err "启动停止演练容器失败"
else
  SECONDS=0
  while [[ "$SECONDS" -lt 60 ]]; do
    STOP_LOG="$(docker logs "$STOP_NAME" 2>&1 || true)"
    if [[ "$STOP_LOG" == *'[kiln] 起训: '* || "$(docker inspect -f '{{.State.Running}}' "$STOP_NAME" 2>/dev/null)" != true ]]; then
      break
    fi
    sleep 1
  done
  if [[ "$(docker inspect -f '{{.State.Running}}' "$STOP_NAME" 2>/dev/null)" == true ]]; then
    STOP_RC=0
    docker stop -t "$VERIFY_STOP_TIMEOUT" "$STOP_NAME" >/dev/null 2>&1 || STOP_RC=$?
    INSPECT_RC=0
    EXIT_CODE="$(docker inspect -f '{{.State.ExitCode}}' "$STOP_NAME" 2>/dev/null)" || INSPECT_RC=$?
    if [[ "$STOP_RC" -ne 0 || "$INSPECT_RC" -ne 0 || -z "$EXIT_CODE" ]]; then
      err "docker stop/inspect 异常（stop_rc=${STOP_RC}, inspect_rc=${INSPECT_RC}, exit=${EXIT_CODE}）"
    elif [[ "$EXIT_CODE" == "137" ]]; then
      bad "docker stop 后作业被强杀（退出码 137）"
    else
      ok "docker stop 后作业正常退出（码 ${EXIT_CODE}）"
    fi
  elif [[ "$(docker logs "$STOP_NAME" 2>&1 || true)" == *'[kiln] 起训: '* ]]; then
    unknown "作业太短，在发出停止信号前已结束，未能验证 SIGTERM"
  else
    bad "作业没有起来，无法验证停止信号（码 $(docker inspect -f '{{.State.ExitCode}}' "$STOP_NAME" 2>/dev/null)）"
    kiln_show_failure_log "$STOP_NAME" || true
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
