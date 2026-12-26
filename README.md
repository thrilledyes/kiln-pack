# kiln-pack

通用 **Docker 二进制与分区加密打包器**，面向「交付到客户或外部环境、不暴露自研核心源码与配置，且推理/训练热路径零新增开销」的生产场景。

## 一、功能

架构由两个正交开关决定，通常换项目只需编写一份新的 `pack.conf`，无需修改 `engine/` 与 `profiles/`：

| 维度 | 取值 | 说明 |
|---|---|---|
| **业务形态（`PROFILE`）** | `serve`（默认） | 常驻推理服务：非 root 只读代码目录、健康检查、接口探针验收、优雅停机 |
| | `train` | 训练作业：支持 `single` / `torchrun` / `deepspeed` / `accelerate`，冒烟训练验收（产物目录、checkpoint、loss 趋势、`VERIFY_LOG_CONTAINS`、停止信号） |
| **交付形态（`DELIVERY_MODE`）** | `monolithic`（默认） | 单镜像交付：编译后的 `.so`、公开入口与可选 `.enc` 加密配置打包进同一镜像 |
| | `partitioned` | 分区交付：拆分为 `runtime.tar`、`core.kpkg`、`policy.kpkg`（可选）、`manifest.json` 四件套 |

### 仓库布局

```text
engine/
  pack.sh                 主入口：读取 pack.conf，构建候选产物并执行统一验收
  manifest.py             文件选择、递归 glob（PROTECT_GLOBS）、路径越界/符号链接与三分区归属校验
  compile_protect.py      Cython 编译 .py -> .so，strip 符号，删除明文与 .c/.pyx 中间产物
  encrypt_config.py       单镜像 train 模式下离线加密配置为 .enc
  kiln_config.py          镜像内配置读取助手：内存解密（可选内存盘物化，仅 train）
  kiln_init.py            容器 PID 1：转发 SIGTERM/SIGINT 并透传退出码
  sensitive.sh            敏感文件与凭据 URL 规则
  partition.py            AES-256-GCM 分区封装/解封、Ed25519 签名校验、仅更新 Policy
  pack_partitioned.py     分区四件套构建与 Dockerfile.runtime.rendered 渲染
  assemble.py             启动前一次性 tmpfs 验签解密装配、平台感知权限策略、按 instance_id 清理
  runtime_spec.py         结构化硬件/运行时参数规范（RuntimeSpec），无 eval、禁危险参数
  kiln_cli.py             分区交付 CLI（keygen / verify / update-policy / assemble / start / stop / gc / cleanup / compat-id）
  verify_lib.py           统一五态验收运行器（serve / train / partitioned）
  verify_partitioned.sh   分区验收薄包装（调用 verify_lib.py run-verify）
  runtime_env.sh          容器启动前可写缓存目录检查

profiles/
  serve/                  Dockerfile、Dockerfile.runtime、launch.sh、healthcheck.sh、verify.sh（薄包装）
  train/                  Dockerfile、Dockerfile.runtime、launch.sh、verify.sh（薄包装）

tests/
  demo-fastapi/           最小 FastAPI 样例（PROFILE=serve）
  demo-train/             最小 CPU PyTorch 训练样例（PROFILE=train，启用 CONFIG_ENCRYPT=on）
  bench_hotpath.py        零热路径开销结构审计脚本
  test_*.py               覆盖 manifest、partition、assemble、runtime_spec、verify_lib、kiln_config 等单测
```

## 二、策略

### 1. 文件分类与构建卫生
- `PROTECT_GLOBS` 支持递归 `**`；`CONFIG_GLOBS` 暂不支持 `**`（会在文件系统展开前明确拒绝）。
- `monolithic` 模式下 `rsync` 生效 `EXCLUDE_GLOBS`，并将 `/.git`、`/delivery`、`/evidence`、`/experiments`、`/pack.conf` 锚定到源码根目录，仅排除受保护模块对应的 `.so`；未命中 `PROTECT_GLOBS` 的 `.py` 明文会打印警告。
- `partitioned` 模式强制每个文件唯一归属 `public` / `protected` / `policy` / `exclude`，重叠或未归属文件直接阻断打包。
- 敏感文件规则默认排除 `.env`、私钥等敏感内容（需显式 `PACK_KEEP` 放行），`docker build` 额外参数走白名单。

