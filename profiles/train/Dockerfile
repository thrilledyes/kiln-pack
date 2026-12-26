# SPDX-License-Identifier: Apache-2.0
# 训练作业版两阶段打包 Dockerfile（由 pack.sh 在 PROFILE=train 时调用）。
# 刻意不写 `# syntax=docker/dockerfile:1`：避免离线网络下外拉 frontend。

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
COPY .kiln/pip-requirements.txt /tmp/kiln-requirements.txt
RUN set -eux; \
    if [ -s /tmp/kiln-requirements.txt ]; then \
      pip install --no-cache-dir ${PIP_INSTALL_ARGS} -r /tmp/kiln-requirements.txt; \
    fi; \
    rm -f /tmp/kiln-requirements.txt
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
RUN rm -f /src/.kiln/compile_protect.py /src/.kiln/protected-targets.json /src/.kiln/pip-requirements.txt

# ---------- runtime ----------
FROM ${RUNTIME_BASE} AS runtime
LABEL kiln.runtime.begin="1"
USER root
ARG CONFIG_ENCRYPT=off
ARG PIP_INSTALL_ARGS=""
COPY .kiln/pip-requirements.txt /tmp/kiln-requirements.txt
RUN set -eux; \
    if [ -s /tmp/kiln-requirements.txt ]; then \
      pip install --no-cache-dir ${PIP_INSTALL_ARGS} -r /tmp/kiln-requirements.txt; \
    fi; \
    rm -f /tmp/kiln-requirements.txt
RUN set -eux; \
    if [ "${CONFIG_ENCRYPT}" = "on" ]; then \
      python -c "import cryptography" 2>/dev/null || pip install --no-cache-dir cryptography; \
    fi
ARG KILN_APP=app
ARG KILN_VERSION=dev
ARG KILN_BUILD_ID=unknown
ARG KILN_BUILT_AT=unknown
ARG PIP_REQUIREMENTS=""
ARG KILN_OUTPUT_DIR=/workspace/output
ARG KILN_UID=10001
ARG KILN_GID=10001
ENV PYTHONPATH=/app/.kiln/lib${PYTHONPATH:+:${PYTHONPATH}}
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    KILN_APP=${KILN_APP} \
    KILN_VERSION=${KILN_VERSION} \
    KILN_BUILD_ID=${KILN_BUILD_ID} \
    KILN_BUILT_AT=${KILN_BUILT_AT} \
    KILN_OUTPUT_DIR=${KILN_OUTPUT_DIR} \
    HOME=/home/appuser \
    HF_HOME=/home/appuser/.cache/huggingface \
    TORCH_EXTENSIONS_DIR=/home/appuser/.cache/torch_extensions \
    TRITON_CACHE_DIR=/home/appuser/.cache/triton
WORKDIR /app
COPY --from=builder /src /app
RUN find /app -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true; \
    find /app -name '*.pyc' -delete 2>/dev/null || true
RUN set -eux; \
    if [ -n "${PIP_REQUIREMENTS}" ] && [ -f "/app/${PIP_REQUIREMENTS}" ]; then \
      pip install --no-cache-dir ${PIP_INSTALL_ARGS} -r "/app/${PIP_REQUIREMENTS}"; \
    fi
# 代码 /app 只读（a-w）；产物与框架缓存归 appuser 可写。
RUN groupadd -o -g "${KILN_GID}" appuser \
 && useradd -o -u "${KILN_UID}" -g "${KILN_GID}" -m -d /home/appuser -s /usr/sbin/nologin appuser \
 && chmod -R u+rX,go+rX,a-w /app \
 && mkdir -p "${KILN_OUTPUT_DIR}" "${HF_HOME}" "${TORCH_EXTENSIONS_DIR}" "${TRITON_CACHE_DIR}" \
 && chown -R appuser:appuser "${KILN_OUTPUT_DIR}" /home/appuser
USER appuser
VOLUME ["${KILN_OUTPUT_DIR}"]
LABEL kiln.app="${KILN_APP}" \
      kiln.version="${KILN_VERSION}" \
      kiln.build_id="${KILN_BUILD_ID}" \
      kiln.built_at="${KILN_BUILT_AT}" \
      kiln.profile="train"
ENTRYPOINT ["/bin/sh", "/app/.kiln/launch.sh"]
