# kiln-pack 使用指南

从「一套已经调通的服务/训练」到「一个可交付的 `.tar` 镜像包」。
目标：把值钱的自研 Python 逻辑编译成 `.so` 保护进镜像，源码不外发，功能照常可跑。

先选**交付形态**（`pack.conf` 的 `PROFILE`）：

- `PROFILE="serve"`（默认）—— 常驻推理服务，验收 = 起服 + 健康检查 + 接口。见下面「一、推理服务」。
- `PROFILE="train"` —— 训练作业，验收 = 冒烟训练（正常退出 + 落 checkpoint + loss 下降）。见下面「二、训练作业」。

两种形态共用引擎与编译保护，只是 `profiles/<形态>/` 下的 Dockerfile 和启动/验收脚本不同。

---

## 一、推理服务（PROFILE=serve）

### 0. 前置
- 已有能跑起来的推理服务：框架底座（vLLM / SGLang / 自研）+ 你自己的若干 `.py`（含要保护的自研逻辑）。
- 本机装了 Docker；`.so` 认架构和 Python 版本，**builder 与 runtime 必须一致**。

### 1. 准备底座镜像
把推理框架装进一个镜像当底座，builder 与 runtime 共用：

```bash
printf 'FROM python:3.11-slim-bookworm\nRUN pip install --no-cache-dir vllm\n' \
  | docker build -t my-base . -f -
```
> 底座只需装好框架本体；编译器 gcc/Cython 由 kiln-pack 在 builder 阶段自动装，不进最终镜像。

### 2. 组织工程目录
```
myproj/
  pack.conf
  app/
    __init__.py
    server.py            # 起服入口（薄壳，无 IP 价值，可留明文）
    proprietary_logic.py # 要保护的自研逻辑 —— 会被编成 .so
```
`server.py` 正常 `from app.proprietary_logic import ...`；编译成 `.so` 后 import 方式不变。

### 3. 写 pack.conf
```bash
PROFILE="serve"
APP_NAME="my-svc"
VERSION="1.0.0"
RUNTIME_BASE="my-base"
BUILDER_BASE="my-base"
SRC_DIR="."
PROTECT_GLOBS="app/proprietary_logic.py"
START_CMD="python -m uvicorn app.server:app --host 0.0.0.0 --port 8000"
EXPOSE_PORT="8000"
HEALTHCHECK_CMD="python -c \"import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).status==200 else 1)\""
SECRET_MARKER="CHANGE_ME_UNIQUE_MARKER"   # 敏感常量别硬编码进源码
REQUIRED_ENV="MY_SECRET"                  # 起服必需的环境变量，缺了拒绝启动
VERIFY_ENV="MY_SECRET=whatever-for-verify"
VERIFY_TIMEOUT="60"                       # 验收共享时限（秒）：健康检查与 VERIFY_CMD 共用同一单调时钟截止时间，超时不可通过；清理另设有限预算
HEALTH_START_PERIOD="20s"                 # 容器启动后这段时间内健康检查失败不算数，比如 10m
VERIFY_CMD='
R="$(curl -fsS --max-time 30 "$VERIFY_BASE_URL/v1/models")"
echo "$R"
grep -q my-model <<<"$R"
'
```

- `HEALTHCHECK_CMD` 在容器内执行，通过前一直重试，并与随后的 `VERIFY_CMD` 共享 `VERIFY_TIMEOUT` 的单调时钟截止时间（严格模式下调用前传剩余预算、返回后复查，超时一律判失败；回收容器另设有限预算）。镜像里的 `HEALTHCHECK` 用的也是 `HEALTHCHECK_CMD`。
- `EXPOSE_PORT` 会写进镜像的 `EXPOSE`，也是验收时映射的端口。
- 第 4 步的来源痕迹（`github.com` 和 `ORIGIN_MARKERS`）只查本次构建写入的内容，底座自带的 label 和构建历史不算。
- `VERIFY_CMD` 是接口探针，健康检查通过后在打包机上用 `bash -euo pipefail` 执行一次，退出码非 0 判失败。
  可以用 `$VERIFY_BASE_URL`（映射到本机的服务地址）、`$VERSION`、`$VERIFY_CONTAINER`（容器名）、`$PROJECT_DIR`。
  探针写得长就放进脚本：`VERIFY_CMD='bash "$PROJECT_DIR/probe.sh"'`。写 `curl` 时记得带 `--max-time`。