### 2. 编译与密码学保护
- **代码编译**：在独立 builder 阶段用 Cython 将受保护 `.py` 编译为带真实 ABI 后缀的 `.so`，执行 `strip`，删除源码与 `.c`/`.pyx`。`__init__.py`、`__main__.py` 和 `START_CMD` 入口模块禁止编译，避免多进程重导入失败。
- **分区加密与签名（`partitioned`）**：
  - `runtime.tar`：仅含运行底座、公共依赖、通用启动器与显式公开入口，不含受保护 `.py`/`.so` 和策略。
  - `core.kpkg` / `policy.kpkg`：使用独立的 **AES-256-GCM** 密钥加密，AAD 绑定角色、应用名、版本（Core 不绑定 version 以支持仅更新策略）与 `compat_id`。
  - `manifest.json`：记录版本、`compat_id`、`image_id`、各分区大小与 SHA-256、`runtime_uid`/`runtime_gid`，由 **Ed25519** 签名。
  - 仅更新策略时，通过 `kiln_cli.py update-policy` 复用完全相同的 `runtime.tar`、`core.kpkg` 与 `compat_id`，仅重加密 `policy.kpkg` 并重签 `manifest.json`。
- **单镜像配置加密（`monolithic` `train`）**：`CONFIG_ENCRYPT="on"` 时离线加密为 `.enc`，明文和密钥不进 `docker build` 上下文与镜像层；运行时通过环境变量 `KILN_CONFIG_KEY` 在内存解密。

### 3. 一次性预启动装配与权限隔离
- `kiln_cli.py start` 仅在容器启动前执行一次验签、挂载检查与解密装配，随后退出。
- Linux 默认要求目标为可执行 `tmpfs`（`/dev/shm`），无 `/dev/shm` 或 `noexec` 时拒绝静默落盘（开发机需显式 `--allow-disk`）。
- 权限策略按平台区分：
  - **macOS**（Docker Desktop）：使用 `"match"`，保持宿主权限流程可用。
  - **Linux**：按 `match`（同 UID）/ `chown_all`（root）/ `group_read`（同 GID，`0o750` 目录与 `0o640` 策略文件）设置最小读取权限；既非同 UID、非 root、也不在目标 GID 组内时直接抛 `PartitionError`，避免容器运行时 `EACCES`。
- 装配目录以只读 `:ro` 挂载进容器 `/app` 与 `/run/kiln-policy`。前台 `start` 通过 `SIGINT`/`SIGTERM` 转发 + `try/finally` 自动清理；后台容器通过 `stop` 或 `gc` 回收已退出/不存在容器的装配目录。

### 4. 统一五态验收与发布晋升
- `serve`、`train`、`partitioned` 均调用 `engine/verify_lib.py run-verify`，统一采用 `PASS` / `FAIL` / `ERROR` / `SKIP` / `UNKNOWN` 五态语义，全部必需项 `PASS` 才放行。
- 核心检查项：
  - 静态清单：无受保护明文、无 `.c/.pyx`、无 `pack.conf`、无 `.git`、无敏感文件；分区模式额外核对 Runtime 无 `.so` 与策略。
  - 镜像层与元数据：流式逐层扫描归档（支持 plain/gzip/zstd，含控制样本防空扫，命中只输出标记名不打印值），同时扫描 `docker image inspect` 与 `docker history --no-trunc`。
  - 运行时：`serve` 校验健康检查、`VERIFY_CMD` 与主动 `SIGTERM` 停止演练（`HEALTH_START_PERIOD` 会渲染进分区 Runtime）；`train` 校验正常退出、非空且无符号链接越界的 checkpoint、`loss` 趋势、`VERIFY_LOG_CONTAINS`、日志/产物泄漏、单镜像 `CONFIG_ENCRYPT=on` 无密钥与随机合法 32 字节错误密钥拒绝、主动 `SIGTERM` 停止演练（`serve`/`train` 主动演练均允许退出码 `143`；2 秒内完成的冒烟作业记非阻塞 `UNKNOWN`）。
- 发布先打候选标签，验收全部通过后才晋升正式标签。

## 三、特色

