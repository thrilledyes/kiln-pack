# SPDX-License-Identifier: Apache-2.0
# 通用两阶段打包 Dockerfile（由 pack.sh 调用，一般不用手改）。
# 刻意不写 `# syntax=docker/dockerfile:1`：避免离线网络下外拉 frontend。
#   builder  阶段：装编译器 + Cython，按显式清单 .kiln/protected-targets.json 编译成 .so，删明文。
#   runtime  阶段：干净底座，只拷贝“已去源码”的应用目录 + 装运行期依赖。

ARG BUILDER_BASE=python:3.11-slim-bookworm
ARG RUNTIME_BASE=python:3.11-slim-bookworm

# ---------- builder ----------
FROM ${BUILDER_BASE} AS builder
ARG PIP_REQUIREMENTS=""
ARG PIP_INSTALL_ARGS=""
ARG KILN_STRICT=0
USER root
RUN set -eux; \
    if ! command -v gcc >/dev/null 2>&1 \
       || ! python -c "import os,sys,sysconfig; sys.exit(0 if os.path.exists(os.path.join(sysconfig.get_path('include'),'Python.h')) else 1)"; then \
      if command -v apt-get >/dev/null 2>&1; then \
        apt-get update; \
        apt-get install -y --no-install-recommends gcc g++ binutils python3-dev; \
        rm -rf /var/lib/apt/lists/*; \
      else \
        echo "!! 缺少 gcc 或 Python.h，且当前发行版无 apt-get，请使用预装编译器的 BUILDER_BASE。" >&2; \
        exit 1; \
      fi; \
    fi
RUN python -c "import Cython" 2>/dev/null || pip install --no-cache-dir Cython
WORKDIR /src
COPY . /src
RUN rm -rf /src/.git /src/.gitignore && find /src -name '__pycache__' -type d -prune -exec rm -rf {} + || true
RUN set -eux; \
    if [ -n "${PIP_REQUIREMENTS}" ] && [ -f "/src/${PIP_REQUIREMENTS}" ]; then \
      pip install --no-cache-dir ${PIP_INSTALL_ARGS} -r "/src/${PIP_REQUIREMENTS}"; \
    fi
ENV PYTHONPATH=/src/.kiln/lib${PYTHONPATH:+:${PYTHONPATH}}
RUN set -eux; \
    STRICT_FLAG=""; \
    if [ "${KILN_STRICT}" = "1" ]; then STRICT_FLAG="--strict"; fi; \
    python /src/.kiln/compile_protect.py /src --files-json /src/.kiln/protected-targets.json ${STRICT_FLAG}
RUN rm -f /src/.kiln/compile_protect.py /src/.kiln/protected-targets.json

# ---------- runtime ----------
FROM ${RUNTIME_BASE} AS runtime
LABEL kiln.runtime.begin="1"
USER root
ARG CONFIG_ENCRYPT=off
ARG PIP_INSTALL_ARGS=""
RUN set -eux; \
    if [ "${CONFIG_ENCRYPT}" = "on" ]; then \
      python -c "import cryptography" 2>/dev/null || pip install --no-cache-dir cryptography; \
    fi
ARG KILN_APP=app
ARG KILN_VERSION=dev
ARG KILN_BUILD_ID=unknown
ARG KILN_BUILT_AT=unknown
ARG PIP_REQUIREMENTS=""
ARG EXPOSE_PORT=8000
ARG KILN_UID=10001
ARG KILN_GID=10001
ENV PYTHONPATH=/app/.kiln/lib${PYTHONPATH:+:${PYTHONPATH}}
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    KILN_APP=${KILN_APP} \
    KILN_VERSION=${KILN_VERSION} \
    KILN_BUILD_ID=${KILN_BUILD_ID} \
    KILN_BUILT_AT=${KILN_BUILT_AT} \
    HOME=/home/appuser
WORKDIR /app
COPY --from=builder /src /app
RUN find /app -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true; \
    find /app -name '*.pyc' -delete 2>/dev/null || true
RUN set -eux; \
    if [ -n "${PIP_REQUIREMENTS}" ] && [ -f "/app/${PIP_REQUIREMENTS}" ]; then \
      pip install --no-cache-dir ${PIP_INSTALL_ARGS} -r "/app/${PIP_REQUIREMENTS}"; \
    fi
# 非 root 只读运行 /app（0555/0444 去除写位，避免 a+rX 保留已有写位）。
RUN groupadd -o -g "${KILN_GID}" appuser \
 && useradd -o -u "${KILN_UID}" -g "${KILN_GID}" -m -d /home/appuser -s /usr/sbin/nologin appuser \
 && chmod -R u+rX,go+rX,a-w /app \
 && chown -R appuser:appuser /home/appuser
USER appuser
LABEL kiln.app="${KILN_APP}" \
      kiln.version="${KILN_VERSION}" \
      kiln.build_id="${KILN_BUILD_ID}" \
      kiln.built_at="${KILN_BUILT_AT}"
EXPOSE ${EXPOSE_PORT}
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["/bin/sh", "/app/.kiln/healthcheck.sh"]
ENTRYPOINT ["/bin/sh", "/app/.kiln/launch.sh"]
