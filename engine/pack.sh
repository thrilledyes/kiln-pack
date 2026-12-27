#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# kiln-pack 通用打包脚本：读一份 pack.conf，产出“看不到源码、能跑、能查版本、能做验收”的交付物。
# 用法: pack.sh <项目目录，含 pack.conf> [额外 docker build 参数（白名单）...]
#
# 支持两种交付形态（PROFILE=serve|train）和两种交付模式（DELIVERY_MODE=monolithic|partitioned）。
# 未指定 DELIVERY_MODE 时默认 monolithic，兼容原单镜像用法。
set -euo pipefail

ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${ENGINE_DIR}/.." && pwd)"
# shellcheck disable=SC1091
source "${ENGINE_DIR}/sensitive.sh"

if [ $# -lt 1 ]; then
  echo "用法: $0 <项目目录，含 pack.conf> [额外 docker build 参数...]" >&2
  exit 2
fi
PROJECT_DIR="$(cd "$1" && pwd)"
shift
EXTRA_BUILD_ARGS=("$@")

# 白名单校验额外 docker build 参数，防止绕过发布顺序、覆盖保留参数或导出含源码中间层。
if ((${#EXTRA_BUILD_ARGS[@]})); then
  expect_net_none=0
  for arg in "${EXTRA_BUILD_ARGS[@]}"; do
    if (( expect_net_none )); then
      if [[ "$arg" != "none" ]]; then
        echo "!! --network 仅允许设为 none，拒绝: --network ${arg}" >&2
        exit 2
      fi
      expect_net_none=0
      continue
    fi
    case "$arg" in
      --no-cache|--pull=false|--quiet|-q|--progress=*|--network=none) ;;
      --network)
        expect_net_none=1
        ;;
      --target|--target=*|--output|--output=*|-o|--build-arg|--build-arg=*|--cache-to|--cache-to=*|--secret|--secret=*|--ssh|--ssh=*)
        echo "!! 不允许的额外 docker build 参数: ${arg}（防止覆盖保留参数或导出源码中间层）" >&2
        exit 2
        ;;
      *)
        echo "!! 拒绝不在白名单内的额外 docker build 参数: ${arg}" >&2
        exit 2
        ;;
    esac
  done
  if (( expect_net_none )); then
    echo "!! --network 缺少参数值（仅允许 none）" >&2
    exit 2
  fi
fi

CONF="${PROJECT_DIR}/pack.conf"
if [ ! -f "$CONF" ]; then
  echo "!! 找不到 $CONF" >&2
  exit 2
fi

# 仅在受信打包阶段读取经审核的本地 pack.conf。
# shellcheck disable=SC1090
source "$CONF"

: "${APP_NAME:?pack.conf 必须设置 APP_NAME}"
: "${VERSION:?pack.conf 必须设置 VERSION}"
: "${RUNTIME_BASE:?pack.conf 必须设置 RUNTIME_BASE}"
: "${BUILDER_BASE:?pack.conf 必须设置 BUILDER_BASE}"
: "${SRC_DIR:?pack.conf 必须设置 SRC_DIR}"
: "${START_CMD:?pack.conf 必须设置 START_CMD}"

PROFILE="${PROFILE:-serve}"
DELIVERY_MODE="${DELIVERY_MODE:-monolithic}"
if [[ "$DELIVERY_MODE" == partitioned ]]; then
  VERIFY_STRICT="${VERIFY_STRICT:-on}"
else
  VERIFY_STRICT="${VERIFY_STRICT:-off}"
fi

case "$DELIVERY_MODE" in
  monolithic|partitioned) ;;
  *)
    echo "!! 未知 DELIVERY_MODE='${DELIVERY_MODE}'。支持: monolithic | partitioned。" >&2
    exit 2
    ;;
esac
case "$VERIFY_STRICT" in
  on|off) ;;
  *)
    echo "!! 未知 VERIFY_STRICT='${VERIFY_STRICT}'。支持: on | off。" >&2
    exit 2
    ;;
esac

PROFILE_DIR="${REPO_ROOT}/profiles/${PROFILE}"
if [ ! -d "$PROFILE_DIR" ]; then
  echo "!! 未知 PROFILE='${PROFILE}'，profiles/ 下可用: $(ls -1 "${REPO_ROOT}/profiles" 2>/dev/null | tr '\n' ' ')" >&2
  exit 2
fi
if [ ! -f "${PROFILE_DIR}/Dockerfile" ] || [ ! -f "${PROFILE_DIR}/launch.sh" ] || [ ! -f "${PROFILE_DIR}/verify.sh" ]; then
  echo "!! profile '${PROFILE}' 不完整：需要 Dockerfile / launch.sh / verify.sh" >&2
  exit 2
fi

PROTECT_GLOBS="${PROTECT_GLOBS:-}"
PUBLIC_GLOBS="${PUBLIC_GLOBS:-}"
EXCLUDE_GLOBS="${EXCLUDE_GLOBS:-}"
PIP_REQUIREMENTS="${PIP_REQUIREMENTS:-}"
PIP_INSTALL_ARGS="${PIP_INSTALL_ARGS:-}"
if [[ -n "$(printf '%s\n' "$PIP_INSTALL_ARGS" | kiln_lines_with_url_credentials)" ]]; then
  echo "!! PIP_INSTALL_ARGS 不能带账号密码（它会留在镜像历史里）。私有依赖的安全做法见 SETUP.md「私有依赖」。" >&2
  exit 2