- **零热路径开销**：无常驻 daemon、sidecar、import hook、懒解密或请求级校验；装配完成后走标准 Python import 与原有调用路径。
- **宿主极简依赖**：仅分区加密/验签使用 `cryptography`，其余编排、清单、验收与 `RuntimeSpec` 均仅依赖 Python 标准库。
- **策略热更不重建镜像**：`update-policy` 复用既有 `runtime.tar` 和 `core.kpkg`，降低分发与回归成本。
- **结构化硬件参数（`RuntimeSpec`）**：统一 `verify` / `start` / `bench` 的 GPU/加速卡参数，禁用 `eval`、`--privileged`、Docker socket 及覆盖受保护挂载路径，并支持 `--dry-run` 脱敏预览。
- **防假通过验收**：缺层、缺 `zstd`、未命中控制样本均返回 `ERROR`，拒绝静默跳过或把超时/残留运行判成通过。

## 四、局限与安全边界

### 安全边界（防什么 / 不防什么）
- **防得住**：交付物离线外泄（无密钥无法读核心 `.so` 或策略）、误打包敏感文件/源码/来源痕迹、密文篡改、跨版本/跨平台混装、角色替换、常见验收假通过。
- **防不住**：拿到合法密钥且能控制宿主机、读取 `/dev/shm` 或检查进程内存/环境变量（`docker inspect`）的运行方；完整合法旧版本重放；`strings` 提取 `.so` 内的硬编码字符串常量或导出符号名（敏感常量必须走 `REQUIRED_ENV` 外置）。

### 工程局限
- **不可编译入口**：`__init__.py`、`__main__.py` 及 `START_CMD` 入口模块需保留明文。
- **`CONFIG_GLOBS` 不支持 `**`**：目前需显式列出目录层级。
- **`CONFIG_MATERIALIZE` 仅限 `train`**：`PROFILE=serve` 传入非空 `CONFIG_MATERIALIZE` 会被 `pack.sh` 直接拒绝。
- **与 `torch.compile` 存在张力**：Cython 编译后的 `.so` 无法被 Dynamo 追踪，会触发 graph-break 退回 eager。
- **平台与构建器限制**：`.so` 绑定架构与 Python 版本，builder 与 runtime 必须一致；builder 目前仅用 `apt-get` 安装编译器（不原生覆盖 `yum`/`dnf` 底座）。
- **Linux 权限前提**：容器默认以非 root UID `10001` 运行；在 Linux 上执行分区 `start` 的宿主用户必须是 `UID=10001`、`root` 或同 `GID` 成员。

### 当前未验证 / 已知问题
- v4.1 及其后续修复（`efdcba7`、`f975f1f`）已通过本地 macOS 单测与云端 Linux Python 单测，**尚未在真实 Linux + Docker + GPU 主机上重跑端到端验收**。
- `tests/acceptance_gpu.sh` 中的 SGLang 0.5.23 在旧驱动 + `cuda-compat` 环境下曾因运行时现场 `nvcc`/`ninja` 编译失败未能跑通真实推理；vLLM、`deepspeed` 真实 GPU、昇腾/CANN 与跨节点训练尚未验证。
- 硬件 B/C 零开销对照尚未执行（`tests/bench_hotpath.py bench-status` 为 `NOT_RUN_NO_HARDWARE`）。

## 五、适用范围

- **适合**：需要将自研推理服务或训练框架逻辑交付给外部集群、私有化客户或合作方，同时要求运行热路径无额外加解密开销、需要防源码与配置离线外泄的团队。
- **不适合**：要求「即使运行方拥有宿主机 root 权限也绝对无法获取模型/算法/配置」的场景——这类需求只能保留在己方受控服务器并通过 API 对外提供服务。

## 六、使用手册

### 1. 单镜像模式（`DELIVERY_MODE=monolithic`）

```bash
# 推理服务样例
bash engine/pack.sh tests/demo-fastapi

# 训练作业样例（启用了 CONFIG_ENCRYPT=on）
export KILN_CONFIG_KEY="$(openssl rand -base64 32)"
bash engine/pack.sh tests/demo-train
```

### 2. 分区模式（`DELIVERY_MODE=partitioned`）

在 `pack.conf` 中设置 `DELIVERY_MODE="partitioned"` 并明确 `PUBLIC_GLOBS` / `PROTECT_GLOBS` / `CONFIG_GLOBS` 后：

