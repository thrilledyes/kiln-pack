#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 宿主侧启动参数规范（RuntimeSpec）与异构硬件后端描述表。

职责边界：
  - 仅在宿主打包、验收、启动和基准脚本中运行，绝不进入推理热路径；
  - 仅依赖标准库；导入本模块时不加载任何厂商 SDK、不探测全部设备；
  - 同一部署在 verify / start / bench 中共用同一份 RuntimeSpec 生成 docker run argv；
  - 不使用 eval 或 shell 拼接，拒绝覆盖镜像/入口/受保护挂载/Docker socket/privileged。
"""
import argparse
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

EVIDENCE_LEVELS = ("CONFIG_ONLY", "ARGV_TESTED", "DEVICE_SMOKE", "WORKLOAD_VERIFIED")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9:._/-]+$")
PROTECTED_MOUNT_DESTS = ("/app", "/run/kiln-policy", "/var/run/docker.sock", "/dev")
FORBIDDEN_HOST_PATHS = ("/var/run/docker.sock", "/dev")

# 小型数据表：内建硬件后端描述（不建继承树或插件注册框架）。
BACKEND_DEFS: Dict[str, dict] = {
    "cpu": {
        "display_name": "CPU",
        "visible_env": None,
        "runtime": None,
        "control_devices": (),
        "requires_devices": False,
        "default_evidence_level": "ARGV_TESTED",
        "notes": "默认无加速器路径，支持 CPU/内存/NUMA 约束。",
    },
    "nvidia": {
        "display_name": "NVIDIA CUDA",
        "visible_env": "CUDA_VISIBLE_DEVICES",
        "runtime": None,
        "uses_gpus_flag": True,
        "control_devices": (),
        "requires_devices": True,
        "default_evidence_level": "ARGV_TESTED",
        "notes": "通过 Docker --gpus device=<csv> 按序映射单卡、非连续多卡或 UUID。",
    },
    "ascend": {
        "display_name": "Huawei Ascend NPU",
        "visible_env": "ASCEND_VISIBLE_DEVICES",
        "runtime": None,
        "device_prefix": "/dev/davinci",
        "control_devices": ("/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc"),
        "requires_devices": True,
        "default_evidence_level": "CONFIG_ONLY",
        "notes": "支持 runtime 可见性或显式设备映射（两者互斥）；910C/950DT 驱动库路径由受信宿主配置覆盖。",
    },
    "kunlun": {
        "display_name": "Kunlunxin XPU",
        "visible_env": "XPU_VISIBLE_DEVICES",
        "runtime": None,
        "device_prefix": "/dev/xpu",
        "control_devices": ("/dev/xpuctrl",),
        "requires_devices": True,
        "default_evidence_level": "CONFIG_ONLY",
        "notes": "XPU/XRE 设备与控制节点由受信宿主配置提供，缺配置明确失败。",
    },
    "mthreads": {
        "display_name": "Moore Threads MUSA",
        "visible_env": "MTHREADS_VISIBLE_DEVICES",
        "runtime": None,
        "device_prefix": "/dev/musa",
        "control_devices": (),
        "requires_devices": True,
        "default_evidence_level": "CONFIG_ONLY",
        "notes": "按目标驱动 runtime 与 MTHREADS_VISIBLE_DEVICES 核对。",
    },
    "metax": {
        "display_name": "MetaX MACA",
        "visible_env": "METAX_VISIBLE_DEVICES",
        "runtime": None,
        "device_prefix": "/dev/dri/renderD",
        "control_devices": ("/dev/mxcd",),
        "requires_devices": True,
        "default_evidence_level": "CONFIG_ONLY",
        "notes": "按目标版本核实渲染节点、控制设备与组权限。",
    },
    "generic": {
        "display_name": "Generic Custom Accelerator",
        "visible_env": None,
        "runtime": None,
        "control_devices": (),
        "requires_devices": False,
        "default_evidence_level": "CONFIG_ONLY",
        "notes": "使用相同结构化字段接入其他厂商，不允许任意 docker 参数后门。",
    },
}


class RuntimeSpecError(ValueError):
    """RuntimeSpec 校验或转换失败。"""


@dataclass(frozen=True)
class MountSpec:
    source: str
    target: str
    readonly: bool = True

    def to_docker_arg(self) -> str:
        mode = "ro" if self.readonly else "rw"
        return f"{self.source}:{self.target}:{mode}"


@dataclass(frozen=True)
class RuntimeSpec:
    backend: str = "cpu"
    device_ids: Tuple[str, ...] = ()
    mapping_mode: str = "auto"  # auto | runtime | device
    runtime_name: Optional[str] = None
    visible_env_name: Optional[str] = None
    devices: Tuple[str, ...] = ()
    control_devices: Tuple[str, ...] = ()
    group_add: Tuple[str, ...] = ()
    mounts: Tuple[MountSpec, ...] = ()
    env: Tuple[Tuple[str, str], ...] = ()
    env_names: Tuple[str, ...] = ()
    ports: Tuple[str, ...] = ()
    user: Optional[str] = None
    shm_size: Optional[str] = None
    ipc: Optional[str] = None
    cpus: Optional[str] = None
    memory: Optional[str] = None
    cpuset_cpus: Optional[str] = None
    cpuset_mems: Optional[str] = None
    ulimits: Tuple[str, ...] = ()
    allow_host_ipc: bool = False
    allow_custom_devices: bool = False
    expected_device_count: Optional[int] = None


def parse_device_ids(raw) -> Tuple[str, ...]:
    """解析有序物理设备 ID，保持输入顺序（不排序），拒绝重复与非法字符。"""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        items = [x.strip() for x in str(raw).split(",") if x.strip()]
    seen = set()
    out = []
    for item in items:
        if not DEVICE_ID_RE.match(item):
            raise RuntimeSpecError(f"非法设备 ID: {item!r}")
        if item in seen:
            raise RuntimeSpecError(f"设备 ID 重复: {item!r}")
        seen.add(item)
        out.append(item)
    return tuple(out)


def _check_host_path(path: str, label: str) -> str:
    if not path or "\x00" in path or not path.startswith("/"):
        raise RuntimeSpecError(f"{label} 必须是绝对路径: {path!r}")
    norm = os.path.normpath(path)
    if norm in FORBIDDEN_HOST_PATHS:
        raise RuntimeSpecError(f"禁止挂载危险宿主路径 ({label}): {norm}")
    return norm


def _check_mount_conflicts(mounts: Sequence[MountSpec]) -> None:
    seen_targets: List[str] = []
    for m in mounts:
        src = _check_host_path(m.source, "mount.source")
        if not m.target or not m.target.startswith("/") or "\x00" in m.target:
            raise RuntimeSpecError(f"非法挂载目标路径: {m.target!r}")
        tgt = os.path.normpath(m.target)
        for prot in PROTECTED_MOUNT_DESTS:
            if tgt == prot or (prot != "/dev" and tgt.startswith(prot + "/")):
                raise RuntimeSpecError(f"禁止覆盖受保护挂载路径: {tgt}")
        if src == "/var/run/docker.sock":
            raise RuntimeSpecError("禁止挂载 Docker socket")
        for prev in seen_targets:
            if tgt == prev:
                raise RuntimeSpecError(f"重复挂载目标路径: {tgt}")
            if tgt.startswith(prev + "/") or prev.startswith(tgt + "/"):
                raise RuntimeSpecError(f"检测到父子挂载遮蔽冲突: {prev} vs {tgt}")
        seen_targets.append(tgt)


def validate_runtime_spec(spec: RuntimeSpec) -> RuntimeSpec:
    """校验 RuntimeSpec 的合法性、后端互斥规则和危险参数拦截。"""
    if spec.backend not in BACKEND_DEFS:
        raise RuntimeSpecError(
            f"未知 HARDWARE_BACKEND={spec.backend!r}，支持: {', '.join(BACKEND_DEFS)}"
        )
    bdef = BACKEND_DEFS[spec.backend]
    ids = parse_device_ids(spec.device_ids)

    if spec.backend == "cpu":
        if ids or spec.devices or spec.control_devices or spec.runtime_name:
            raise RuntimeSpecError("CPU 后端禁止携带加速设备、控制节点或加速器 runtime 参数")
    if spec.mapping_mode not in ("auto", "runtime", "device"):
        raise RuntimeSpecError(f"未知 mapping_mode: {spec.mapping_mode!r}")
    if spec.mapping_mode == "runtime" and spec.devices:
        raise RuntimeSpecError("mapping_mode=runtime 与显式 devices 映射冲突，请二选一")
    if spec.backend == "nvidia" and ids and spec.devices:
        raise RuntimeSpecError("nvidia 后端不能同时指定 device_ids 与显式 devices（避免静默丢弃设备映射），请二选一")
    if bdef.get("requires_devices") and spec.mapping_mode == "device" and not (ids or spec.devices):
        raise RuntimeSpecError(f"{spec.backend} 显式 device 映射模式必须提供 DEVICE_IDS 或 devices")
    if spec.backend == "generic":
        if not (spec.runtime_name or spec.devices or (ids and spec.visible_env_name)):
            raise RuntimeSpecError(
                "generic 后端必须显式声明 runtime_name、devices 或同时提供 device_ids 与 visible_env_name"
            )
        if ids and not spec.visible_env_name and not spec.devices:
            raise RuntimeSpecError(
                "generic 后端指定 device_ids 时必须声明 visible_env_name（或改用显式 devices），避免静默丢弃设备选择"
            )
    if spec.expected_device_count is not None:
        effective_count = len(ids) if ids else len(spec.devices)
        if effective_count > 0 and effective_count != spec.expected_device_count:
            shown = ",".join(ids) if ids else ",".join(spec.devices)
            raise RuntimeSpecError(
                f"设备数量不匹配: 申请 {effective_count} ({shown})，预期 {spec.expected_device_count}"
            )

    for dev in tuple(spec.devices) + tuple(spec.control_devices):
        if not dev.startswith("/dev/") or dev == "/dev" or dev == "/dev/" or ".." in dev.split("/"):
            raise RuntimeSpecError(f"非法设备节点路径（拒绝整棵 /dev 或越界）: {dev!r}")

    if spec.ipc == "host" and not spec.allow_host_ipc:
        raise RuntimeSpecError("主机 IPC (--ipc=host) 需显式授权 allow_host_ipc=true")

    _check_mount_conflicts(spec.mounts)

    for k, _v in spec.env:
        if not ENV_NAME_RE.match(k):
            raise RuntimeSpecError(f"非法环境变量名: {k!r}")
        if k in ("KILN_APP", "KILN_VERSION", "KILN_BUILD_ID", "KILN_DELIVERY_MODE"):
            raise RuntimeSpecError(f"禁止覆盖受保护环境变量: {k}")
    for name in spec.env_names:
        if not ENV_NAME_RE.match(name):
            raise RuntimeSpecError(f"非法环境变量名: {name!r}")

    return spec


def parse_legacy_docker_args(raw: str) -> RuntimeSpec:
    """无歧义兼容转换旧 VERIFY_DOCKER_ARGS，拒绝危险参数与未知参数。"""
    if not raw or not raw.strip():
        return RuntimeSpec(backend="cpu")
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise RuntimeSpecError(f"无法解析 VERIFY_DOCKER_ARGS: {exc}") from None

    backend = "cpu"
    device_ids: List[str] = []
    mounts: List[MountSpec] = []
    env_pairs: List[Tuple[str, str]] = []
    env_names: List[str] = []
    shm_size = None
    ipc = None
    user = None
    group_add: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--privileged" or tok.startswith("--privileged="):
            raise RuntimeSpecError("VERIFY_DOCKER_ARGS 禁止 --privileged")
        if tok in ("--gpus",):
            if i + 1 >= len(tokens):
                raise RuntimeSpecError("--gpus 缺少参数")
            val = tokens[i + 1]
            backend = "nvidia"
            if val.startswith("device="):
                device_ids.extend(parse_device_ids(val[len("device="):]))
            elif val == "all":
                device_ids.append("all")
            else:
                raise RuntimeSpecError(f"不支持的 --gpus 参数格式: {val!r}（推荐 device=0,1）")
            i += 2
        elif tok.startswith("--gpus="):
            val = tok.split("=", 1)[1]
            backend = "nvidia"
            if val.startswith("device="):
                device_ids.extend(parse_device_ids(val[len("device="):]))
            elif val == "all":
                device_ids.append("all")
            else:
                raise RuntimeSpecError(f"不支持的 --gpus 参数格式: {val!r}")
            i += 1
        elif tok in ("-v", "--volume"):
            if i + 1 >= len(tokens):
                raise RuntimeSpecError(f"{tok} 缺少参数")
            spec_s = tokens[i + 1]
            parts = spec_s.split(":")
            if len(parts) < 2 or len(parts) > 3:
                raise RuntimeSpecError(f"非法卷挂载格式: {spec_s!r}")
            ro = True if (len(parts) == 3 and parts[2] == "ro") else (len(parts) == 3 and "ro" in parts[2].split(","))
            mounts.append(MountSpec(source=parts[0], target=parts[1], readonly=ro))
            i += 2
        elif tok in ("-e", "--env"):
            if i + 1 >= len(tokens):
                raise RuntimeSpecError(f"{tok} 缺少参数")
            val = tokens[i + 1]
            if "=" in val:
                k, v = val.split("=", 1)
                env_pairs.append((k, v))
            else:
                env_names.append(val)
            i += 2
        elif tok in ("--shm-size",):
            if i + 1 >= len(tokens):
                raise RuntimeSpecError("--shm-size 缺少参数")
            shm_size = tokens[i + 1]
            i += 2
        elif tok.startswith("--shm-size="):
            shm_size = tok.split("=", 1)[1]
            i += 1
        elif tok in ("--ipc",):
            if i + 1 >= len(tokens):
                raise RuntimeSpecError("--ipc 缺少参数")
            ipc = tokens[i + 1]
            i += 2
        elif tok in ("--user", "-u"):
            if i + 1 >= len(tokens):
                raise RuntimeSpecError(f"{tok} 缺少参数")
            user = tokens[i + 1]
            i += 2
        elif tok == "--group-add":
            if i + 1 >= len(tokens):
                raise RuntimeSpecError("--group-add 缺少参数")
            group_add.append(tokens[i + 1])
            i += 2
        else:
            raise RuntimeSpecError(
                f"VERIFY_DOCKER_ARGS 含不支持或需显式声明的参数: {tok!r}。"
                " 请改用 HARDWARE_BACKEND / DEVICE_IDS 或 --runtime-spec。"
            )

    return validate_runtime_spec(RuntimeSpec(
        backend=backend,
        device_ids=tuple(device_ids),
        mounts=tuple(mounts),
        env=tuple(env_pairs),
        env_names=tuple(env_names),
        shm_size=shm_size,
        ipc=ipc,
        user=user,
        group_add=tuple(group_add),
    ))


def to_docker_run_argv(spec: RuntimeSpec, redact_env: bool = False) -> List[str]:
    """将已校验的 RuntimeSpec 转为确定性 Docker run 参数数组（绝无 eval）。"""
    validate_runtime_spec(spec)
    bdef = BACKEND_DEFS[spec.backend]
    argv: List[str] = []

    if spec.runtime_name:
        argv.extend(["--runtime", spec.runtime_name])
    elif bdef.get("runtime"):
        argv.extend(["--runtime", bdef["runtime"]])

    if spec.backend == "nvidia" and spec.device_ids:
        if list(spec.device_ids) == ["all"]:
            argv.extend(["--gpus", "all"])
        else:
            # 单个 argv 元素保留 CSV 顺序，无需额外 shell 引号
            argv.extend(["--gpus", f"device={','.join(spec.device_ids)}"])
    else:
        vis_env = spec.visible_env_name or bdef.get("visible_env")
        if vis_env and spec.device_ids:
            val = "<REDACTED>" if redact_env else ",".join(spec.device_ids)
            argv.extend(["-e", f"{vis_env}={val}"])
        if spec.mapping_mode == "device" or (spec.mapping_mode == "auto" and spec.devices):
            for dev in spec.devices:
                argv.extend(["--device", dev])
            for ctrl in spec.control_devices:
                argv.extend(["--device", ctrl])
            if not spec.devices and bdef.get("device_prefix") and spec.device_ids:
                for did in spec.device_ids:
                    argv.extend(["--device", f"{bdef['device_prefix']}{did}"])
                for ctrl in bdef.get("control_devices", ()):
                    argv.extend(["--device", ctrl])

    for g in spec.group_add:
        argv.extend(["--group-add", g])
    if spec.user:
        argv.extend(["--user", spec.user])
    if spec.shm_size:
        argv.extend(["--shm-size", spec.shm_size])
    if spec.ipc:
        argv.extend(["--ipc", spec.ipc])
    if spec.cpus:
        argv.extend(["--cpus", str(spec.cpus)])
    if spec.memory:
        argv.extend(["--memory", str(spec.memory)])
    if spec.cpuset_cpus:
        argv.extend(["--cpuset-cpus", spec.cpuset_cpus])
    if spec.cpuset_mems:
        argv.extend(["--cpuset-mems", spec.cpuset_mems])
    for ul in spec.ulimits:
        argv.extend(["--ulimit", ul])
    for p in spec.ports:
        argv.extend(["-p", p])
    for m in spec.mounts:
        argv.extend(["-v", m.to_docker_arg()])
    for k, v in spec.env:
        argv.extend(["-e", f"{k}={'<REDACTED>' if redact_env else v}"])
    for name in spec.env_names:
        argv.extend(["-e", name])
    return argv


def load_runtime_spec_json(path: str) -> RuntimeSpec:
    """从受限本地 JSON 文件加载并校验 RuntimeSpec。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    allowed_keys = {
        "backend", "device_ids", "mapping_mode", "runtime_name", "visible_env_name",
        "devices", "control_devices", "group_add", "mounts", "env", "env_names",
        "ports", "user", "shm_size", "ipc", "cpus", "memory", "cpuset_cpus",
        "cpuset_mems", "ulimits", "allow_host_ipc", "allow_custom_devices",
        "expected_device_count",
    }
    unknown = sorted(set(data.keys()) - allowed_keys)
    if unknown:
        raise RuntimeSpecError(f"runtime.json 含未知字段: {unknown}")
    mounts = tuple(
        MountSpec(source=m["source"], target=m["target"], readonly=bool(m.get("readonly", True)))
        for m in data.get("mounts", [])
    )
    env_raw = data.get("env", {})
    if isinstance(env_raw, dict):
        env_pairs = tuple((str(k), str(v)) for k, v in env_raw.items())
    else:
        env_pairs = tuple((str(item[0]), str(item[1])) for item in env_raw)
    spec = RuntimeSpec(
        backend=data.get("backend", "cpu"),
        device_ids=parse_device_ids(data.get("device_ids", ())),
        mapping_mode=data.get("mapping_mode", "auto"),
        runtime_name=data.get("runtime_name"),
        visible_env_name=data.get("visible_env_name"),
        devices=tuple(data.get("devices", ())),
        control_devices=tuple(data.get("control_devices", ())),
        group_add=tuple(str(g) for g in data.get("group_add", ())),
        mounts=mounts,
        env=env_pairs,
        env_names=tuple(data.get("env_names", ())),
        ports=tuple(data.get("ports", ())),
        user=data.get("user"),
        shm_size=data.get("shm_size"),
        ipc=data.get("ipc"),
        cpus=data.get("cpus"),
        memory=data.get("memory"),
        cpuset_cpus=data.get("cpuset_cpus"),
        cpuset_mems=data.get("cpuset_mems"),
        ulimits=tuple(data.get("ulimits", ())),
        allow_host_ipc=bool(data.get("allow_host_ipc", False)),
        allow_custom_devices=bool(data.get("allow_custom_devices", False)),
        expected_device_count=data.get("expected_device_count"),
    )
    return validate_runtime_spec(spec)


def diff_runtime_specs(a: RuntimeSpec, b: RuntimeSpec, ignore_fields: Sequence[str] = ("ports",)) -> dict:
    """语义比较两份 RuntimeSpec，用于校验 verify / start / bench 资源一致。"""
    da = asdict(a)
    db = asdict(b)
    diffs = {}
    for k in sorted(set(da.keys()) | set(db.keys())):
        if k in ignore_fields:
            continue
        if da.get(k) != db.get(k):
            diffs[k] = {"a": da.get(k), "b": db.get(k)}
    return diffs


def main(argv=None):
    parser = argparse.ArgumentParser(description="kiln-pack RuntimeSpec 校验与 dry-run")
    parser.add_argument("--runtime-spec", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        spec = load_runtime_spec_json(args.runtime_spec)
        out = {
            "backend": spec.backend,
            "evidence_level": BACKEND_DEFS[spec.backend]["default_evidence_level"],
            "device_ids": list(spec.device_ids),
            "docker_argv": to_docker_run_argv(spec, redact_env=True),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except RuntimeSpecError as exc:
        print(f"!! {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