- **不写 `VERIFY_CMD` 也能通过验收，但只会给一条 `[WARN]`**：这时只确认了服务健康，没有验证接口和受保护逻辑。
  引擎不再写死 `/healthz`、`/version`、`/infer`。以前靠这三个端点验收的项目，要把检查搬进 `VERIFY_CMD`，写法见 `tests/demo-fastapi/pack.conf`。

### 4. 打包 + 自动验收
```bash
bash engine/pack.sh myproj
```
两阶段构建 → 产出 `my-svc:1.0.0`，自动验收「源码看不见 + 服务正常起 + 可运维」。看到 `验收通过` 即成功。
注意 `[WARN]`：它表示有一项没有验证到，比如没设 `SECRET_MARKER` 时跳过了机密标记扫描。

### 5. 导出 `.tar` 交付
```bash
docker save my-svc:1.0.0 -o my-svc-1.0.0.tar
docker load -i my-svc-1.0.0.tar
docker run -d -p 8000:8000 -e MY_SECRET=... my-svc:1.0.0
```

---

## 二、训练作业（PROFILE=train）

### 0. 前置
- 已有能跑的训练：框架底座（PyTorch / DeepSpeed / Megatron 等）+ 你自己的若干 `.py`，
  其中模型结构、数据配方、loss、调度、单步/编排逻辑是要保护的 IP。
- 真实训练需要带 CUDA/ROCm/CANN 的底座 + GPU；无卡环境可用 CPU torch 底座跑通流程（见 demo-train）。

### 1~2. 底座与目录
底座镜像装好训练框架本体（builder/runtime 共用）。目录与 serve 同理：
```
myproj/
  pack.conf
  requirements.txt
  trainer/
    __init__.py
    train.py    # 训练入口（薄壳，留明文：torchrun 会重导入、spawn 要能 import）
    recipe.py   # 要保护的 IP：模型/数据/loss/调度/单步逻辑 —— 编成 .so
  configs/
    recipe.yaml # 要保护的超参配方 —— 打包时加密成 .enc（可选，见第 3.1 步）
```

### 3. 写 pack.conf（train 专属项）
```bash
PROFILE="train"
APP_NAME="my-train"
VERSION="1.0.0"
RUNTIME_BASE="my-torch-base"       # 真实训练：带 CUDA/CANN 的框架镜像
BUILDER_BASE="my-torch-base"
SRC_DIR="."
PROTECT_GLOBS="trainer/recipe.py"  # 只保护 IP 模块，入口 train.py 留明文
PIP_REQUIREMENTS="requirements.txt"
LAUNCHER="single"                  # single | torchrun | deepspeed | accelerate
NPROC_PER_NODE="1"                 # 启动器的单机进程数
# TORCHRUN_ARGS / DEEPSPEED_ARGS / ACCELERATE_ARGS：透传给对应启动器的额外参数
OUTPUT_DIR="/workspace/output"     # 容器内产物目录，运行时挂卷取回
CKPT_GLOB="*.pt"                   # 验收期望落下的 checkpoint
START_CMD="python -m trainer.train --steps 50"
SECRET_MARKER="CHANGE_ME_UNIQUE_MARKER"
REQUIRED_ENV="KILN_SECRET_MARKER"
VERIFY_ENV="KILN_SECRET_MARKER=whatever-for-verify"
CONFIG_ENCRYPT="off"               # on 时加密配置，见下一步
```

用 `deepspeed` 或 `accelerate` 时，把它们加进项目的 `requirements.txt`，没装会在起训时报错。

- `deepspeed` 默认按 GPU 数起进程，也会给脚本加 `--local_rank` 参数，脚本不接受时要带 `--no_local_rank`。
  没有 GPU 时用 `DEEPSPEED_ARGS="--hostfile=hostfile --no_ssh_check --master_addr=127.0.0.1 --no_local_rank"`
  （`hostfile` 放在源码目录，内容如 `localhost slots=2`；镜像里没有 `ssh`，单机要跳过它的连通检查）。