fi

EXPOSE_PORT="${EXPOSE_PORT:-8000}"
if [[ ! "$EXPOSE_PORT" =~ ^[0-9]+$ ]] || (( EXPOSE_PORT < 1 || EXPOSE_PORT > 65535 )); then
  echo "!! EXPOSE_PORT 必须是 1-65535 的端口号（当前 ${EXPOSE_PORT}）。" >&2
  exit 2
fi
RUNTIME_UID="${RUNTIME_UID:-10001}"
RUNTIME_GID="${RUNTIME_GID:-$RUNTIME_UID}"
if [[ ! "$RUNTIME_UID" =~ ^[1-9][0-9]*$ || ! "$RUNTIME_GID" =~ ^[1-9][0-9]*$ ]]; then
  echo "!! RUNTIME_UID / RUNTIME_GID 必须是正整数，不能用 root（当前 ${RUNTIME_UID}:${RUNTIME_GID}）。" >&2
  exit 2
fi
if [[ "${VERIFY_LOSS:-on}" != on && "${VERIFY_LOSS:-on}" != off ]]; then
  echo "!! 未知 VERIFY_LOSS='${VERIFY_LOSS}'。支持: on | off。" >&2
  exit 2
fi
HEALTH_START_PERIOD="${HEALTH_START_PERIOD:-20s}"
if [[ ! "$HEALTH_START_PERIOD" =~ ^[0-9]+(s|m|h)$ ]]; then
  echo "!! HEALTH_START_PERIOD 要写成 600s、10m 这样（当前 ${HEALTH_START_PERIOD}）。" >&2
  exit 2
fi
HEALTHCHECK_CMD="${HEALTHCHECK_CMD:-true}"
SECRET_MARKER="${SECRET_MARKER:-}"
REQUIRED_ENV="${REQUIRED_ENV:-}"

LAUNCHER="${LAUNCHER:-single}"
NPROC_PER_NODE="${NPROC_PER_NODE:-1}"
if [[ ! "$NPROC_PER_NODE" =~ ^[1-9][0-9]*$ ]]; then
  echo "!! NPROC_PER_NODE 必须是正整数（当前 ${NPROC_PER_NODE}）。" >&2
  exit 2
fi
TORCHRUN_ARGS="${TORCHRUN_ARGS:-}"
DEEPSPEED_ARGS="${DEEPSPEED_ARGS:-}"
ACCELERATE_ARGS="${ACCELERATE_ARGS:-}"
OUTPUT_DIR="${OUTPUT_DIR:-/workspace/output}"

# 配置加密现已同时支持 serve 和 train。
CONFIG_ENCRYPT="${CONFIG_ENCRYPT:-off}"
CONFIG_GLOBS="${CONFIG_GLOBS:-}"
CONFIG_MATERIALIZE="${CONFIG_MATERIALIZE:-}"
PACK_KEEP="${PACK_KEEP:-}"

case "$CONFIG_ENCRYPT" in
  off) ;;
  on)
    if [ -z "$CONFIG_GLOBS" ]; then
      echo "!! CONFIG_ENCRYPT=on 时必须设置 CONFIG_GLOBS，例如 configs/*.yaml。" >&2
      exit 2
    fi
    if [ "$DELIVERY_MODE" = partitioned ]; then
      if [ -z "${KILN_POLICY_KEY_FILE:-}" ] && [ -z "$(printenv KILN_POLICY_KEY 2>/dev/null)" ]; then
        echo "!! 分区模式 CONFIG_ENCRYPT=on 时必须提供 KILN_POLICY_KEY_FILE 或 KILN_POLICY_KEY。" >&2
        exit 2
      fi
    elif [ -z "$(printenv KILN_CONFIG_KEY 2>/dev/null)" ]; then
      echo "!! CONFIG_ENCRYPT=on 时必须 export KILN_CONFIG_KEY（可用 openssl rand -base64 32 生成，自己保管好）。" >&2
      exit 2
    fi
    ;;
  *)
    echo "!! 未知 CONFIG_ENCRYPT='${CONFIG_ENCRYPT}'。支持: on | off。" >&2
    exit 2
    ;;
esac

