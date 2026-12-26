#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 一次性离线装配模块（启动前执行，零常驻进程，零热路径开销）。

流程：
  1. 校验 manifest.json 的 Ed25519 签名、兼容标识、镜像 ID 及各分区密文摘要；
  2. 检查目标挂载目录（tmpfs 类型、noexec 挂载选项、剩余空间、UID/GID 写权限）；
     若要求 memory_only=True 而条件不满足，明确报错，绝不静默写到普通磁盘；
  3. 认证解密 Core（.so）和可选 Policy（配置）到受控的实例专属目录；
  4. 保留公开入口、__init__.py、.kiln 与 Core .so 的原相对路径，供标准 Python import 直接加载；
  5. 启动失败或异常退出时自动回收本次实例目录；提供确定性 cleanup(base_dir, instance_id)。
  6. 装配完成后退出，业务进程作为 PID 1 正常启动，推理热路径新增保护操作数为 0。
"""
import os
import re
import shutil
import stat
import sys
import uuid
from pathlib import Path

from partition import (
    PartitionError,
    unpack_kpkg_bytes,
    verify_delivery_bundle,
)

INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def check_mount_suitability(
    target_dir,
    required_bytes=0,
    memory_only=True,
    require_exec=True,
    mounts_file="/proc/mounts",
):
    """检查装配目标目录的文件系统类型、挂载选项（noexec）、剩余空间与可写性。"""
    if not os.path.isdir(target_dir):
        raise PartitionError(f"装配基础目录不存在: {target_dir}")
    real = os.path.realpath(target_dir)
    if not os.access(real, os.W_OK | os.X_OK):
        raise PartitionError(f"当前用户对装配目录无写/执行权限: {real}")

    if memory_only or require_exec:
        best_mount = ""
        best_fstype = None
        best_opts = set()
        if os.path.isfile(mounts_file):
            with open(mounts_file, encoding="utf-8", errors="replace") as f:
                for line in f:
                    fields = line.split()
                    if len(fields) < 4:
                        continue
                    mount = fields[1].replace("\\040", " ")
                    inside = real == mount or real.startswith(mount.rstrip("/") + "/")
                    if inside and len(mount) >= len(best_mount):
                        best_mount = mount
                        best_fstype = fields[2]
                        best_opts = set(fields[3].split(","))
        if memory_only and best_fstype != "tmpfs":
            raise PartitionError(
                f"目标要求仅使用内存文件系统（tmpfs），但 {real} 实际为 {best_fstype!r}，拒绝静默写到磁盘"
            )
        if require_exec and "noexec" in best_opts:
            raise PartitionError(
                f"装配目录 {real} 挂载带有 noexec，无法直接映射加载 Core .so 扩展"
            )

    if required_bytes > 0:
        st = os.statvfs(real)
        free_bytes = st.f_bavail * st.f_frsize
        if free_bytes < required_bytes:
            raise PartitionError(
                f"装配目录剩余空间不足: 可用 {free_bytes} 字节 < 需要 {required_bytes} 字节"
            )
    return True


def _write_file_atomic(dest_path, data, mode, dir_mode=0o700):
    os.makedirs(os.path.dirname(dest_path), mode=dir_mode, exist_ok=True)
    fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _apply_runtime_ownership(inst_dir, runtime_uid, runtime_gid, use_group_read=False):
    """确保容器 RUNTIME_UID/RUNTIME_GID 对装配目录具备最小必要读/执行权限。"""
    euid = os.geteuid()
    if euid == 0:
        for dirpath, dirnames, filenames in os.walk(inst_dir):
            os.chown(dirpath, runtime_uid, runtime_gid)
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                if not os.path.islink(p):
                    os.chown(p, runtime_uid, runtime_gid)
        return
    if use_group_read:
        for dirpath, dirnames, filenames in os.walk(inst_dir):
            os.chown(dirpath, -1, runtime_gid)
            st = os.lstat(dirpath)
            os.chmod(dirpath, (st.st_mode & 0o777) | 0o050)
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                if not os.path.islink(p):
                    os.chown(p, -1, runtime_gid)
                    fst = os.lstat(p)
                    os.chmod(p, (fst.st_mode & 0o777) | 0o040)


def _resolve_permission_strategy(runtime_uid, runtime_gid):
    """返回 ('match'|'chown_all'|'group_read') 或在 Linux 上无权限时明确报错。"""
    if runtime_uid is None:
        return "match"
    if sys.platform == "darwin":
        # macOS Docker Desktop 通过虚拟机层映射 bind-mount 权限，保持宿主最小权限即可
        return "match"
    runtime_uid = int(runtime_uid)
    runtime_gid = int(runtime_gid if runtime_gid is not None else runtime_uid)
    euid = os.geteuid()
    if euid == runtime_uid:
        return "match"
    if euid == 0:
        return "chown_all"
    user_groups = set(os.getgroups()) | {os.getegid()}
    if runtime_gid in user_groups:
        return "group_read"
    raise PartitionError(
        f"当前宿主 UID={euid} 与容器目标 RUNTIME_UID={runtime_uid} 不匹配，且不在目标 GID={runtime_gid} 组内，"
        "无法为装配目录设置最小读取权限（避免容器在 Linux 上 EACCES 启动失败）。"
        f" 请使用 UID={runtime_uid} 或 root 运行 start，或将宿主用户加入 GID={runtime_gid}。"
    )


def validate_instance_id(instance_id):
    if not instance_id or not INSTANCE_ID_RE.match(instance_id):
        raise PartitionError(f"非法 instance_id: {instance_id!r}")
    return instance_id


def assemble_bundle(
    delivery_dir,
    trusted_public_key_pem,
    core_key,
    policy_key=None,
    base_dir=None,
    instance_id=None,
    public_src_dir=None,
    expected_compat_id=None,
    expected_image_id=None,
    memory_only=True,
    require_exec=True,
    mounts_file="/proc/mounts",
    runtime_uid=None,
    runtime_gid=None,
):
    """一次性校验、解密并装配完整应用树到实例专属目录。

    失败时自动清理本次创建的临时目录，不留残留、不影响其他实例。
    """
    instance_id = validate_instance_id(instance_id or f"kiln-{uuid.uuid4().hex[:16]}")
    if base_dir is None:
        base_dir = "/dev/shm" if os.path.isdir("/dev/shm") else "/tmp"

    manifest = verify_delivery_bundle(
        delivery_dir=delivery_dir,
        trusted_public_key_pem=trusted_public_key_pem,
        expected_compat_id=expected_compat_id,
        expected_image_id=expected_image_id,
    )

    plat = manifest.get("platform") or {}
    if runtime_uid is None and plat.get("runtime_uid") is not None:
        runtime_uid = int(plat["runtime_uid"])
    if runtime_gid is None and plat.get("runtime_gid") is not None:
        runtime_gid = int(plat["runtime_gid"])
    perm_strategy = _resolve_permission_strategy(runtime_uid, runtime_gid)
    dir_mode = 0o750 if perm_strategy == "group_read" else 0o700

    core_info = manifest["partitions"]["core"]
    has_policy = bool(manifest.get("has_policy", False))
    pol_info = manifest["partitions"]["policy"]
    required_bytes = core_info["size"] + (pol_info["size"] if has_policy and pol_info else 0)

    check_mount_suitability(
        target_dir=base_dir,
        required_bytes=required_bytes,
        memory_only=memory_only,
        require_exec=require_exec,
        mounts_file=mounts_file,
    )

    inst_dir = os.path.join(base_dir, f"kiln-inst-{instance_id}")
    if os.path.exists(inst_dir):
        raise PartitionError(f"实例目录已存在，拒绝覆盖: {inst_dir}")

    os.makedirs(inst_dir, mode=dir_mode)
    try:
        # 1. 解密 Core 产物（验证角色、密钥、app_name、compat_id 与摘要；Core 不绑定 version）
        core_files = unpack_kpkg_bytes(
            kpkg_path=os.path.join(delivery_dir, core_info["file"]),
            key=core_key,
            role="core",
            app_name=manifest["app_name"],
            version=manifest["version"],
            compat_id=manifest["compat_id"],
            expected_sha256=core_info["sha256"],
            expected_size=core_info["size"],
        )

        # 2. 若声明了 Policy，解密 Policy 产物（绑定 app_name、version、compat_id）
        policy_files = {}
        if has_policy:
            if policy_key is None:
                raise PartitionError("交付包包含受保护策略，必须提供 policy 密钥")
            policy_files = unpack_kpkg_bytes(
                kpkg_path=os.path.join(delivery_dir, pol_info["file"]),
                key=policy_key,
                role="policy",
                app_name=manifest["app_name"],
                version=manifest["version"],
                compat_id=manifest["compat_id"],
                expected_sha256=pol_info["sha256"],
                expected_size=pol_info["size"],
            )

        app_dir = os.path.join(inst_dir, "app")
        policy_dir = os.path.join(inst_dir, "policy")
        os.makedirs(app_dir, mode=dir_mode)
        os.makedirs(policy_dir, mode=dir_mode)

        # 3. 保留公开入口与 __init__.py（绝不让 Core 或 Policy 覆盖已有公开文件）
        if public_src_dir:
            pub_root = os.path.abspath(public_src_dir)
            for dirpath, dirnames, filenames in os.walk(pub_root):
                dirnames.sort()
                for fn in sorted(filenames):
                    src_file = os.path.join(dirpath, fn)
                    if os.path.islink(src_file) or not os.path.isfile(src_file):
                        raise PartitionError(f"公开目录中拒绝符号链接或特殊文件: {src_file}")
                    rel = os.path.relpath(src_file, pub_root)
                    dest = os.path.join(app_dir, rel)
                    with open(src_file, "rb") as f:
                        _write_file_atomic(dest, f.read(), 0o444, dir_mode=dir_mode)

        # 4. 写入 Core .so（保留原相对路径与 ABI 后缀）
        for rel, data in sorted(core_files.items()):
            dest = os.path.join(app_dir, rel)
            if os.path.exists(dest):
                raise PartitionError(f"Core 产物与公开文件发生路径冲突: {rel}")
            _write_file_atomic(dest, data, 0o555 if rel.endswith(".so") else 0o444, dir_mode=dir_mode)

        # 5. 写入 Policy 配置（默认 0600，仅共享组模式放宽为 0640 最小权限）
        policy_mode = 0o640 if perm_strategy == "group_read" else 0o600
        for rel, data in sorted(policy_files.items()):
            dest = os.path.join(policy_dir, rel)
            if os.path.exists(dest):
                raise PartitionError(f"Policy 文件发生路径冲突: {rel}")
            _write_file_atomic(dest, data, policy_mode, dir_mode=dir_mode)

        if perm_strategy in ("chown_all", "group_read") and runtime_uid is not None:
            _apply_runtime_ownership(
                inst_dir,
                int(runtime_uid),
                int(runtime_gid if runtime_gid is not None else runtime_uid),
                use_group_read=(perm_strategy == "group_read"),
            )

        return {
            "instance_id": instance_id,
            "instance_dir": inst_dir,
            "app_dir": app_dir,
            "policy_dir": policy_dir if has_policy else None,
            "core_files": sorted(core_files.keys()),
            "policy_files": sorted(policy_files.keys()),
            "compat_id": manifest["compat_id"],
            "app_name": manifest["app_name"],
            "version": manifest["version"],
            "perm_strategy": perm_strategy,
        }
    except BaseException:
        shutil.rmtree(inst_dir, ignore_errors=True)
        raise


def cleanup_instance(base_dir, instance_id):
    """按唯一 instance_id 确定性清理装配目录，绝不删除其他实例目录。"""
    instance_id = validate_instance_id(instance_id)
    inst_dir = os.path.join(base_dir, f"kiln-inst-{instance_id}")
    if not os.path.exists(inst_dir):
        return False
    # 防御符号链接替换
    if os.path.islink(inst_dir) or not os.path.isdir(inst_dir):
        raise PartitionError(f"拒绝清理非目录或符号链接: {inst_dir}")
    # 若权限被设为只读，先恢复当前用户写/执行权限以便回收
    for dirpath, dirnames, filenames in os.walk(inst_dir):
        try:
            st = os.lstat(dirpath)
            if stat.S_ISDIR(st.st_mode):
                os.chmod(dirpath, st.st_mode | 0o700)
        except OSError:
            pass
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                st = os.lstat(p)
                if not stat.S_ISLNK(st.st_mode):
                    os.chmod(p, st.st_mode | 0o200)
            except OSError:
                pass
    shutil.rmtree(inst_dir)
    return True