- `accelerate` 带 `--cpu` 时只起一个进程，会忽略 `--num_processes`。没有 GPU 又要多进程时用 `ACCELERATE_ARGS="--multi_gpu"`。

启动器退回单进程时作业照样能跑通，建议让验收检查进程数确实对得上：
```bash
VERIFY_LOG_CONTAINS="world_size=2"   # 作业日志里必须出现的内容，按项目实际打印的内容写
```

### 3.1 加密 YAML 配置（可选）
在 `pack.conf` 里打开：
```bash
CONFIG_ENCRYPT="on"
CONFIG_GLOBS="configs/*.yaml"      # 要加密的文件，空格分隔；不支持 **，多层目录逐层写
CONFIG_MARKER="CHANGE_ME_UNIQUE"   # 配置明文里的一段特征字符串，验收用它扫描泄漏
```
代码里这样读配置。明文只在内存里，`CONFIG_ENCRYPT` 开或关都不用改代码：
```python
from kiln_config import load_yaml
cfg = load_yaml("configs/recipe.yaml")   # 相对 /app 的路径
```
- `load_yaml` 需要 PyYAML，把它加进项目的 `requirements.txt`；`cryptography` 由引擎自动安装。
- 别在模块顶层读配置，builder 阶段的 import 自检拿不到密钥；放进函数里调用。
- 别把配置内容打进日志或存进 checkpoint，这样明文就又出去了。

框架只接受配置文件路径、改不了读取方式时，让启动脚本先把配置解密到内存盘（单引号不能省，变量要留到运行时才展开）：
```bash
CONFIG_MATERIALIZE="configs/recipe.yaml"
START_CMD='python -m some_framework --config ${KILN_CONFIG_DIR}/configs/recipe.yaml'
```
这样作业期间明文在 `/dev/shm`，能进容器的人直接 `cat` 就能读到，所以默认关闭，能用 `load_yaml` 就别开。
它只写内存盘（不是内存盘就拒绝启动），文件随容器消失，内存盘默认只有 64MB，配置很大时调 `--shm-size`。

密钥不写进 `pack.conf`，打包和运行都用环境变量：
```bash
export KILN_CONFIG_KEY="$(openssl rand -base64 32)"   # 自己保管好，丢了只能重新打包
```

### 4. 打包 + 冒烟验收
```bash
bash engine/pack.sh myproj
```
验收会跑一个短作业，断言「正常退出 + 落下 checkpoint + loss 有限且下降」，看到 `验收通过` 即成功。
开了配置加密时还会确认：镜像里没有配置明文、解密结果和明文一致、没有密钥或密钥不对时起不了训、
所有镜像层和元数据里都没有明文特征和密钥。验收需要 `docker save` 整个镜像，要留够临时空间。

### 5. 交付与运行
```bash
docker save my-train:1.0.0 -o my-train-1.0.0.tar
docker load -i my-train-1.0.0.tar
# 数据只读挂入，产物目录挂出；真实 GPU 训练加 --gpus all
docker run --rm \
  -e KILN_SECRET_MARKER=... \
  -e KILN_CONFIG_KEY \
  -v $(pwd)/data:/workspace/data:ro \
  -v $(pwd)/out:/workspace/output \
  my-train:1.0.0
```
> 挂产物卷时请将宿主目录属主/属组匹配容器运行用户（`RUNTIME_UID:RUNTIME_GID`），或使用 Docker 具名卷 / `--user <uid>:<gid>`；不要使用 `chmod 777`。
> `-e KILN_CONFIG_KEY` 只写名字，值取自当前 shell，不会留在命令历史里；没开配置加密就去掉这一行。

---

## 用真实框架底座打包（serve 和 train 都适用）

框架镜像常常是非 root 用户、带 CUDA、放在离线服务器上，下面这些项目就是为它准备的。

**底座和离线环境**

- 底座是非 root 用户也可以，构建时会切到 root，最终镜像再切回 `appuser`。
- 底座自带 gcc 和 `Python.h` 时不跑 `apt-get`，已装 Cython 时不再下载。**离线环境要把 Cython 预装进 `BUILDER_BASE`**，可以从有网的机器下载 wheel 再 `COPY` 进去。
- 底座的内容都会留在最终镜像里：底座自带的编译器、框架源码和目录都还在，验收也不扫它们。

