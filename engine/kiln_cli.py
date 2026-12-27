#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 分区交付薄 CLI。

子命令：
  keygen         生成测试/离线密钥（core 密钥、policy 密钥、Ed25519 签名密钥对）
  verify         只读校验相邻交付物（manifest.json 签名、摘要、兼容性、分区完整性）
  update-policy  仅更新 Policy，复用完全相同的 runtime.tar / core.kpkg / compat_id
  assemble       一次性离线预启动装配（验签 → tmpfs 检查 → 解密装配 → 输出挂载路径）
  start          离线加载 Runtime、装配并启动业务容器（密钥不进入推理进程）
  stop           停止实例并按 instance_id 清理装配目录
  cleanup        按唯一 instance_id 确定性清理装配目录
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

from assemble import assemble_bundle, cleanup_instance
from partition import (
    PartitionError,
    compute_compat_id,
    generate_signing_keypair_pem,
    generate_symmetric_key_b64,
    load_key_from_source,
    update_policy_only,
    verify_delivery_bundle,
)


def _write_private(path, data, mode=0o600, exclusive=True):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_symlink():
        raise PartitionError(f"拒绝写入符号链接: {p}")
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    try:
        fd = os.open(str(p), flags, mode)
    except FileExistsError:
        raise PartitionError(f"拒绝覆盖已存在的密钥文件: {p}（请先移走或指定新的 --out-dir）") from None
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


def _cmd_keygen(args):
    out = Path(args.out_dir)
    if out.is_symlink():
        raise PartitionError(f"输出目录不能是符号链接: {out}")
    out.mkdir(parents=True, exist_ok=True)
    targets = (
        "core.key",
        "policy.key",
        "manifest_signing_private.pem",
        "manifest_trusted_public.pem",
    )
    existing = [name for name in targets if (out / name).exists() or (out / name).is_symlink()]
    if existing:
        raise PartitionError(
            f"输出目录已存在密钥文件，拒绝覆盖: {', '.join(existing)}（请指定新的 --out-dir）"
        )
    priv_pem, pub_pem = generate_signing_keypair_pem()
    _write_private(out / "core.key", generate_symmetric_key_b64() + "\n", 0o600, exclusive=True)
    _write_private(out / "policy.key", generate_symmetric_key_b64() + "\n", 0o600, exclusive=True)
    _write_private(out / "manifest_signing_private.pem", priv_pem, 0o600, exclusive=True)
    _write_private(out / "manifest_trusted_public.pem", pub_pem, 0o644, exclusive=True)
    print(f"已生成离线密钥材料到: {out}（私钥与对称密钥权限 0600，请妥善独立保管，勿提交至 Git）")
    return 0


def _cmd_verify(args):
    pub_pem = Path(args.trusted_pubkey).read_bytes()
    manifest = verify_delivery_bundle(
        delivery_dir=args.delivery_dir,
        trusted_public_key_pem=pub_pem,
        expected_compat_id=args.compat_id,
        expected_image_id=args.image_id,
    )
    print(json.dumps({
        "status": "PASS",
        "app_name": manifest["app_name"],
        "version": manifest["version"],
        "profile": manifest["profile"],
        "compat_id": manifest["compat_id"],
        "has_policy": manifest["has_policy"],
        "runtime_sha256": manifest["partitions"]["runtime"]["sha256"],
        "core_sha256": manifest["partitions"]["core"]["sha256"],
        "policy_sha256": (
            manifest["partitions"]["policy"]["sha256"]
            if manifest["has_policy"] and manifest["partitions"]["policy"]
            else None
        ),
    }, ensure_ascii=False, indent=2))
    return 0