if [[ "$SRC_DIR" = /* ]]; then
  SRC_ABS="$(cd "$SRC_DIR" && pwd)"
else
  SRC_ABS="$(cd "${PROJECT_DIR}/${SRC_DIR}" && pwd)"
fi

# 校验 OUTPUT_DIR 安全性（不能是 /、源码目录、工具目录或其祖先）
python3 "${ENGINE_DIR}/manifest.py" validate-output-dir \
  --output-dir "$OUTPUT_DIR" \
  --src-abs "$SRC_ABS"

# requirements 凭据检查
if [[ -n "$PIP_REQUIREMENTS" ]]; then
  if [[ ! -f "${SRC_ABS}/${PIP_REQUIREMENTS}" ]]; then
    echo "!! 声明的 PIP_REQUIREMENTS 不存在: ${PIP_REQUIREMENTS}" >&2
    exit 2
  fi
  REQ_CREDS="$(cd "$SRC_ABS" && kiln_requirements_credentials "$PIP_REQUIREMENTS")"
  if [[ -n "$REQ_CREDS" ]]; then
    echo "!! 这些位置的地址带账号密码或令牌，它们会随镜像发出（私有依赖的安全做法见 SETUP.md「私有依赖」）:" >&2
    printf '%s\n' "$REQ_CREDS" | sed 's/^/    /' >&2
    exit 2
  fi
fi

# 唯一文件选择与路径安全校验：由 manifest.py 一次性完成，消除 Shell 两次展开与 ** 误判。
MANIFEST_REQ=""
EXPECTED_MANIFEST=""
BUILD_CTX=""
RENDERED_DOCKERFILE=""
IID_FILE=""
CONFIG_TOOL_TAG=""
CAND_TAG=""
KEY_TMP=""
DELIVERY_TMP=""
EVIDENCE_OUT=""

cleanup() {
  local rc=$?
  rm -rf "${BUILD_CTX:-/nonexistent-kiln}" \
         "${RENDERED_DOCKERFILE:-/nonexistent-kiln}" \
         "${MANIFEST_REQ:-/nonexistent-kiln}" \
         "${EXPECTED_MANIFEST:-/nonexistent-kiln}" \
         "${IID_FILE:-/nonexistent-kiln}" \
         "${KEY_TMP:-/nonexistent-kiln}" \
         "${DELIVERY_TMP:-/nonexistent-kiln}" \
         "${EVIDENCE_OUT:-/nonexistent-kiln}"
  if [[ -n "${CONFIG_TOOL_TAG:-}" ]]; then
    docker image rm -f "$CONFIG_TOOL_TAG" >/dev/null 2>&1 || true
  fi
  if [[ -n "${CAND_TAG:-}" && "$rc" -ne 0 ]]; then
    docker image rm -f "$CAND_TAG" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

MANIFEST_REQ="$(mktemp)"
EXPECTED_MANIFEST="$(mktemp)"
DELIVERY_DIR=""
DELIVERY_GEN=""
if [ "$DELIVERY_MODE" = partitioned ]; then
  DELIVERY_DIR="${KILN_DELIVERY_DIR:-${PROJECT_DIR}/delivery}"
  DELIVERY_GEN="$(python3 "${ENGINE_DIR}/manifest.py" current-generation --delivery-dir "$DELIVERY_DIR")"
fi

python3 - "$ENGINE_DIR" "$MANIFEST_REQ" "$SRC_ABS" "$APP_NAME" "$VERSION" "$PROFILE" "$DELIVERY_MODE" "$CONFIG_ENCRYPT" "$START_CMD" "$PROTECT_GLOBS" "$CONFIG_GLOBS" "$PUBLIC_GLOBS" "$PACK_KEEP" "$EXCLUDE_GLOBS" "$CONFIG_MATERIALIZE" "$DELIVERY_DIR" <<'PYEOF'
import json, sys
engine, out, src_abs, app_name, version, profile, delivery_mode, cfg_enc, start_cmd = sys.argv[1:10]
protect, config, public, keep, exclude, mat, delivery_dir = sys.argv[10:17]
sys.path.insert(0, engine)
from manifest import parse_pack_conf_globs
payload = {
    "src_abs": src_abs,
    "app_name": app_name,
    "version": version,
    "profile": profile,
    "delivery_mode": delivery_mode,
    "config_encrypt": (cfg_enc == "on"),
    "start_cmd": start_cmd,
    "protect_globs": parse_pack_conf_globs(protect, src_abs),
    "config_globs": parse_pack_conf_globs(config, src_abs),
    "public_globs": parse_pack_conf_globs(public, src_abs),
    "pack_keep": parse_pack_conf_globs(keep, src_abs),
    "exclude_globs": parse_pack_conf_globs(exclude, src_abs),
    "config_materialize": parse_pack_conf_globs(mat, src_abs),
    "strict_partition": (delivery_mode == "partitioned"),
    "delivery_dir": delivery_dir or None,
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
PYEOF

python3 "${ENGINE_DIR}/manifest.py" build \
  --input-json "$MANIFEST_REQ" \
  --output "$EXPECTED_MANIFEST"

BUILD_ID="$(date -u +%Y%m%d%H%M%S)-$(( RANDOM % 9000 + 1000 ))-$$"
BUILT_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
IMAGE_TAG="${APP_NAME}:${VERSION}"
CAND_TAG="kiln-cand-${APP_NAME}-${BUILD_ID}"
IID_FILE="$(mktemp)"

echo "== kiln-pack =="
echo "profile       : $PROFILE"
echo "delivery_mode : $DELIVERY_MODE"
echo "verify_strict : $VERIFY_STRICT"
echo "项目目录      : $PROJECT_DIR"
echo "源码目录      : $SRC_ABS"
echo "目标标签      : $IMAGE_TAG"
echo "候选标签      : $CAND_TAG"
echo "build_id      : $BUILD_ID"
echo "runtime 底座  : $RUNTIME_BASE"
echo "builder 底座  : $BUILDER_BASE"
[ "$PROFILE" = train ] && echo "launcher      : $LAUNCHER (nproc=$NPROC_PER_NODE)"
echo "配置加密      : $CONFIG_ENCRYPT"
if [[ -n "$CONFIG_MATERIALIZE" ]]; then
  echo "  [WARN] 开了 CONFIG_MATERIALIZE：运行期间这些配置的明文在 /dev/shm，能进容器的人可以直接读到: ${CONFIG_MATERIALIZE}" >&2
fi
echo

if [[ "$PROFILE" == serve && -n "$CONFIG_MATERIALIZE" ]]; then
  echo "!! PROFILE=serve 暂不支持 CONFIG_MATERIALIZE（启动脚本未实现物化），请移除该配置或改用内存读取 kiln_config。" >&2
  exit 2
fi

BUILD_CTX="$(mktemp -d)"
RENDERED_DOCKERFILE="$(mktemp)"

echo "-- 1/3 复制构建上下文（由 manifest.py expected 清单驱动，排除敏感/越界/明文配置/EXCLUDE_GLOBS）"
# 保留打包机上的私有 expected 清单副本（含完整源快照与 SHA-256），不进入客户侧交付物。
KEEP_ARGS=()
CONFIG_EXCLUDES=()
CONFIG_FILES=()
EXCLUDED_ARGS=()
PROTECTED_SO_EXCLUDES=()
while IFS= read -r rel; do
  [ -n "$rel" ] && KEEP_ARGS+=("--include=/${rel}")
done < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("\n".join(d["pack_keep"]))' "$EXPECTED_MANIFEST")

while IFS= read -r rel; do
  [ -n "$rel" ] || continue
  CONFIG_FILES+=("$rel")
  CONFIG_EXCLUDES+=("--exclude=/${rel}")
done < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("\n".join(d["policy"]))' "$EXPECTED_MANIFEST")

while IFS= read -r rel; do
  [ -n "$rel" ] && EXCLUDED_ARGS+=("--exclude=/${rel}")
done < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("\n".join(d.get("excluded_explicit", [])))' "$EXPECTED_MANIFEST")

while IFS= read -r rel; do
  [ -n "$rel" ] || continue
  base="${rel%.py}"
  PROTECTED_SO_EXCLUDES+=("--exclude=/${base}.so" "--exclude=/${base}.*.so")
done < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("\n".join(d.get("protected", [])))' "$EXPECTED_MANIFEST")

# 单镜像模式提示未被 PROTECT_GLOBS 命中的 .py 文件（避免新增模块静默明文发出）
if [ "$DELIVERY_MODE" = monolithic ]; then
  UNPROT_PY="$(python3 - "$EXPECTED_MANIFEST" <<'PYEOF'
import json, sys
exp = json.load(open(sys.argv[1], encoding="utf-8"))
pub = exp.get("public", [])
unprot = [p for p in pub if p.endswith(".py") and p.rsplit("/", 1)[-1] not in ("__init__.py", "__main__.py")]
print("\n".join(unprot[:20]))
PYEOF
)"
  if [ -n "$UNPROT_PY" ]; then
    echo "  [WARN] 单镜像模式以下 .py 未匹配 PROTECT_GLOBS，将以明文进入镜像:" >&2
    printf '%s\n' "$UNPROT_PY" | sed 's/^/    /' >&2
  fi
fi

PUBLISH_EXCLUDES=()
while IFS= read -r rel; do
  [ -n "$rel" ] && PUBLISH_EXCLUDES+=("--exclude=/${rel}" "--exclude=/${rel}/***")
done < <(python3 - "$ENGINE_DIR" "$SRC_ABS" "$DELIVERY_DIR" <<'PYEOF'
import os, sys
engine, src_abs, delivery_dir = sys.argv[1:4]
sys.path.insert(0, engine)
from manifest import is_managed_publish_entry
src_abs = os.path.abspath(src_abs)
targets = [("", "delivery")]
if delivery_dir:
    d_norm = os.path.normpath(os.path.abspath(delivery_dir))
    if d_norm.startswith(src_abs + os.sep):
        d_rel = os.path.relpath(d_norm, src_abs).replace(os.sep, "/")
        if "/" in d_rel:
            targets.append(d_rel.rsplit("/", 1))
        else:
            targets.append(("", d_rel))
seen = set()
for rel_dir, d_name in targets:
    cur = os.path.join(src_abs, rel_dir) if rel_dir else src_abs
    if not os.path.isdir(cur):
        continue
    if d_name:
        r = f"{rel_dir}/{d_name}" if rel_dir else d_name
        if r not in seen:
            seen.add(r)
            print(r)
    for name in os.listdir(cur):
        full = os.path.join(cur, name)
        if is_managed_publish_entry(full, name, delivery_name=d_name):
            r = f"{rel_dir}/{name}" if rel_dir else name
            if r not in seen:
                seen.add(r)
                print(r)
PYEOF
)

rsync -a \
  ${KEEP_ARGS[@]+"${KEEP_ARGS[@]}"} \
  "${KILN_SENSITIVE_RSYNC_ARGS[@]}" \
  --exclude='/.git' \
  --exclude='/.git/***' \
  --exclude='/delivery' \
  --exclude='/delivery/***' \
  --exclude='/evidence' \
  --exclude='/evidence/***' \
  --exclude='/experiments' \
  --exclude='/experiments/***' \
  --exclude='__pycache__/***' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='/pack.conf' \
  ${PUBLISH_EXCLUDES[@]+"${PUBLISH_EXCLUDES[@]}"} \
  ${EXCLUDED_ARGS[@]+"${EXCLUDED_ARGS[@]}"} \
  ${PROTECTED_SO_EXCLUDES[@]+"${PROTECTED_SO_EXCLUDES[@]}"} \
  ${CONFIG_EXCLUDES[@]+"${CONFIG_EXCLUDES[@]}"} \
  "${SRC_ABS}/" "${BUILD_CTX}/"

mkdir -p "${BUILD_CTX}/.kiln"
# 仅写入受保护目标列表 JSON 给 compile_protect.py（不含 src_snapshot 摘要，避免内部清单外泄）
python3 - "$EXPECTED_MANIFEST" "${BUILD_CTX}/.kiln/protected-targets.json" <<'PYEOF'
import json, sys
exp = json.load(open(sys.argv[1], encoding="utf-8"))
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({"protected": exp["protected"]}, f, ensure_ascii=False, indent=2)
PYEOF

if [ "$CONFIG_ENCRYPT" = on ]; then
  for f in "${CONFIG_FILES[@]}"; do
    if [ -e "${BUILD_CTX}/${f}" ]; then
      echo "!! 配置明文混进了构建上下文，中止: ${f}" >&2
      exit 1
    fi
  done
  UNENCRYPTED="$(cd "$BUILD_CTX" && find . -type f \( -name '*.yaml' -o -name '*.yml' -o -name '*.json' \) ! -path './.kiln/*' | sed 's|^\./||')"
  if [ -n "$UNENCRYPTED" ]; then
    echo "  [WARN] 这些配置不在 CONFIG_GLOBS 里，会以明文进镜像:" >&2
    printf '%s\n' "$UNENCRYPTED" | sed 's/^/    /' >&2
  fi
  if [ "$DELIVERY_MODE" = partitioned ]; then
    echo "   分区模式：策略明文留在构建侧，稍后封装进 policy.kpkg"
  else
    # 优先在打包机本地加密，避免为一次性工具镜像联网安装 cryptography。
    if python3 -c "import cryptography" >/dev/null 2>&1; then
      echo "   加密配置（打包机本地，密钥不进 docker build）"
      python3 "${ENGINE_DIR}/encrypt_config.py" "$SRC_ABS" "$BUILD_CTX" "${CONFIG_FILES[@]}"
    else
      CONFIG_TOOL_TAG="kiln-config-tool:${BUILD_ID}"
      CONFIG_TOOL_IID="$(mktemp)"
      echo "   加密配置（断网的一次性容器；底座须预装 cryptography）"
      if ! printf 'FROM %s\nRUN python -c "import cryptography"\n' "$BUILDER_BASE" \
        | docker build -q --network none --iidfile "$CONFIG_TOOL_IID" -t "$CONFIG_TOOL_TAG" - >/dev/null; then
        if [ "${KILN_ALLOW_ONLINE_TOOLS:-0}" = "1" ]; then
          echo "  [WARN] BUILDER_BASE 未预装 cryptography，已按 KILN_ALLOW_ONLINE_TOOLS=1 联网安装。" >&2
          printf 'FROM %s\nRUN pip install --no-cache-dir cryptography\n' "$BUILDER_BASE" \
            | docker build -q --iidfile "$CONFIG_TOOL_IID" -t "$CONFIG_TOOL_TAG" - >/dev/null
        else
          rm -f "$CONFIG_TOOL_IID"
          echo "!! BUILDER_BASE 未预装 cryptography，且默认离线构建禁止自动联网 pip install。请在 BUILDER_BASE/打包机预装 cryptography，或显式设置 KILN_ALLOW_ONLINE_TOOLS=1。" >&2
          exit 2
        fi
      fi
      CONFIG_TOOL_ID="$(cat "$CONFIG_TOOL_IID")"
      rm -f "$CONFIG_TOOL_IID"
      docker run --rm --network none \
        --user "$(id -u):$(id -g)" \
        -e KILN_CONFIG_KEY \
        -e PYTHONDONTWRITEBYTECODE=1 \
        -v "${SRC_ABS}:/kiln/in:ro" \
        -v "${BUILD_CTX}:/kiln/out" \
        -v "${ENGINE_DIR}:/kiln/tool:ro" \
        "$CONFIG_TOOL_ID" \
        python /kiln/tool/encrypt_config.py /kiln/in /kiln/out "${CONFIG_FILES[@]}"
    fi
    printf '%s\n' "${CONFIG_FILES[@]}" > "${BUILD_CTX}/.kiln/config.list"
  fi
fi

# serve 和 train 均放入 kiln_config.py，统一配置读取路径。
mkdir -p "${BUILD_CTX}/.kiln/lib"
cp "${ENGINE_DIR}/kiln_config.py" "${BUILD_CTX}/.kiln/lib/kiln_config.py"

if [ "$PROFILE" = train ]; then
  : > "${BUILD_CTX}/.kiln/pip-requirements.txt"
  REQ_FILE="${BUILD_CTX}/${PIP_REQUIREMENTS}"
  if [[ -n "$PIP_REQUIREMENTS" && -f "$REQ_FILE" ]] \
    && ! grep -qE '^[[:space:]]*(-r|-c|-e|-f|--requirement|--constraint|--editable|--find-links|\.|/|file:)|@[[:space:]]*file:' "$REQ_FILE"; then
    cp "$REQ_FILE" "${BUILD_CTX}/.kiln/pip-requirements.txt"
  fi
fi

cp "${ENGINE_DIR}/compile_protect.py" "${BUILD_CTX}/.kiln/compile_protect.py"
cp "${ENGINE_DIR}/kiln_init.py" "${BUILD_CTX}/.kiln/kiln_init.py"
cp "${ENGINE_DIR}/runtime_env.sh" "${BUILD_CTX}/.kiln/runtime_env.sh"
cp "${PROFILE_DIR}/launch.sh" "${BUILD_CTX}/.kiln/launch.sh"
if [ -f "${PROFILE_DIR}/healthcheck.sh" ]; then
  cp "${PROFILE_DIR}/healthcheck.sh" "${BUILD_CTX}/.kiln/healthcheck.sh"
fi
printf '%s\n' "$START_CMD" > "${BUILD_CTX}/.kiln/start_cmd.sh"
printf '%s\n' "$HEALTHCHECK_CMD" > "${BUILD_CTX}/.kiln/health_cmd.sh"

set -f
printf '%s\n' ${REQUIRED_ENV:-} > "${BUILD_CTX}/.kiln/required_env.list"
set +f
if [ "$CONFIG_ENCRYPT" = on ] && [ "$DELIVERY_MODE" != partitioned ]; then
  echo KILN_CONFIG_KEY >> "${BUILD_CTX}/.kiln/required_env.list"
fi

sh_quote() {
  local value="$1"
  printf "'%s'" "$(printf '%s' "$value" | sed "s/'/'\\\\''/g")"
}
{
  printf 'PROFILE=%s\n' "$(sh_quote "$PROFILE")"
  printf 'DELIVERY_MODE=%s\n' "$(sh_quote "$DELIVERY_MODE")"
  printf 'LAUNCHER=%s\n' "$(sh_quote "$LAUNCHER")"
  printf 'NPROC_PER_NODE=%s\n' "$(sh_quote "$NPROC_PER_NODE")"
  printf 'TORCHRUN_ARGS=%s\n' "$(sh_quote "$TORCHRUN_ARGS")"
  printf 'DEEPSPEED_ARGS=%s\n' "$(sh_quote "$DEEPSPEED_ARGS")"
  printf 'ACCELERATE_ARGS=%s\n' "$(sh_quote "$ACCELERATE_ARGS")"
  printf 'OUTPUT_DIR=%s\n' "$(sh_quote "$OUTPUT_DIR")"
  printf 'CONFIG_ENCRYPT=%s\n' "$(sh_quote "$CONFIG_ENCRYPT")"
  printf 'CONFIG_MATERIALIZE=%s\n' "$(sh_quote "$CONFIG_MATERIALIZE")"
} > "${BUILD_CTX}/.kiln/profile.conf"
chmod +x "${BUILD_CTX}/.kiln/"*.sh

if [ "$DELIVERY_MODE" = partitioned ]; then
  echo "-- 2/3 分区构建 Runtime / Core / Policy"
  for req in KILN_SIGNING_KEY KILN_TRUSTED_PUBKEY; do
    if [ -z "${!req:-}" ] || [ ! -f "${!req}" ]; then
      echo "!! 分区模式必须设置 ${req} 为密钥文件路径。" >&2
      exit 2
    fi
  done
  KEY_TMP="$(mktemp -d)"
  CORE_KEY_FILE="${KILN_CORE_KEY_FILE:-}"
  POLICY_KEY_FILE="${KILN_POLICY_KEY_FILE:-}"
  if [ -z "$CORE_KEY_FILE" ]; then
    if [ -z "$(printenv KILN_CORE_KEY 2>/dev/null)" ]; then
      echo "!! 分区模式必须提供 KILN_CORE_KEY_FILE 或 KILN_CORE_KEY。" >&2
      exit 2
    fi
    CORE_KEY_FILE="${KEY_TMP}/core.key"
    printf '%s\n' "$KILN_CORE_KEY" > "$CORE_KEY_FILE"
    chmod 600 "$CORE_KEY_FILE"
  fi
  if [ "$CONFIG_ENCRYPT" = on ] && [ -z "$POLICY_KEY_FILE" ]; then
    POLICY_KEY_FILE="${KEY_TMP}/policy.key"
    printf '%s\n' "$KILN_POLICY_KEY" > "$POLICY_KEY_FILE"
    chmod 600 "$POLICY_KEY_FILE"
  fi
  DELIVERY_DIR="${KILN_DELIVERY_DIR:-${PROJECT_DIR}/delivery}"
  DELIVERY_TMP="$(mktemp -d "${TMPDIR:-/tmp}/kiln-delivery-XXXXXX")"
  EVIDENCE_OUT="$(mktemp)"
  EXTRA_JSON="$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' ${EXTRA_BUILD_ARGS[@]+"${EXTRA_BUILD_ARGS[@]}"})"
  PART_ARGS=(
    --expected "$EXPECTED_MANIFEST"
    --src-abs "$SRC_ABS"
    --compile-ctx "$BUILD_CTX"
    --profile-dir "$PROFILE_DIR"
    --profile "$PROFILE"
    --delivery-tmp "$DELIVERY_TMP"
    --evidence-out "$EVIDENCE_OUT"
    --app-name "$APP_NAME"
    --version "$VERSION"
    --build-id "$BUILD_ID"
    --built-at "$BUILT_AT"
    --builder-base "$BUILDER_BASE"
    --runtime-base "$RUNTIME_BASE"
    --pip-requirements "$PIP_REQUIREMENTS"
    --pip-install-args="$PIP_INSTALL_ARGS"
    --runtime-uid "$RUNTIME_UID"
    --runtime-gid "$RUNTIME_GID"
    --expose-port "$EXPOSE_PORT"
    --health-start-period "$HEALTH_START_PERIOD"
    --output-dir "$OUTPUT_DIR"
    --cand-tag "$CAND_TAG"
    --signing-key "$KILN_SIGNING_KEY"
    --trusted-pubkey "$KILN_TRUSTED_PUBKEY"
    --core-key-file "$CORE_KEY_FILE"
    --extra-build-args "$EXTRA_JSON"
  )
  if [ -n "$POLICY_KEY_FILE" ]; then
    PART_ARGS+=(--policy-key-file "$POLICY_KEY_FILE")
  fi
  if [ "$VERIFY_STRICT" = on ]; then
    PART_ARGS+=(--strict)
  fi
  if ! python3 "${ENGINE_DIR}/pack_partitioned.py" "${PART_ARGS[@]}"; then
    rm -rf "$DELIVERY_TMP" "$KEY_TMP"
    echo "!! 分区构建失败" >&2
    exit 1
  fi
  echo
  echo "-- 3/3 验收分区交付候选"
  VERIFY_CONF_JSON="$(python3 - "$APP_NAME" "$VERSION" "$PROFILE" "$DELIVERY_MODE" "$VERIFY_STRICT" "$EXPOSE_PORT" "${VERIFY_HOST_PORT:-}" "${VERIFY_TIMEOUT:-}" "${VERIFY_STOP_TIMEOUT:-}" "${HEALTHCHECK_CMD:-}" "${VERIFY_CMD:-}" "${VERIFY_START_CMD:-}" "${VERIFY_ENV:-}" "${VERIFY_DOCKER_ARGS:-}" "${VERIFY_LOG_CONTAINS:-}" "${VERIFY_LOSS:-}" "${LOSS_TAG:-}" "${CKPT_GLOB:-}" "$OUTPUT_DIR" "$CONFIG_ENCRYPT" "${SECRET_MARKER:-}" "${CONFIG_MARKER:-}" "${ORIGIN_MARKERS:-}" "${PACK_KEEP:-}" "$LAUNCHER" "$RUNTIME_UID" "$RUNTIME_GID" <<'PYEOF'
import json, sys
keys = [
    "APP_NAME","VERSION","PROFILE","DELIVERY_MODE","VERIFY_STRICT","EXPOSE_PORT",
    "VERIFY_HOST_PORT","VERIFY_TIMEOUT","VERIFY_STOP_TIMEOUT","HEALTHCHECK_CMD",
    "VERIFY_CMD","VERIFY_START_CMD","VERIFY_ENV","VERIFY_DOCKER_ARGS",
    "VERIFY_LOG_CONTAINS","VERIFY_LOSS","LOSS_TAG","CKPT_GLOB","OUTPUT_DIR",
    "CONFIG_ENCRYPT","SECRET_MARKER","CONFIG_MARKER","ORIGIN_MARKERS","PACK_KEEP",
    "LAUNCHER","RUNTIME_UID","RUNTIME_GID",
]
print(json.dumps(dict(zip(keys, sys.argv[1:]))))
PYEOF
)"

  VERIFY_RC=0
  KILN_PACK_CONF_JSON="$VERIFY_CONF_JSON" \
  KILN_EXPECTED_MANIFEST="$EXPECTED_MANIFEST" \
  KILN_TRUSTED_PUBKEY="$KILN_TRUSTED_PUBKEY" \
  KILN_CORE_KEY_FILE="$CORE_KEY_FILE" \
  KILN_POLICY_KEY_FILE="$POLICY_KEY_FILE" \
  KILN_VERIFY_STRICT="$VERIFY_STRICT" \
  bash "${ENGINE_DIR}/verify_partitioned.sh" "$PROJECT_DIR" "$DELIVERY_TMP" || VERIFY_RC=$?
  if [ "$VERIFY_RC" -eq 0 ]; then
    python3 "${ENGINE_DIR}/manifest.py" commit-delivery \
      --candidate "$DELIVERY_TMP" \
      --delivery-dir "$DELIVERY_DIR" \
      --src-abs "$SRC_ABS" \
      --project-root "$PROJECT_DIR" \
      --expected-generation "$DELIVERY_GEN" || VERIFY_RC=$?
    if [ "$VERIFY_RC" -eq 0 ]; then
      echo "== 完成 =="
      echo "交付目录: $DELIVERY_DIR"
      echo "runtime image: $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image_id"])' "$DELIVERY_DIR/manifest.json")"
    fi
  else
    echo "== 分区构建成功，但验收未通过；未覆盖正式交付目录 ${DELIVERY_DIR} ==" >&2
  fi
  rm -rf "$DELIVERY_TMP" "$KEY_TMP" "$EVIDENCE_OUT"
  docker image rm -f "$CAND_TAG" >/dev/null 2>&1 || true
  CAND_TAG=""
  exit "$VERIFY_RC"
fi

echo "-- 2/3 docker build（候选标签 + --iidfile 固定不可变 Image ID）"
BUILD_ARGS=(
  --build-arg BUILDER_BASE="$BUILDER_BASE"
  --build-arg RUNTIME_BASE="$RUNTIME_BASE"
  --build-arg PIP_REQUIREMENTS="$PIP_REQUIREMENTS"
  --build-arg PIP_INSTALL_ARGS="$PIP_INSTALL_ARGS"
  --build-arg KILN_APP="$APP_NAME"
  --build-arg KILN_VERSION="$VERSION"
  --build-arg KILN_BUILD_ID="$BUILD_ID"
  --build-arg KILN_BUILT_AT="$BUILT_AT"
  --build-arg KILN_UID="$RUNTIME_UID"
  --build-arg KILN_GID="$RUNTIME_GID"
  --build-arg CONFIG_ENCRYPT="$CONFIG_ENCRYPT"
)
if [ "$PROFILE" = train ]; then
  BUILD_ARGS+=(--build-arg KILN_OUTPUT_DIR="$OUTPUT_DIR")
else
  BUILD_ARGS+=(--build-arg EXPOSE_PORT="$EXPOSE_PORT")
fi
if [ "$VERIFY_STRICT" = on ]; then
  BUILD_ARGS+=(--build-arg KILN_STRICT=1)
fi

sed "s/--start-period=[0-9a-z]*/--start-period=${HEALTH_START_PERIOD}/" "${PROFILE_DIR}/Dockerfile" > "$RENDERED_DOCKERFILE"

docker build \
  --iidfile "$IID_FILE" \
  "${BUILD_ARGS[@]}" \
  -f "$RENDERED_DOCKERFILE" \
  -t "$CAND_TAG" \
  ${EXTRA_BUILD_ARGS[@]+"${EXTRA_BUILD_ARGS[@]}"} \
  "$BUILD_CTX"

CAND_ID="$(cat "$IID_FILE")"
if [[ -z "$CAND_ID" ]]; then
  echo "!! 未获取到候选镜像 ID，中止" >&2
  exit 1
fi

echo
echo "-- 3/3 验收固定候选 Image ID: ${CAND_ID}"
VERIFY_CONF_JSON="$(python3 - "$APP_NAME" "$VERSION" "$PROFILE" "$DELIVERY_MODE" "$VERIFY_STRICT" "$EXPOSE_PORT" "${VERIFY_HOST_PORT:-}" "${VERIFY_TIMEOUT:-}" "${VERIFY_STOP_TIMEOUT:-}" "${HEALTHCHECK_CMD:-}" "${VERIFY_CMD:-}" "${VERIFY_START_CMD:-}" "${VERIFY_ENV:-}" "${VERIFY_DOCKER_ARGS:-}" "${VERIFY_LOG_CONTAINS:-}" "${VERIFY_LOSS:-}" "${LOSS_TAG:-}" "${CKPT_GLOB:-}" "$OUTPUT_DIR" "$CONFIG_ENCRYPT" "${SECRET_MARKER:-}" "${CONFIG_MARKER:-}" "${ORIGIN_MARKERS:-}" "${PACK_KEEP:-}" "$LAUNCHER" "$RUNTIME_UID" "$RUNTIME_GID" <<'PYEOF'
import json, sys
keys = [
    "APP_NAME","VERSION","PROFILE","DELIVERY_MODE","VERIFY_STRICT","EXPOSE_PORT",
    "VERIFY_HOST_PORT","VERIFY_TIMEOUT","VERIFY_STOP_TIMEOUT","HEALTHCHECK_CMD",
    "VERIFY_CMD","VERIFY_START_CMD","VERIFY_ENV","VERIFY_DOCKER_ARGS",
    "VERIFY_LOG_CONTAINS","VERIFY_LOSS","LOSS_TAG","CKPT_GLOB","OUTPUT_DIR",
    "CONFIG_ENCRYPT","SECRET_MARKER","CONFIG_MARKER","ORIGIN_MARKERS","PACK_KEEP",
    "LAUNCHER","RUNTIME_UID","RUNTIME_GID",
]
print(json.dumps(dict(zip(keys, sys.argv[1:]))))
PYEOF
)"
VERIFY_RC=0
KILN_PACK_CONF_JSON="$VERIFY_CONF_JSON" \
KILN_EXPECTED_MANIFEST="$EXPECTED_MANIFEST" \
KILN_VERIFY_IMAGE_ID="$CAND_ID" \
KILN_VERIFY_STRICT="$VERIFY_STRICT" \
bash "${PROFILE_DIR}/verify.sh" "$PROJECT_DIR" || VERIFY_RC=$?

echo
if [ "$VERIFY_RC" -eq 0 ]; then
  docker tag "$CAND_ID" "$IMAGE_TAG"
  docker image rm -f "$CAND_TAG" >/dev/null 2>&1 || true
  CAND_TAG=""
  echo "== 完成 =="
  echo "镜像: $IMAGE_TAG ($CAND_ID)"
  echo "build_id: $BUILD_ID"
else
  echo "== 构建成功，但验收未通过；未覆盖正式标签 ${IMAGE_TAG} ==" >&2
fi
exit "$VERIFY_RC"