**验收用到 GPU 和模型**

```bash
VERIFY_DOCKER_ARGS='--gpus "device=2,3" -v /data/models/m:/models/m:ro'   # 按空格拆开，传给验收时的 docker run
```

指定多张卡时，`device=2,3` 外面的双引号不能省。写成 `--gpus device=2,3` 会报 `cannot set both Count and DeviceIDs`，逗号被 Docker 当成了分隔符。

**模型目录读不了**

容器默认以 uid 10001 运行。挂载的目录只有某个用户读得到时，有两种办法：

```bash
RUNTIME_UID="1036"   # 打包时指定运行用户，RUNTIME_GID 默认和它相同，不能用 root
```

或者运行时用 `docker run --user 1036:1036`。后者也可以，这时产物目录要挂载到一个这个 uid 写得了的地方。

**缓存目录**

启动时会检查 `HF_HOME`、`HF_HUB_CACHE`、`HF_DATASETS_CACHE`、`TRANSFORMERS_CACHE`、`MODELSCOPE_CACHE`、`TORCH_HOME`、`XDG_CACHE_HOME`、`TORCH_EXTENSIONS_DIR`、`TRITON_CACHE_DIR`，写不了的改到 `HOME` 下，并在日志里说明。写得了的不动。底座里预置了只读缓存、又确实要用时，运行时设 `KILN_KEEP_CACHE_ENV=1` 跳过这一步。

**构建阶段没有 GPU 驱动**

`docker build` 里没有 `libcuda.so.1` 这些驱动库。受保护模块 import 了一 import 就要它们的框架（比如 SGLang）时，自检会跳过并打印 `[WARN]`，这时要靠验收在有卡的容器里确认能加载，所以要配好 `VERIFY_DOCKER_ARGS` 和 `VERIFY_CMD`。其他 import 错误还是会让打包失败，`libcudart`、`libnuma` 这种由底座提供的库也一样，缺了说明底座没装好。

**入口不能是受保护的模块**

`python -m 受保护模块` 和 `python 受保护脚本.py` 跑不起来（`No code object available`），打包时就会报错。入口留明文，或者写成 `python -c "from 模块 import main; main()"`。

**真实训练的验收（train）**

验收默认把 `START_CMD` 完整跑一遍，真实训练跑不完。可以换成短任务，它只通过环境变量传给验收时的容器，不写进镜像：

```bash
VERIFY_START_CMD='python -m trainer.train --steps 20'
LOSS_TAG="'loss': "    # 日志里 loss 的前缀，数值带不带引号都认得
VERIFY_LOSS="off"      # loss 抖动、短任务不一定下降时可以关掉，默认 on，关了会警告
```

短任务也要读加密配置，不然「错误密钥时要失败」这项检查过不了。

## 敏感文件（serve 和 train 都生效）

这些文件默认不进镜像，打包时会逐个提示：

- 环境变量文件：`*.env`、`.env.*`、`.envrc`
- 密钥和证书：`*.pem`、`*.key`、`*.p12`、`*.pfx`、`*.jks`、`*.keystore`、`id_rsa`、`id_dsa`、`id_ecdsa`、`id_ed25519`
- 凭据：`.netrc`、`.pypirc`、`.npmrc`、`pip.conf`、`.git-credentials`、`credentials.json`、`service-account*.json`
- 凭据目录：`.ssh/`、`.aws/`、`.gnupg/`

验收时如果在 `/app` 里发现命中规则的文件，会直接判失败。确实要随镜像发出的文件（比如公开的 CA 证书），逐个写完整路径：

```bash
PACK_KEEP="certs/ca.pem certs/intermediate.pem"   # 相对 SRC_DIR，不支持通配，凭据目录里的文件不能放行
```

这份规则只认文件名，查不出名字普通、内容却是密钥的文件，配置文件内容里的凭据也不在范围内。

## 私有依赖

`requirements`（包括它 `-r`、`-c` 引用的文件）和 `PIP_INSTALL_ARGS` 里，带账号密码或令牌的地址会在打包前被拒绝，因为它们会随镜像发出。
报错只给文件和行号，不会把凭据打印出来。