def _parse_policy_file_spec(spec):
    """解析 update-policy 的 --policy-file 参数，禁止隐式 basename 丢弃子目录路径。"""
    if "=" in spec:
        rel, src = spec.split("=", 1)
        rel = rel.strip().replace("\\", "/").lstrip("./")
        if not rel:
            raise PartitionError(f"--policy-file 目标相对路径为空: {spec!r}")
        return rel, src
    if os.path.sep in spec or "/" in spec or "\\" in spec:
        raise PartitionError(
            f"--policy-file 含目录路径时必须显式指定 rel=abs_path（防止 configs/x.yaml 被截断为 x.yaml）: {spec!r}"
        )
    return os.path.basename(spec), spec


def _load_policy_validator(spec):
    """加载显式声明的策略校验器（格式: /path/to/file.py:func 或 module:func），仅用于可信更新侧。"""
    if not spec:
        return None
    if ":" not in spec:
        raise PartitionError(f"--policy-validator 必须是 path_or_module:callable 格式: {spec!r}")
    target, func_name = spec.rsplit(":", 1)
    if not func_name:
        raise PartitionError(f"--policy-validator 缺少函数名: {spec!r}")
    import importlib
    import importlib.util
    if target.endswith(".py") or os.sep in target or "/" in target:
        p = Path(target)
        if not p.is_file():
            raise PartitionError(f"--policy-validator 文件不存在: {target}")
        mod_spec = importlib.util.spec_from_file_location("_kiln_policy_validator", str(p))
        if mod_spec is None or mod_spec.loader is None:
            raise PartitionError(f"无法加载策略校验器模块: {target}")
        mod = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(mod)
    else:
        mod = importlib.import_module(target)
    fn = getattr(mod, func_name, None)
    if not callable(fn):
        raise PartitionError(f"策略校验器不可调用: {spec!r}")
    return fn


