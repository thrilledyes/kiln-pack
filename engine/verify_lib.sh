# shellcheck shell=bash
# SPDX-License-Identifier: Apache-2.0
# 两个 profile 的验收脚本共用的检查。
# 统一状态语义：PASS / FAIL / ERROR / SKIP / UNKNOWN，只有所有必需项 PASS 才能发布。

KILN_CHECK_COUNT=0
KILN_FAIL_COUNT=0
KILN_ERROR_COUNT=0
KILN_UNKNOWN_COUNT=0
KILN_SKIP_COUNT=0

ok()      { KILN_CHECK_COUNT=$((KILN_CHECK_COUNT + 1)); echo "  [PASS] $*"; }
bad()     { KILN_CHECK_COUNT=$((KILN_CHECK_COUNT + 1)); KILN_FAIL_COUNT=$((KILN_FAIL_COUNT + 1)); FAIL=1; echo "  [FAIL] $*"; }
err()     { KILN_CHECK_COUNT=$((KILN_CHECK_COUNT + 1)); KILN_ERROR_COUNT=$((KILN_ERROR_COUNT + 1)); FAIL=1; echo "  [ERROR] $*"; }
unknown() { KILN_CHECK_COUNT=$((KILN_CHECK_COUNT + 1)); KILN_UNKNOWN_COUNT=$((KILN_UNKNOWN_COUNT + 1)); FAIL=1; echo "  [UNKNOWN] $*"; }
skip()    { KILN_CHECK_COUNT=$((KILN_CHECK_COUNT + 1)); KILN_SKIP_COUNT=$((KILN_SKIP_COUNT + 1)); echo "  [SKIP] $*（未验证）"; }

kiln_print_summary() {
  echo "  汇总: 共 ${KILN_CHECK_COUNT} 项 | FAIL=${KILN_FAIL_COUNT} ERROR=${KILN_ERROR_COUNT} UNKNOWN=${KILN_UNKNOWN_COUNT} SKIP=${KILN_SKIP_COUNT}"
  if [[ "$KILN_FAIL_COUNT" -eq 0 && "$KILN_ERROR_COUNT" -eq 0 && "$KILN_UNKNOWN_COUNT" -eq 0 ]]; then
    return 0
  fi
  return 1
}

# 固定 tag 到不可变 Image ID，防止验收过程中 tag 被并发任务覆盖。
kiln_resolve_image_id() {
  local ref="$1" id
  if ! id="$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null)"; then
    return 1
  fi
  [[ -n "$id" ]] || return 1
  printf '%s' "$id"
}

# 容器起不来时打印日志（限流读取并保留首个错误行与尾部摘要，识别 ninja/nvcc/JIT 编译错误）。
kiln_show_failure_log() {
  local name="$1" log errors
  if ! log="$(docker logs --tail 400 "$name" 2>&1)"; then
    echo "    [ERROR] 读取容器日志失败: ${name}"
    return 1
  fi
  errors="$(printf '%s\n' "$log" | grep -nE 'Traceback|Error|Exception|FATAL|Fatal|[Dd]enied|Ninja build failed|nvcc fatal|JIT|OOM|Killed' | head -n 20 || true)"
  if [[ -n "$errors" ]]; then
    echo "    --- 日志里的错误（首个有效错误起最多 20 行）---"
    printf '%s\n' "$errors" | sed 's/^/    /'
  fi
  echo "    --- 日志结尾（最后 15 行）---"
  printf '%s\n' "$log" | tail -n 15 | sed 's/^/    /'
}

# 检查镜像元数据有没有来源痕迹。严格检查 docker history 退出码，失败记 ERROR 而非 PASS。
kiln_check_origin() {
  local ref="$1" markers="$2" history own pat marker
  pat='github\.com'
  for marker in $markers; do pat="${pat}|${marker}"; done
  if ! history="$(docker history --no-trunc --format '{{.CreatedBy}}' "$ref" 2>&1)"; then
    err "docker history 执行失败，无法校验来源痕迹"
    return 1
  fi
  if own="$(printf '%s\n' "$history" | awk '/kiln\.runtime\.begin/ { found = 1 } !found { print } END { exit found ? 0 : 3 }')"; then
    echo "  [i] 只查本次构建写入的内容，底座自带的不算。"
  else
    echo "  [WARN] 镜像里没有构建起点标记（请用新版引擎重新打包），只能查全部历史，底座的内容可能造成误报。"
    own="$history"
  fi
  local grep_rc=0
  printf '%s\n%s\n' "$ref" "$own" | grep -qiE "$pat" || grep_rc=$?
  if [[ "$grep_rc" -eq 0 ]]; then
    bad "元数据里有来源痕迹（匹配 /${pat}/）"
  elif [[ "$grep_rc" -eq 1 ]]; then
    ok "元数据无来源痕迹"
  else
    err "grep 检查来源痕迹异常（rc=${grep_rc}）"
  fi
}