目前打包器不支持在构建时注入凭据。私有依赖的做法是提前下载成 wheel，放进源码目录：

```bash
pip download -d wheels --no-deps my-private-pkg==1.2.3   # 在有权限的机器上执行，平台要和镜像一致
```
```text
# requirements.txt
--find-links wheels
my-private-pkg==1.2.3
```

`--find-links` 的路径相对 requirements 文件。这些 wheel 会进镜像，里面的代码没有编译保护。

## 停止信号（serve 和 train 都生效）

容器的 PID 1 是 `.kiln/kiln_init.py`，它把 `SIGTERM` 等信号转给作业的整个进程组，等整组退完才结束，并传回退出码。

- **训练想在被抢占时存 checkpoint：** 在代码里装 `SIGTERM` 处理函数。没装的话，作业收到信号就直接退出。
- **处理函数最好能重复进入：** 启动器自己也可能转发信号。CPU 上 `torchrun` 两进程实测每个 worker 只收到一次，`deepspeed` 和 `accelerate` 没有测过。
- **退出码看启动器：** `single` 存完正常退出时是 0；`torchrun` 被停止时实测是 1，就算 worker 都存完了也一样。判断有没有存完要看产物，别只看退出码。
- **留够退出时间：** `docker stop` 默认的等待时间不够存 checkpoint，要用 `docker stop -t 120` 这样显式给够，K8s 对应 `terminationGracePeriodSeconds`。
- **验收：** 会真的 `docker stop` 一次，退出码 137 判失败。收尾慢的服务调大 `VERIFY_STOP_TIMEOUT`（默认 30 秒）。

## 依赖安装加固（可选，serve 和 train 都能用）

项目的依赖由 `PIP_REQUIREMENTS` 指定，默认按 pip 的常规方式安装。要锁定哈希或禁止执行安装脚本，在 `pack.conf` 里加：

```bash
PIP_INSTALL_ARGS="--require-hashes --only-binary :all:"
```

- `--require-hashes`：requirements 里每个包（包括间接依赖）都要写版本和哈希，可以用 `pip-compile --generate-hashes` 生成。
- `--only-binary :all:`：只装 wheel，不执行源码包的安装脚本；没有 wheel 的依赖会装不上，打包直接失败。
- 这个开关只作用于项目的 requirements。打包器自己装的 `Cython` 和 `cryptography` 不受影响，也没有锁定版本。
- 它的值会留在镜像历史里，所以写了账号密码的索引地址会被拒绝。

## 边界（务必知道）

- 保护的是**代码逻辑**，不是字符串常量：敏感值一律走 `REQUIRED_ENV` 外置。
- **配置加密防的是镜像外泄**：没有密钥读不到配置，但拿到密钥的人、能进运行中容器的人都能拿到明文（环境变量、`docker inspect`、进程内存）。文件名和大小不加密，数据集不在范围内。详见 README「边界」。
- **`torch.compile` 冲突**：编成 `.so` 的模块 dynamo 无法追踪，会退回 eager；热点逻辑「保护」与「被 compile 优化」需二选一。
- 这是**抬高抄袭门槛**，不是绝对加密。要「逻辑绝对不可得」，只能把算法留在自己服务器、对外只给 API。

## 三、v4 分区交付（仅使用测试材料）

打包机需要 Docker，以及带 `cryptography` 的 Python 3。分区模式默认严格验收。