def _cmd_update_policy(args):
    pub_pem = Path(args.trusted_pubkey).read_bytes()
    priv_pem = Path(args.signing_privkey).read_bytes()
    policy_key = load_key_from_source(
        key_file=args.policy_key_file,
        env_name="KILN_POLICY_KEY",
        label="policy_key",
    )
    entries = [_parse_policy_file_spec(spec) for spec in args.policy_file]
    validator = _load_policy_validator(args.policy_validator)
    new_manifest = update_policy_only(
        existing_delivery_dir=args.existing_dir,
        out_delivery_dir=args.out_dir,
        new_policy_entries=entries,
        policy_key=policy_key,
        private_key_pem=priv_pem,
        trusted_public_key_pem=pub_pem,
        new_version=args.version,
        expected_compat_id=args.compat_id,
        policy_validator=validator,
    )
    print(json.dumps({
        "status": "PASS",
        "version": new_manifest["version"],
        "compat_id": new_manifest["compat_id"],
        "runtime_sha256": new_manifest["partitions"]["runtime"]["sha256"],
        "core_sha256": new_manifest["partitions"]["core"]["sha256"],
        "policy_sha256": new_manifest["partitions"]["policy"]["sha256"],
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_assemble(args):
    pub_pem = Path(args.trusted_pubkey).read_bytes()
    core_key = load_key_from_source(
        key_file=args.core_key_file,
        env_name="KILN_CORE_KEY",
        label="core_key",
    )
    policy_key = None
    if args.policy_key_file or os.environ.get("KILN_POLICY_KEY"):
        policy_key = load_key_from_source(
            key_file=args.policy_key_file,
            env_name="KILN_POLICY_KEY",
            label="policy_key",
        )
    result = assemble_bundle(
        delivery_dir=args.delivery_dir,
        trusted_public_key_pem=pub_pem,
        core_key=core_key,
        policy_key=policy_key,
        base_dir=args.base_dir,
        instance_id=args.instance_id,
        public_src_dir=args.public_src_dir,
        expected_compat_id=args.compat_id,
        expected_image_id=args.image_id,
        memory_only=(not args.allow_disk),
        require_exec=(not args.allow_noexec),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_cleanup(args):
    removed = cleanup_instance(args.base_dir, args.instance_id)
    print(json.dumps({"removed": removed, "instance_id": args.instance_id}, ensure_ascii=False))
    return 0


def _docker(cmd, check=True):
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise PartitionError(
            f"docker 命令失败 ({proc.returncode}): {' '.join(cmd)}\n{(proc.stderr or proc.stdout).strip()}"
        )
    return proc


def _load_runtime_image(delivery_dir, expected_image_id):
    tar_path = os.path.join(delivery_dir, "runtime.tar")
    loaded = _docker(["docker", "load", "-i", tar_path])
    image_id = expected_image_id
    inspect = _docker(["docker", "image", "inspect", "--format", "{{.Id}}", image_id], check=False)
    if inspect.returncode != 0:
        # docker load 可能只给出 tag；再按清单中的 image_id 解析一次
        raise PartitionError(
            f"已加载 runtime.tar，但找不到清单中的镜像 ID {expected_image_id}。"
            f" load 输出: {(loaded.stdout or loaded.stderr).strip()}"
        )
    got = inspect.stdout.strip()
    if got != expected_image_id and not got.endswith(expected_image_id.replace("sha256:", "")):
        # Docker 有时返回带 sha256: 前缀的完整 ID
        if expected_image_id not in got and got not in expected_image_id:
            raise PartitionError(f"已加载镜像 ID 与清单不符: {got} vs {expected_image_id}")
    return got or expected_image_id


def _extract_public_app(image_id, dest):
    os.makedirs(dest, exist_ok=True)
    proc = subprocess.run(
        ["docker", "run", "--rm", "--user", "0", "--network", "none", "--entrypoint", "tar", image_id, "-C", "/app", "-cf", "-", "."],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise PartitionError(f"导出 Runtime 公开文件失败: {proc.stderr.decode('utf-8', 'replace').strip()}")
    extract = subprocess.run(["tar", "-xf", "-", "-C", dest], input=proc.stdout, check=False, capture_output=True)
    if extract.returncode != 0:
        raise PartitionError(f"解开 Runtime 公开文件失败: {extract.stderr.decode('utf-8', 'replace').strip()}")


def _build_runtime_spec(args):
    from runtime_spec import (
        RuntimeSpec,
        RuntimeSpecError,
        load_runtime_spec_json,
        parse_device_ids,
        to_docker_run_argv,
        validate_runtime_spec,
    )
    if args.runtime_spec:
        spec = load_runtime_spec_json(args.runtime_spec)
    else:
        spec = RuntimeSpec(
            backend=args.backend or "cpu",
            device_ids=parse_device_ids(args.device_ids) if args.device_ids else (),
        )
    if args.backend and args.runtime_spec:
        spec = RuntimeSpec(
            **{**spec.__dict__, "backend": args.backend}
        )
    if args.device_ids and args.runtime_spec:
        spec = RuntimeSpec(
            **{**spec.__dict__, "device_ids": parse_device_ids(args.device_ids)}
        )
    try:
        validate_runtime_spec(spec)
    except RuntimeSpecError as exc:
        raise PartitionError(f"硬件/运行时配置无效: {exc}") from None
    return spec, to_docker_run_argv


def _compose_docker_run(spec, to_docker_run_argv, image, name, detach, rm, ports, env_list, volumes, labels, redact_env=False):
    argv = ["docker", "run", "--name", name]
    argv.append("-d" if detach else "--rm")
    for k, v in (labels or {}).items():
        argv.extend(["--label", f"{k}={v}"])
    argv.extend(to_docker_run_argv(spec, redact_env=redact_env))
    for p in ports or ():
        argv.extend(["-p", p])
    for vol in volumes or ():
        argv.extend(["-v", vol])
    for kv in env_list or ():
        if redact_env and "=" in kv:
            ek, _ev = kv.split("=", 1)
            argv.extend(["-e", f"{ek}=<REDACTED>"])
        else:
            argv.extend(["-e", kv])
    argv.append(image)
    return argv


def _write_json_atomic(path, obj):
    p = Path(path)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _cmd_start(args):
    delivery_dir = os.path.realpath(args.delivery_dir)
    pinned_stat = os.stat(delivery_dir)
    pinned_manifest_bytes = (Path(delivery_dir) / "manifest.json").read_bytes()
    pub_pem = Path(args.trusted_pubkey).read_bytes()
    manifest = verify_delivery_bundle(
        delivery_dir,
        pub_pem,
        expected_compat_id=args.compat_id,
        expected_image_id=args.image_id,
    )
    spec, to_docker_run_argv = _build_runtime_spec(args)
    instance_id = args.instance_id or f"run-{os.getpid()}"
    cname = args.name or f"kiln-{manifest['app_name']}-{instance_id}"

    # 干跑模式：不加载镜像、不解密、不调 Docker，直接输出脱敏 argv 与 RuntimeSpec 摘要
    if args.dry_run:
        fake_mounts = [
            f"/run/kiln-inst-{instance_id}/app:/app:ro",
        ]
        if manifest.get("has_policy"):
            fake_mounts.append(f"/run/kiln-inst-{instance_id}/policy:/run/kiln-policy:ro")
        fake_mounts.extend(args.volume or [])
        fake_env = [
            "KILN_DELIVERY_MODE=partitioned",
            "KILN_CONFIG_ENCRYPT=on" if manifest.get("has_policy") else "KILN_CONFIG_ENCRYPT=off",
        ]
        if manifest.get("has_policy"):
            fake_env.extend(["KILN_POLICY_DIR=/run/kiln-policy", "KILN_REQUIRE_POLICY=1"])
        fake_env.extend(args.env or [])
        base_argv = _compose_docker_run(
            spec,
            to_docker_run_argv,
            image=manifest["image_id"],
            name=cname,
            detach=bool(args.detach),
            rm=(not args.detach),
            ports=(args.port,) if args.port else (),
            env_list=fake_env,
            volumes=fake_mounts,
            labels={
                "kiln.managed": "1",
                "kiln.instance_id": instance_id,
                "kiln.app": manifest["app_name"],
            },
            redact_env=True,
        )
        print(json.dumps({
            "status": "dry_run",
            "container": cname,
            "instance_id": instance_id,
            "backend": spec.backend,
            "device_ids": list(spec.device_ids),
            "argv": base_argv,
        }, ensure_ascii=False, indent=2))
        return 0

    image_id = _load_runtime_image(delivery_dir, manifest["image_id"])
    core_key = load_key_from_source(
        key_file=args.core_key_file, env_name="KILN_CORE_KEY", label="core_key"
    )
    policy_key = None
    if manifest.get("has_policy"):
        policy_key = load_key_from_source(
            key_file=args.policy_key_file, env_name="KILN_POLICY_KEY", label="policy_key"
        )

    memory_only = not args.allow_disk
    if args.base_dir:
        base_dir = args.base_dir
    elif os.path.isdir("/dev/shm"):
        base_dir = "/dev/shm"
    elif args.allow_disk:
        base_dir = tempfile.gettempdir()
        print("[kiln] 未找到 /dev/shm，已按 --allow-disk 把装配目录放到普通临时盘。", file=sys.stderr)
    else:
        raise PartitionError(
            "当前环境没有 /dev/shm，拒绝静默把装配结果写到普通磁盘。"
            " 开发机请显式传入 --allow-disk，生产环境请提供可执行 tmpfs。"
        )

    def _assert_pinned_delivery_unchanged():
        try:
            cur_stat = os.stat(delivery_dir)
            cur_manifest_bytes = (Path(delivery_dir) / "manifest.json").read_bytes()
        except OSError as exc:
            raise PartitionError(f"交付目录在启动过程中不可访问，已中止: {exc}") from None
        if (
            (cur_stat.st_dev, cur_stat.st_ino) != (pinned_stat.st_dev, pinned_stat.st_ino)
            or cur_manifest_bytes != pinned_manifest_bytes
        ):
            raise PartitionError("检测到交付目录在启动过程中被切换，已中止以避免混装不同版本")

    # P03: 加载镜像后、提取公开文件前与装配前后均核对固定代次未被切换（防止 1.0.0 -> 1.0.1 静默混装）
    _assert_pinned_delivery_unchanged()

    public_tmp = tempfile.mkdtemp(prefix="kiln-public-")
    try:
        _extract_public_app(image_id, public_tmp)
        _assert_pinned_delivery_unchanged()
        assembled = assemble_bundle(
            delivery_dir=delivery_dir,
            trusted_public_key_pem=pub_pem,
            core_key=core_key,
            policy_key=policy_key,
            base_dir=base_dir,
            instance_id=instance_id,
            public_src_dir=public_tmp,
            expected_compat_id=manifest["compat_id"],
            expected_image_id=manifest["image_id"],
            memory_only=memory_only,
            require_exec=True,
        )
        _assert_pinned_delivery_unchanged()
    finally:
        shutil.rmtree(public_tmp, ignore_errors=True)

    run_env = [
        "KILN_DELIVERY_MODE=partitioned",
        "KILN_CONFIG_ENCRYPT=on" if manifest.get("has_policy") else "KILN_CONFIG_ENCRYPT=off",
    ]
    run_vols = [f"{assembled['app_dir']}:/app:ro"]
    if assembled.get("policy_dir"):
        run_vols.append(f"{assembled['policy_dir']}:/run/kiln-policy:ro")
        run_env.extend(["KILN_POLICY_DIR=/run/kiln-policy", "KILN_REQUIRE_POLICY=1"])
    run_env.extend(args.env or [])
    run_vols.extend(args.volume or [])

    run_cmd = _compose_docker_run(
        spec,
        to_docker_run_argv,
        image=image_id,
        name=cname,
        detach=bool(args.detach),
        rm=(not args.detach),
        ports=(args.port,) if args.port else (),
        env_list=run_env,
        volumes=run_vols,
        labels={
            "kiln.managed": "1",
            "kiln.instance_id": instance_id,
            "kiln.app": manifest["app_name"],
        },
        redact_env=False,
    )

    meta = {
        "container": cname,
        "container_id": None,
        "instance_id": instance_id,
        "base_dir": base_dir,
        "image_id": image_id,
        "backend": spec.backend,
        "device_ids": list(spec.device_ids),
        "app_dir": assembled["app_dir"],
        "policy_dir": assembled.get("policy_dir"),
    }
    meta_path = os.path.join(assembled["instance_dir"], "start-meta.json")
    _write_json_atomic(meta_path, meta)

    if args.detach:
        proc = subprocess.run(run_cmd, check=False, capture_output=True, text=True)
        if proc.returncode != 0:
            cleanup_instance(base_dir, instance_id)
            detail = (proc.stderr or proc.stdout or "").strip()
            raise PartitionError(f"启动容器失败（码 {proc.returncode}）{(': ' + detail) if detail else ''}")
        cid = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else None
        meta["container_id"] = cid
        _write_json_atomic(meta_path, meta)
        print(json.dumps({"status": "started", **meta}, ensure_ascii=False, indent=2))
        return 0

    import signal as _signal
    child = subprocess.Popen(run_cmd)
    def _forward(signum, _frame):
        if child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass
    old_int = _signal.signal(_signal.SIGINT, _forward)
    old_term = _signal.signal(_signal.SIGTERM, _forward)
    try:
        return child.wait()
    finally:
        _signal.signal(_signal.SIGINT, old_int)
        _signal.signal(_signal.SIGTERM, old_term)
        if child.poll() is None:
            subprocess.run(["docker", "stop", "-t", "10", cname], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cleanup_instance(base_dir, instance_id)


def _inspect_container_ownership(name):
    proc = subprocess.run(
        [
            "docker", "inspect", "-f",
            '{{.Id}}\t{{index .Config.Labels "kiln.managed"}}\t{{index .Config.Labels "kiln.instance_id"}}\t'
            '{{range .Mounts}}{{.Destination}}={{.Source}};{{end}}',
            name,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    parts = (proc.stdout or "").strip().split("\t", 3)
    if len(parts) < 4:
        return None
    cid, managed, label_inst, mounts_raw = parts
    found_base, found_inst = None, (label_inst or None)
    for item in mounts_raw.split(";"):
        if "=" not in item:
            continue
        dest, source = item.split("=", 1)
        if dest != "/app" or not source:
            continue
        inst_dir = os.path.dirname(os.path.abspath(source))
        base_name = os.path.basename(inst_dir)
        if base_name.startswith("kiln-inst-"):
            found_base = os.path.dirname(inst_dir)
            found_inst = found_inst or base_name[len("kiln-inst-"):]
            break
    return {
        "container_id": cid or None,
        "managed": (managed == "1"),
        "instance_id": found_inst,
        "base_dir": found_base,
    }


def _cmd_stop(args):
    import fcntl

    base_dir = args.base_dir
    instance_id = args.instance_id
    errors = []
    target_id = args.name
    lock_fd = None
    try:
        if args.name:
            info = _inspect_container_ownership(args.name)
            if info is None:
                errors.append(f"无法 inspect 容器 {args.name}（可能不存在或 Docker 异常），保留装配目录与恢复记录")
            else:
                if args.instance_id and info["instance_id"] and info["instance_id"] != args.instance_id:
                    raise PartitionError(
                        f"容器 {args.name} 归属 instance_id={info['instance_id']}，与请求 {args.instance_id} 不符，拒绝停止"
                    )
                if not info["managed"]:
                    errors.append(f"容器 {args.name} 缺少受管标签 kiln.managed=1，拒绝清理")
                base_dir = base_dir or info["base_dir"]
                instance_id = instance_id or info["instance_id"]
                if info["container_id"]:
                    target_id = info["container_id"]
                if base_dir and instance_id and not errors:
                    lock_path = os.path.join(os.path.abspath(base_dir), f".kiln-lock-{instance_id}")
                    if os.path.isdir(os.path.abspath(base_dir)):
                        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            errors.append(f"实例 {instance_id} 正被其他操作占用锁，拒绝并发停止/清理")
                if not errors:
                    stop_proc = subprocess.run(
                        ["docker", "stop", "-t", str(args.timeout), target_id],
                        check=False, capture_output=True, text=True,
                    )
                    if stop_proc.returncode != 0:
                        detail = (stop_proc.stderr or stop_proc.stdout or "").strip()
                        errors.append(f"docker stop 失败（rc={stop_proc.returncode}）: {detail}")
                    rm_proc = subprocess.run(
                        ["docker", "rm", "-fv", target_id],
                        check=False, capture_output=True, text=True,
                    )
                    if rm_proc.returncode != 0:
                        detail = (rm_proc.stderr or rm_proc.stdout or "").strip()
                        errors.append(f"docker rm 失败（rc={rm_proc.returncode}）: {detail}")
        elif base_dir and instance_id:
            lock_path = os.path.join(os.path.abspath(base_dir), f".kiln-lock-{instance_id}")
            if os.path.isdir(os.path.abspath(base_dir)):
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    errors.append(f"实例 {instance_id} 正被其他操作占用锁，拒绝并发清理")
        removed = False
        if not errors and base_dir and instance_id:
            try:
                removed = cleanup_instance(base_dir, instance_id)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"清理装配目录失败: {exc}")
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)
    if errors:
        print(json.dumps({
            "status": "ERROR",
            "name": args.name,
            "instance_id": instance_id,
            "cleaned": False,
            "errors": errors,
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps({
        "status": "stopped",
        "name": args.name,
        "instance_id": instance_id,
        "cleaned": removed,
    }, ensure_ascii=False))
    return 0


def _cmd_gc(args):
    """安全回收确认已退出（exited/dead）的装配目录；跳过 created、pending、锁占用或无法确认状态。"""
    import fcntl

    base_dir = os.path.abspath(args.base_dir)
    if not os.path.isdir(base_dir):
        raise PartitionError(f"装配基础目录不存在: {base_dir}")
    removed = []
    skipped = []
    for entry in sorted(os.scandir(base_dir), key=lambda e: e.name):
        if not entry.is_dir(follow_symlinks=False) or not entry.name.startswith("kiln-inst-"):
            continue
        inst_id = entry.name[len("kiln-inst-"):]
        lock_path = os.path.join(base_dir, f".kiln-lock-{inst_id}")
        lock_fd = None
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                skipped.append({"instance_id": inst_id, "reason": "instance lock held"})
                continue
            meta_path = os.path.join(entry.path, "start-meta.json")
            if not os.path.isfile(meta_path):
                skipped.append({"instance_id": inst_id, "reason": "no start-meta.json"})
                continue
            try:
                meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                skipped.append({"instance_id": inst_id, "reason": f"bad meta: {exc}"})
                continue
            # P05: container_id 为 null 说明尚在预启动窗口（docker run 未返回），绝不删除
            if "container_id" in meta and not meta.get("container_id"):
                skipped.append({"instance_id": inst_id, "reason": "pending launch (container_id is null)"})
                continue
            target = meta.get("container_id") or meta.get("container")
            if not target:
                skipped.append({"instance_id": inst_id, "reason": "missing container id/name"})
                continue
            insp = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", target],
                check=False, capture_output=True, text=True,
            )
            if insp.returncode != 0:
                skipped.append({"instance_id": inst_id, "reason": f"inspect failed (rc={insp.returncode})"})
                continue
            is_running_raw = (insp.stdout or "").strip()
            if is_running_raw == "true":
                skipped.append({"instance_id": inst_id, "reason": "still running"})
                continue
            if is_running_raw != "false":
                skipped.append({"instance_id": inst_id, "reason": f"unexpected Running state: {is_running_raw!r}"})
                continue
            # P04: 进一步核对容器生命周期状态，created/paused/restarting 均跳过，仅 exited/dead 可回收
            insp_st = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Status}}", target],
                check=False, capture_output=True, text=True,
            )
            if insp_st.returncode != 0:
                skipped.append({"instance_id": inst_id, "reason": f"inspect status failed (rc={insp_st.returncode})"})
                continue
            status = (insp_st.stdout or "").strip().lower()
            if status not in ("exited", "dead"):
                skipped.append({"instance_id": inst_id, "reason": f"container state={status or 'unknown'}"})
                continue
            if cleanup_instance(base_dir, inst_id):
                removed.append(inst_id)
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(lock_fd)
    print(json.dumps({"removed": removed, "skipped": skipped}, ensure_ascii=False, indent=2))
    return 0


def _cmd_compat_id(args):
    print(compute_compat_id(
        arch=args.arch,
        python_version=args.python_version,
        soabi=args.soabi,
        framework=args.framework,
    ))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="kiln-pack 分区交付 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="生成独立测试密钥材料")
    p_kg.add_argument("--out-dir", required=True)
    p_kg.set_defaults(func=_cmd_keygen)

    p_v = sub.add_parser("verify", help="只读校验分区交付目录")
    p_v.add_argument("delivery_dir")
    p_v.add_argument("--trusted-pubkey", required=True)
    p_v.add_argument("--compat-id", default=None)
    p_v.add_argument("--image-id", default=None)
    p_v.set_defaults(func=_cmd_verify)

    p_up = sub.add_parser("update-policy", help="仅更新 Policy，复用 Runtime/Core")
    p_up.add_argument("--existing-dir", required=True)
    p_up.add_argument("--out-dir", required=True)
    p_up.add_argument("--policy-file", action="append", required=True, help="rel=abs_path 或根级文件名")
    p_up.add_argument("--policy-key-file", default=None)
    p_up.add_argument("--signing-privkey", required=True)
    p_up.add_argument("--trusted-pubkey", required=True)
    p_up.add_argument("--version", default=None)
    p_up.add_argument("--compat-id", default=None)
    p_up.add_argument("--policy-validator", default=None, help="可选候选策略校验器（path_or_module:callable）")
    p_up.set_defaults(func=_cmd_update_policy)

    p_a = sub.add_parser("assemble", help="一次性离线预启动装配")
    p_a.add_argument("delivery_dir")
    p_a.add_argument("--trusted-pubkey", required=True)
    p_a.add_argument("--core-key-file", default=None)
    p_a.add_argument("--policy-key-file", default=None)
    p_a.add_argument("--base-dir", default=None)
    p_a.add_argument("--instance-id", default=None)
    p_a.add_argument("--public-src-dir", default=None)
    p_a.add_argument("--compat-id", default=None)
    p_a.add_argument("--image-id", default=None)
    p_a.add_argument("--allow-disk", action="store_true")
    p_a.add_argument("--allow-noexec", action="store_true")
    p_a.set_defaults(func=_cmd_assemble)

    p_c = sub.add_parser("cleanup", help="按 instance_id 确定性清理装配目录")
    p_c.add_argument("--base-dir", required=True)
    p_c.add_argument("--instance-id", required=True)
    p_c.set_defaults(func=_cmd_cleanup)

    p_gc = sub.add_parser("gc", help="回收已退出或不存在容器对应的装配目录")
    p_gc.add_argument("--base-dir", required=True)
    p_gc.set_defaults(func=_cmd_gc)

    p_start = sub.add_parser("start", help="离线加载、装配并启动分区交付")
    p_start.add_argument("delivery_dir")
    p_start.add_argument("--trusted-pubkey", required=True)
    p_start.add_argument("--core-key-file", default=None)
    p_start.add_argument("--policy-key-file", default=None)
    p_start.add_argument("--base-dir", default=None)
    p_start.add_argument("--instance-id", default=None)
    p_start.add_argument("--compat-id", default=None)
    p_start.add_argument("--image-id", default=None)
    p_start.add_argument("--name", default=None)
    p_start.add_argument("--port", default=None, help="例如 127.0.0.1:18000:8000")
    p_start.add_argument("--detach", action="store_true")
    p_start.add_argument("--allow-disk", action="store_true")
    p_start.add_argument("--runtime-spec", default=None, help="硬件/运行时 JSON 配置文件")
    p_start.add_argument("--backend", default=None, help="cpu|nvidia|ascend|kunlun|mthreads|metax|generic")
    p_start.add_argument("--device-ids", default=None, help="有序设备 ID 列表，例如 2,3 或 0")
    p_start.add_argument("--dry-run", action="store_true", help="仅校验并输出脱敏 docker run argv，不执行")
    p_start.add_argument("-e", "--env", action="append", default=[])
    p_start.add_argument("-v", "--volume", action="append", default=[])
    p_start.set_defaults(func=_cmd_start)

    p_stop = sub.add_parser("stop", help="停止实例并清理装配目录")
    p_stop.add_argument("--name", default=None)
    p_stop.add_argument("--base-dir", default=None)
    p_stop.add_argument("--instance-id", default=None)
    p_stop.add_argument("--timeout", type=int, default=30)
    p_stop.set_defaults(func=_cmd_stop)

    p_cid = sub.add_parser("compat-id", help="计算确定性兼容标识")
    p_cid.add_argument("--arch", default=None)
    p_cid.add_argument("--python-version", default=None)
    p_cid.add_argument("--soabi", default=None)
    p_cid.add_argument("--framework", default="generic")
    p_cid.set_defaults(func=_cmd_compat_id)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except PartitionError as exc:
        print(f"!! {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
