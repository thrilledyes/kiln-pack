# kiln-pack v4 测试报告

审查基线：`main · 98d1102`。当前分支：`feat/kiln-v4-partitioned`。Gemini 已提交 `237c3c3`、`9acfc7c`、`bdb2923`、`313c385`。本报告覆盖其后的收尾改动。未推送、未发布镜像、未操作生产容器。

日期：2026-12-26。环境：macOS Docker Desktop，CPU，Python 3.12 venv（`cryptography`），测试密钥位于仓库外。

## 1. 真实运行

| 项目 | 命令 | 结果 |
|---|---|---|
| Python 单元测试 | `python3 -m unittest discover -s tests -p 'test_*.py'` | 70 项通过 |
| Shell 语法 | `bash -n engine/*.sh profiles/*/verify.sh tests/acceptance*.sh` | 通过 |
| POSIX 语法 | `/bin/sh -n profiles/*/launch.sh profiles/serve/healthcheck.sh engine/runtime_env.sh` | 通过 |
| 空白检查 | `git diff --check` | 通过 |
| 分区 serve 打包验收 | `bash engine/pack.sh tests/demo-serve-partitioned` | 11 项全部 PASS |
| 分区 train 打包验收 | `bash engine/pack.sh tests/demo-train-partitioned` | 9 项全部 PASS |
| 分区 serve 启动与推理 | `kiln_cli.py start ... --detach` 后请求 `/healthz`、`/infer` | `{"ok": true}`，`{"bucket": 2, "score": 7.45}` |
| 分区 serve 停止清理 | `kiln_cli.py stop --name ...` | 容器删除，装配目录回收 |
| 只更新 Policy | `kiln_cli.py update-policy` 到 1.0.1 | Runtime/Core 字节与摘要不变，Policy 摘要变化，`compat_id` 不变 |
| 单镜像回归子集 | `bash tests/acceptance.sh serve_demo serve_custom_api serve_probe_fails export_fails train_demo config_rejected config_bad_key config_materialize signal_single` | 符合预期 34 项，不符合预期 0 项 |

分区 serve 验收覆盖：签名与摘要、Runtime 无受保护源码/扩展/策略明文、`runtime.tar` 层扫描、健康检查、真实 `/infer` 探针、`docker stop` 退出码 143。

分区 train 验收覆盖：作业退出码 0、本次 checkpoint、loss 有限且趋势通过。

## 2. 模拟故障

| 编号 | 覆盖 | 结果 |
|---|---|---|
| M01–M03 | 递归 `**`、CONFIG_GLOBS 展开前拒绝 `**`、零匹配、空格文件名、跨分区冲突、符号链接、编译少报/错扩展名/误导入 | 单元测试通过 |
| V01 | 缺归档、缺层、缺 zstd、截断层、报告写入失败、inspect rc=125 | 记 ERROR，不虚假 PASS |
| V02 | 旧层删除后的合成 canary | FAIL，报告不含标记原值 |
| V03 | 空/链接 checkpoint；NaN/Inf/单点/持平/上升/下降/引号与指数 | 按语义 FAIL/PASS/SKIP |
| V04 | 137、OOM、stop 失败、空退出码、过短作业、torchrun 收尾 | 单元判定通过 |
| P01 | 不受信公钥、错密钥、篡改、角色替换、跨兼容标识、截断 | 业务启动前失败 |
| P02 | 装配逐字节一致、noexec、非 tmpfs | 单元测试通过 |
| P03 | 只更新 Policy；混用不兼容 `compat_id` | Runtime/Core 不变；混装失败 |
| 错密钥装配 | 用 policy 密钥解 core | 认证失败，退出码 1 |

## 3. 失败

本轮最终复跑没有剩余失败项。收尾过程中修过这些真实失败：

- 分区正式交付目录缺少 `runtime.tar`，并混入 `compiled/`、`runtime-ctx/`。原因是验收脚本退出时删掉了交付归档，提交时又复制了整个临时目录。
- 再次打包时，已有 `delivery/` 被当成未归属源文件，或被 rsync 进 builder 上下文。
- `start --detach` 把 `docker run -d` 的容器 ID 写进 JSON，验收清理读不到 `instance_id`，解密后的装配目录残留。
- 单镜像验收子集中，`docker save` 替换 `docker export` 后旧故障注入失效；`CONFIG_GLOBS` 报错文案和退出码偏离既有 CLI 合约（配置错误应为 2）。

## 4. 跳过

- 本机没有 `/dev/shm`，分区验收和 demo 启动显式使用 `--allow-disk`。这不是生产 tmpfs 路径。
- 未设置部分可选标记时，扫描不会声称“已验证所有机密”。
- 单镜像子集里，`export_fails` 场景在修复后按 `docker save` 失败记 ERROR。

## 5. 未验证

- GPU / NPU、SGLang、vLLM、真实模型推理、graph capture/replay。
- 硬件 B/C 性能对照。`python3 tests/bench_hotpath.py bench-status` 为 `NOT_RUN_NO_HARDWARE`。
- 完整 `tests/acceptance.sh` 全场景，以及 `tests/acceptance_gpu.sh`。
- R01 两个任务并发构建同一 `APP_NAME:VERSION` 的完整 Docker 验收。
- V01 中 `docker history` 失败、文件枚举异常的独立模拟用例尚未全部补齐。
- P02 的 spawn、不同 UID、容量不足的完整 Docker 组合。
- 配置加密工具在底座缺少 `cryptography` 时仍可能尝试安装依赖。

## 6. 热路径