```bash
# 1. 生成独立离线测试密钥（权限 0600，私钥只留构建侧，公钥固定在运行侧）
python3 engine/kiln_cli.py keygen --out-dir /tmp/kiln-test-keys
export KILN_CORE_KEY_FILE=/tmp/kiln-test-keys/core.key
export KILN_POLICY_KEY_FILE=/tmp/kiln-test-keys/policy.key
export KILN_SIGNING_KEY=/tmp/kiln-test-keys/manifest_signing_private.pem
export KILN_TRUSTED_PUBKEY=/tmp/kiln-test-keys/manifest_trusted_public.pem

# 2. 一条命令完成分区构建和验收，产物写到项目下的 delivery/
bash engine/pack.sh tests/demo-serve-partitioned

# 3. 一条命令离线加载并启动。没有 /dev/shm 的开发机加 --allow-disk
python3 engine/kiln_cli.py start tests/demo-serve-partitioned/delivery \
  --trusted-pubkey "$KILN_TRUSTED_PUBKEY" \
  --core-key-file "$KILN_CORE_KEY_FILE" \
  --policy-key-file "$KILN_POLICY_KEY_FILE" \
  --port 127.0.0.1:18000:8000 \
  --name kiln-demo-serve \
  --instance-id demo-serve \
  --allow-disk \
  --detach

# 真实请求
curl -fsS http://127.0.0.1:18000/healthz
curl -fsS -X POST http://127.0.0.1:18000/infer -H 'content-type: application/json' -d '{"prompt":"hello"}'

# 停止并清理本次装配目录
python3 engine/kiln_cli.py stop --name kiln-demo-serve
```

训练分区 demo：`bash engine/pack.sh tests/demo-train-partitioned`，启动时用 `-v` 挂上产物目录，并注入 `KILN_SECRET_MARKER`。

原来的分步 CLI 仍可用于只读校验、只更新 Policy 和按实例清理：

```bash
# 查看确定性兼容标识（不含时间戳或随机 build_id）
python3 engine/kiln_cli.py compat-id --arch x86_64 --python-version 3.11 --framework generic

# 只读校验分区交付目录（签名 + 摘要 + 兼容性）
python3 engine/kiln_cli.py verify /path/to/delivery \
  --trusted-pubkey /tmp/kiln-test-keys/manifest_trusted_public.pem

# 一次性预启动装配（校验 tmpfs / noexec / 空间后解密装配）
python3 engine/kiln_cli.py assemble /path/to/delivery \
  --trusted-pubkey /tmp/kiln-test-keys/manifest_trusted_public.pem \
  --core-key-file /tmp/kiln-test-keys/core.key \
  --policy-key-file /tmp/kiln-test-keys/policy.key \
  --base-dir /dev/shm \
  --instance-id demo-01

# 确定性清理指定实例（不影响其他实例）
python3 engine/kiln_cli.py cleanup --base-dir /dev/shm --instance-id demo-01

# 仅更新 Policy（复用完全相同的 runtime.tar、core.kpkg 与 compat_id）
# 含子目录的策略文件必须显式写 rel=abs_path，避免被截断为文件名
python3 engine/kiln_cli.py update-policy \
  --existing-dir /path/to/delivery-v1 \
  --out-dir /path/to/delivery-v2 \
  --policy-file configs/ascend910c.yaml=/path/to/new_ascend910c.yaml \
  --policy-key-file /tmp/kiln-test-keys/policy.key \
  --signing-privkey /tmp/kiln-test-keys/manifest_signing_private.pem \
  --trusted-pubkey /tmp/kiln-test-keys/manifest_trusted_public.pem \
  --version 1.0.1

# 回收已退出或不存在容器对应的 /dev/shm 装配目录
python3 engine/kiln_cli.py gc --base-dir /dev/shm

# 热路径零保护调用 AST 审计与基准状态
python3 tests/bench_hotpath.py audit --file tests/demo-serve-partitioned/main.py --func handle_request
python3 tests/bench_hotpath.py bench-status
```

### Linux 与 macOS 权限差异

- **macOS**（Docker Desktop）：虚拟机层自动映射 bind-mount 权限，装配策略为 `"match"`，保持宿主权限流程即可。
- **Linux**：容器默认以非 root UID `10001` 运行；执行 `kiln_cli.py start` 的宿主用户必须是 `UID=10001`、`root` 或同 `GID` 成员（同组使用 `0o750` 目录 / `0o640` 策略文件），否则会直接报 `PartitionError` 以防容器运行时 `EACCES`。

---

## 四、不同版本硬件配置（RuntimeSpec）

硬件与运行时参数统一由 `engine/runtime_spec.py` 的 `RuntimeSpec` 描述，在 `kiln_cli.py start` 中有三种配置方式：

