# kiln-pack

通用 **Docker 二进制与分区加密打包器**，把自研 Python 核心逻辑编译成原生 `.so` 并支持分区加密交付，面向「上生产但不暴露源码与配置」的场景。

详细配置、命令行、硬件参数与故障排查见 [**SETUP.md**](SETUP.md)。

## 架构

通过两个正交开关组合出四种交付形态：

- **`PROFILE=serve | train`**：决定业务运行与验收方式（常驻推理服务 vs 训练作业）。
- **`DELIVERY_MODE=monolithic | partitioned`**：决定交付布局（单镜像默认模式 vs `runtime.tar` / `core.kpkg` / `policy.kpkg` / `manifest.json` 四件套分区模式）。

整体链路只做启动前的一次性处理：**文件分类与敏感检查 → Cython 编译为 `.so`（删源码与中间文件）→ 封装（单镜像或 AES-256-GCM + Ed25519 分区）→ 启动前 `tmpfs` 验签解密并只读挂载 → 统一五态验收与候选标签晋升**。

## 功能与特色

- **双形态兼容**：`serve` 覆盖健康检查、`VERIFY_CMD` 探针与优雅停机；`train` 覆盖 `single` / `torchrun` / `deepspeed` / `accelerate` 与冒烟训练验收（checkpoint、loss 趋势、`VERIFY_LOG_CONTAINS`、停止信号）。
- **零热路径开销**：无常驻 daemon、import hook 或请求级加解密；启动后直接通过标准 Python `import` 加载 `.so`，业务代码低侵入。
- **分区隔离与增量更新**：Runtime、Core、Policy 分离，Core 与 Policy 使用独立 AES-256-GCM 密钥并通过 Ed25519 清单签名锁定 `image_id` 与 `compat_id`；`update-policy` 仅重签策略，复用原镜像和 Core 包。
- **结构化硬件配置（`RuntimeSpec`）**：统一管理 CPU / NVIDIA 及国产卡（Ascend、Kunlun、MUSA、MACA、`generic`）参数，无 `eval`，禁用 `--privileged`、Docker socket 与受保护挂载覆盖。
- **防假通过验收**：统一 `PASS` / `FAIL` / `ERROR` / `SKIP` / `UNKNOWN` 五态语义，逐层流式扫描归档（带控制样本）与 `docker history`，并验证无密钥/错密钥拒绝与主动 `SIGTERM` 停止语义。
- **宿主极简依赖**：仅分区加解密与验签依赖 `cryptography`，其余模块纯 Python 标准库。

## 安全与局限性

| 层面 | 能防什么 | 防不住什么 |
|---|---|---|
| **代码编译（`.so`）** | 直接读取源码、简单逆向还原高级逻辑 | `strings` 提取硬编码常量、导出符号名、专业二进制逆向（敏感值需走 `REQUIRED_ENV`） |
| **分区加密与签名** | 交付物离线外泄、篡改、角色替换、跨平台/跨版本混装 | 拿到密钥并控制宿主机的运行方读取 `/dev/shm`、进程内存或环境变量；合法旧版本重放 |
| **构建与验收** | 误打包 `.env`/`.git`/凭据、来源痕迹、空扫假通过 | 底座镜像自带漏洞；普通文件名内的明文凭据 |

**已知工程局限与未验证项**：

- `__init__.py`、`__main__.py` 及 `START_CMD` 入口模块需保留明文；`CONFIG_GLOBS` 暂不支持 `**`；`CONFIG_MATERIALIZE` 仅限 `train`（`serve` 会直接拒绝）。
- Cython `.so` 无法被 `torch.compile`（Dynamo）追踪，会退回 eager；`.so` 绑定架构与 Python 版本，builder 仅自动通过 `apt-get` 安装编译器。
- Linux 下容器默认以非 root UID `10001` 运行，分区 `start` 的宿主用户需为 `UID=10001`、`root` 或同 `GID` 成员（macOS Docker Desktop 保持宿主权限直通）。
- v4.1 及后续修复已通过本地 macOS 与云端 Linux Python 单测，**尚未在真实 Linux + Docker + GPU 主机上重跑端到端验收**；国产卡后端当前为 `CONFIG_ONLY` 级别（仅完成参数校验，未跑真卡）；SGLang 0.5.23（旧驱动 + `cuda-compat`）、vLLM、`deepspeed` GPU 尚未跑通。

## 适用范围

- **适合**：将自研推理服务或训练逻辑交付到客户/外部集群，需要防止源码与配置离线外泄、并要求运行热路径零额外开销的团队。
- **不适合**：要求「运行方即使拥有宿主机 root 权限也绝对无法接触算法或配置」的场景——这类需求只能将服务留在己方受控环境，对外仅提供 API。

## 许可证

Apache License 2.0，见 [LICENSE](LICENSE)。