调用时序：构建编译 → 交付验签 → 一次性装配 → 容器启动 → `main.py` 模块级 `load_yaml` / 构造普通对象 → HTTP 接流量。保护逻辑最后一次运行在业务进程启动前。

`handle_request`、`select_bucket`、`score` 的 AST 审计结果：`added_protection_ops = 0`。请求路径只访问已构造对象，没有 kiln 解密、校验、包装或额外 I/O。

结构检查通过。硬件性能未验证。不能把本次结果写成性能验收 PASS。

## 7. B/C 对照

| 组 | 状态 |
|---|---|
| A 原始工程 | 未跑硬件基准 |
| B 单镜像加载同一批 `.so` | 未跑硬件基准 |
| C 分区装配后加载同一批 `.so` | 未跑硬件基准 |

未解决风险：无卡环境下只能证明交付与启动路径接通，不能证明 TPOT/TTFT/吞吐与 B 组无稳定回退，也不能证明 graph break 或 replay 未受影响。

## 8. 四项交付物（最近一次分区打包）

serve `tests/demo-serve-partitioned/delivery`：

| 文件 | 大小 | 约束 |
|---|---|---|
| `runtime.tar` | 48268800 | Image ID `sha256:3c6422352d39bfa90647449b8e2d4d8506083d46b93425f164ccf4c4f48f1402`，仅公开入口与运行环境 |
| `core.kpkg` | 143396 | 2 个扩展，AES-256-GCM |
| `policy.kpkg` | 10276 | 1 个策略文件，AES-256-GCM |
| `manifest.json` | 1636 | Ed25519 签名，`compat_id=compat-691c7f31fe4c04b284176405`，SOABI `cpython-311-aarch64-linux-gnu` |

train `tests/demo-train-partitioned/delivery`：

| 文件 | 大小 |
|---|---|
| `runtime.tar` | 183138816 |
| `core.kpkg` | 143396 |
| `policy.kpkg` | 10276 |
| `manifest.json` | 1637 |

检查范围：Runtime 最终文件系统、`runtime.tar` 全部层、配套包与清单中的策略标记、装配后真实业务。构建缓存和 builder 镜像不进入客户交付目录。

保护边界：未取得外部密钥时，不应直接读到受保护源码、编译产物和策略配方。持有密钥、控制宿主机或读取已装配目录/运行内存时，本方案不能保证持续保密。不承诺二进制不可逆、已授权运行方看不到超参，或密钥可撤回。

## v4.1 增量验证记录（基于 `8dc71eb`）

- **收敛与减法**：三套重复验收脚本 `engine/verify_partitioned.sh`（250 行）、`profiles/serve/verify.sh`（225 行）、`profiles/train/verify.sh`（265 行）已由 740 行精简为 22 行薄包装，统一调用 `engine/verify_lib.py run-verify`。
- **P0 修复**：
  - P0-1：`evaluate_stop_result` 在 `running=True` 或 `timed_out=True` 时即使 `ExitCode=0` 也锁定 `FAIL`；serve `143` 仅在主动 SIGTERM 演练时允许；`kiln_cli.py stop` 在 inspect/stop/rm/cleanup 失败时返回非零且不打印 `stopped`。
  - P0-2：`manifest.py` 拒绝 `PUBLIC_GLOBS` 与 `EXCLUDE_GLOBS`/`build_only` 冲突，新增三向视角 `verify_view_inventory`。
  - P0-3：`verify_lib.py` 恢复 `scan_logs_and_checkpoints_for_leaks`（仅记录标记名，绝不打印值），支持嵌套 checkpoint glob 并拒绝父目录符号链接，新增 `check_required_coverage`。
  - P0-4：`kiln_cli.py keygen` 使用 `O_CREAT | O_EXCL`（`0o600`）拒绝覆盖已有密钥与符号链接；`pack.sh` 默认离线禁止静默 `pip install cryptography`。
  - P0-5：`manifest.py validate_delivery_dir` 拒绝 `/`、项目根及其祖先、符号链接与非空未纳管目录，`pack.sh` 提交前强制校验并写 `.kiln-delivery`，移除盲删 `rm -rf`。
  - AAD 绑定：`partition.py` / `assemble.py` 移除 `seal_*` 覆写回退；`core` AAD 移除 `version` 以保障仅更新 Policy 时可字节级复用 Core，`policy` AAD 保留 `version`。
- **异构硬件支持**：新增 `engine/runtime_spec.py`（纯标准库，`cpu|nvidia|ascend|kunlun|mthreads|metax|generic`），并接入 `kiln_cli.py start`（`--runtime-spec`、`--backend`、`--device-ids`、`--dry-run`）。
- **零热路径审计**：加固 `tests/bench_hotpath.py`，拒绝缺失函数/重复定义/语法错误/空检查集假 PASS，支持类方法、`async def` 与别名导入。
- **实测结果**：
  - 本地 macOS（Python 3.13.18，无 Docker、无 `cryptography`）：`bash -n`、`py_compile`、`git diff --check` 通过；57/57 单元测试通过（`0.349s`）。
  - 云端 VM（Python 3.11.2，`cryptography 38.0.4`，无 Docker）：44/44 单元测试通过（`0.110s`，含 `test_partition.py` 与 `test_kiln_config.py`）。
  - 未执行项：`tests/test_kiln_init.py`（此前沙箱环境挂起/超时，本次未重跑）；Docker 端到端与 GPU/NPU 真实硬件 A/B/C 基准（当前环境无 Docker/GPU，标记 `NOT_RUN_NO_HARDWARE`）。