```bash
# 1) 生成离线密钥（私钥与对称密钥权限 0600，勿提交至 Git）
python3 engine/kiln_cli.py keygen --out-dir /path/to/keys

# 2) 打包并验收（生成四件套）
export KILN_CORE_KEY_FILE=/path/to/keys/core.key
export KILN_POLICY_KEY_FILE=/path/to/keys/policy.key
export KILN_SIGNING_PRIVKEY=/path/to/keys/manifest_signing_private.pem
export KILN_TRUSTED_PUBKEY=/path/to/keys/manifest_trusted_public.pem
bash engine/pack.sh /path/to/project

# 3) 只读校验交付目录
python3 engine/kiln_cli.py verify /path/to/delivery \
  --trusted-pubkey /path/to/keys/manifest_trusted_public.pem

# 4) 启动预览（不加载镜像、不解密，输出脱敏 docker run argv）
python3 engine/kiln_cli.py start /path/to/delivery \
  --trusted-pubkey /path/to/keys/manifest_trusted_public.pem \
  --backend nvidia --device-ids 0,1 --dry-run

# 5) 正式启动（Linux 非 /dev/shm 环境或开发机需显式 --allow-disk）
python3 engine/kiln_cli.py start /path/to/delivery \
  --trusted-pubkey /path/to/keys/manifest_trusted_public.pem \
  --core-key-file /path/to/keys/core.key \
  --policy-key-file /path/to/keys/policy.key \
  --name my-app --port 127.0.0.1:8000:8000 --detach

# 6) 停止并清理装配目录 / 回收已退出容器的残留目录
python3 engine/kiln_cli.py stop --name my-app
python3 engine/kiln_cli.py gc --base-dir /dev/shm

# 7) 仅更新策略（复用相同的 runtime.tar / core.kpkg / compat_id）
#    含子目录的策略文件必须显式写 rel=abs_path，避免被截断为文件名
python3 engine/kiln_cli.py update-policy \
  --existing-dir /path/to/delivery \
  --out-dir /path/to/delivery-v2 \
  --policy-file configs/recipe.yaml=/abs/path/to/recipe.yaml \
  --policy-key-file /path/to/keys/policy.key \
  --signing-privkey /path/to/keys/manifest_signing_private.pem \
  --trusted-pubkey /path/to/keys/manifest_trusted_public.pem \
  --version 1.0.1
```

### 3. 常用 `pack.conf` 配置项

| 配置项 | 说明 |
|---|---|
| `PROFILE` | `serve` 或 `train` |
| `DELIVERY_MODE` | `monolithic`（默认）或 `partitioned` |
| `APP_NAME` / `VERSION` | 镜像/交付包标识与版本号 |
| `RUNTIME_BASE` / `BUILDER_BASE` | 运行底座与编译底座（架构和 Python 版本必须一致） |
| `PROTECT_GLOBS` / `PUBLIC_GLOBS` / `EXCLUDE_GLOBS` | 受保护模块（支持 `**`）、显式公开入口、显式排除规则 |
| `CONFIG_ENCRYPT` / `CONFIG_GLOBS` / `CONFIG_MARKER` | 配置加密开关、匹配规则（不支持 `**`）、泄漏扫描特征串 |
| `LAUNCHER` / `NPROC_PER_NODE` / `OUTPUT_DIR` / `CKPT_GLOB` | 训练启动器、卡数、产物目录与 checkpoint 校验 glob |
| `HEALTH_START_PERIOD` | 服务健康检查宽限期（会渲染进分区 `Dockerfile.runtime`） |
| `VERIFY_START_CMD` / `VERIFY_DOCKER_ARGS` / `VERIFY_LOG_CONTAINS` | 验收覆盖启动命令、附加参数（分区模式自动转为 `RuntimeSpec`）、日志必含关键字 |
| `RUNTIME_UID` / `RUNTIME_GID` | 容器目标运行用户（默认 `10001`） |

### 4. 运行单元测试

```bash
# 不依赖 cryptography 的宿主单测
python3 -m unittest tests/test_manifest.py tests/test_verify_lib.py \
  tests/test_runtime_spec.py tests/test_v41_fixes.py \
  tests/test_compile_protect.py tests/test_sensitive.py tests/test_shell_style.py -v

# 需要 cryptography 的加解密与分区装配单测
python3 -m unittest tests/test_partition.py tests/test_kiln_config.py -v
```

## 许可证

Apache License 2.0，见 [LICENSE](LICENSE)。
