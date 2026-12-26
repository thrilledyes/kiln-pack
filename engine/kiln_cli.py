#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 分区交付薄 CLI。

子命令：
  keygen         生成测试/离线密钥（core 密钥、policy 密钥、Ed25519 签名密钥对）
  verify         只读校验相邻交付物（manifest.json 签名、摘要、兼容性、分区完整性）
  update-policy  仅更新 Policy，复用完全相同的 runtime.tar / core.kpkg / compat_id
  assemble       一次性离线预启动装配（验签 → tmpfs 检查 → 解密装配 → 输出挂载路径）
  cleanup        按唯一 instance_id 确定性清理装配目录
"""
import argparse
import json
import os
import sys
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


def _write_private(path, data, mode=0o600):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8"))


def _cmd_keygen(args):
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    priv_pem, pub_pem = generate_signing_keypair_pem()
    _write_private(out / "core.key", generate_symmetric_key_b64() + "\n", 0o600)
    _write_private(out / "policy.key", generate_symmetric_key_b64() + "\n", 0o600)
    _write_private(out / "manifest_signing_private.pem", priv_pem, 0o600)
    _write_private(out / "manifest_trusted_public.pem", pub_pem, 0o644)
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


def _cmd_update_policy(args):
    pub_pem = Path(args.trusted_pubkey).read_bytes()
    priv_pem = Path(args.signing_privkey).read_bytes()
    policy_key = load_key_from_source(
        key_file=args.policy_key_file,
        env_name="KILN_POLICY_KEY",
        label="policy_key",
    )
    entries = []
    for spec in args.policy_file:
        if "=" in spec:
            rel, src = spec.split("=", 1)
        else:
            rel = os.path.basename(spec)
            src = spec
        entries.append((rel, src))
    new_manifest = update_policy_only(
        existing_delivery_dir=args.existing_dir,
        out_delivery_dir=args.out_dir,
        new_policy_entries=entries,
        policy_key=policy_key,
        private_key_pem=priv_pem,
        trusted_public_key_pem=pub_pem,
        new_version=args.version,
        expected_compat_id=args.compat_id,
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
    p_up.add_argument("--policy-file", action="append", required=True, help="rel=abs_path 或 abs_path")
    p_up.add_argument("--policy-key-file", default=None)
    p_up.add_argument("--signing-privkey", required=True)
    p_up.add_argument("--trusted-pubkey", required=True)
    p_up.add_argument("--version", default=None)
    p_up.add_argument("--compat-id", default=None)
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