- **快捷参数**（适合 CPU / NVIDIA）：`--backend <名称> --device-ids <有序列表>`
- **完整 JSON 文件**（适合国产卡、控制节点、NUMA/内存/SHM 等复杂约束）：`--runtime-spec runtime.json`
- **旧版兼容**（仅验收阶段）：`pack.conf` 的 `VERIFY_DOCKER_ARGS` 会在分区验收中自动通过 `parse_legacy_docker_args` 转为临时 `RuntimeSpec`（仅白名单参数：`--gpus`、`-v`、`-e`、`--shm-size`、`--ipc`、`--user`、`--group-add`）

### 内建硬件后端对照

| `backend` | 映射方式 / 默认可见性环境变量 | 默认设备前缀与控制节点 | 当前验证等级 |
|---|---|---|---|
| `cpu` | 无设备（禁止传 `device_ids` / `devices` / `runtime_name`） | — | `ARGV_TESTED` |
| `nvidia` | `--gpus device=<csv>`（保持输入顺序，支持非连续卡或 UUID） | 由 NVIDIA Container Toolkit 托管 | `ARGV_TESTED` |
| `ascend` | `ASCEND_VISIBLE_DEVICES` 或显式设备映射 | `/dev/davinci*` + `/dev/davinci_manager`、`/dev/devmm_svm`、`/dev/hisi_hdc` | `CONFIG_ONLY` |
| `kunlun` | `XPU_VISIBLE_DEVICES` 或显式设备映射 | `/dev/xpu*` + `/dev/xpuctrl` | `CONFIG_ONLY` |
| `mthreads` | `MTHREADS_VISIBLE_DEVICES` 或显式设备映射 | `/dev/musa*` | `CONFIG_ONLY` |
| `metax` | `METAX_VISIBLE_DEVICES` 或显式设备映射 | `/dev/dri/renderD*` + `/dev/mxcd` | `CONFIG_ONLY` |
| `generic` | 自定义 `visible_env_name` / `runtime_name` / `devices` | 由 `runtime.json` 显式声明 | `CONFIG_ONLY` |

### 配置示例

**1. NVIDIA 指定非连续多卡 + 先预览脱敏参数**

```bash
python3 engine/kiln_cli.py start /path/to/delivery \
  --trusted-pubkey /path/to/keys/manifest_trusted_public.pem \
  --backend nvidia --device-ids 2,0 --dry-run
```

**2. 昇腾 / 国产卡（`runtime.json`）**

```json
{
  "backend": "ascend",
  "device_ids": ["0", "1"],
  "mapping_mode": "device",
  "devices": ["/dev/davinci0", "/dev/davinci1"],
  "control_devices": ["/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc"],
  "shm_size": "16g",
  "expected_device_count": 2,
  "mounts": [
    {"source": "/data/models", "target": "/models", "readonly": true}
  ]
}
```

启动时传 `--runtime-spec runtime.json`。还支持 `cpus`、`memory`、`cpuset_cpus`、`cpuset_mems`、`ulimits`、`group_add`、`user`、`ipc`（`host` 需显式设 `"allow_host_ipc": true`）。

### 跨版本与安全限制

- **底座必须对齐**：不同架构（x86_64 / arm64）或 Python 小版本的 `.so` 不能混用；`manifest.json` 通过 `compat_id` 自动拦截混装。
- **互斥与拦截**：`mapping_mode: "runtime"` 与显式 `devices` 列表互斥；拒绝 `--privileged`、整棵 `/dev`、`/var/run/docker.sock` 及覆盖 `/app`、`/run/kiln-policy` 或受保护环境变量。
- **构建器限制**：自动安装编译器目前仅支持 `apt-get`；`yum`/`dnf` 底座（如 EulerOS / openEuler）需在 `BUILDER_BASE` 中预装 `gcc` 和 `Python.h`。

---

## 五、运行单元测试

```bash
# 不依赖 cryptography 的宿主单测
python3 -m unittest tests/test_manifest.py tests/test_verify_lib.py \
  tests/test_runtime_spec.py tests/test_v41_fixes.py \
  tests/test_compile_protect.py tests/test_sensitive.py tests/test_shell_style.py -v

# 需要 cryptography 的加解密与分区装配单测
python3 -m unittest tests/test_partition.py tests/test_kiln_config.py -v
```
