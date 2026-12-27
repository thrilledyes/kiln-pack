#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""分区交付构建：编译 Core、生成公开 Runtime、封装 kpkg 并签名清单。

由 pack.sh 在 DELIVERY_MODE=partitioned 时调用。密钥只从文件或环境变量读取，不进命令行。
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

import manifest as manifest_mod
import partition


class PackPartitionError(RuntimeError):
    pass


def run(cmd, **kwargs):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kwargs)


def docker_out(cmd):
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        raise PackPartitionError(
            f"命令失败 ({proc.returncode}): {' '.join(cmd)}\n{(proc.stderr or proc.stdout).strip()}"
        )
    return proc.stdout


def copy_file(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(src, dst)


def write_dockerignore(ctx):
    Path(ctx, ".dockerignore").write_text("**/.git\n**/__pycache__\n", encoding="utf-8")


def prepare_runtime_context(src_abs, expected, kiln_src, runtime_ctx):
    os.makedirs(runtime_ctx, exist_ok=True)
    for rel in expected.get("public", []):
        copy_file(os.path.join(src_abs, rel), os.path.join(runtime_ctx, rel))
    kiln_dst = os.path.join(runtime_ctx, ".kiln")
    shutil.copytree(kiln_src, kiln_dst, dirs_exist_ok=True)
    for junk in (
        "compile_protect.py",
        "protected-targets.json",
        "protected.list",
        "actual-compile.json",
        "config.list",
    ):
        p = os.path.join(kiln_dst, junk)
        if os.path.exists(p):
            os.remove(p)
    dockerignore = os.path.join(runtime_ctx, ".dockerignore")
    if os.path.exists(dockerignore):
        os.remove(dockerignore)


def extract_builder_tree(image_id, dest):
    os.makedirs(dest, exist_ok=True)
    proc = subprocess.run(
        ["docker", "run", "--rm", "--user", "0", "--network", "none", "--entrypoint", "tar", image_id, "-C", "/src", "-cf", "-", "."],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise PackPartitionError(f"导出编译产物失败: {(proc.stderr or b'').decode('utf-8', 'replace').strip()}")
    extract = subprocess.run(["tar", "-xf", "-", "-C", dest], input=proc.stdout, check=False, capture_output=True)
    if extract.returncode != 0:
        raise PackPartitionError(f"解开编译产物失败: {(extract.stderr or b'').decode('utf-8', 'replace').strip()}")


def collect_core_entries(extract_dir, expected, actual):
    entries = []
    mapping = actual.get("mapping", {})
    artifacts = actual.get("artifacts") if isinstance(actual.get("artifacts"), dict) else None
    protected = expected.get("protected", [])
    if protected and artifacts is None:
        raise PackPartitionError("缺少编译产物证据字段 artifacts")
    for rel_py in protected:
        rel_so = mapping.get(rel_py)
        if isinstance(rel_so, list):
            if len(rel_so) != 1:
                raise PackPartitionError(f"编译产物映射不唯一: {rel_py} -> {rel_so}")
            rel_so = rel_so[0]
        if not rel_so:
            raise PackPartitionError(f"缺少编译产物映射: {rel_py}")
        src = os.path.join(extract_dir, rel_so)
        if not os.path.isfile(src) or os.path.islink(src):
            raise PackPartitionError(f"编译产物不是普通文件: {rel_so}")
        rec = artifacts.get(rel_so) if artifacts is not None else None
        if not isinstance(rec, dict):
            raise PackPartitionError(f"缺少编译产物摘要记录: {rel_so}")
        if rec.get("size") is None or rec.get("sha256") is None or not str(rec.get("sha256")):
            raise PackPartitionError(f"编译产物摘要记录缺少 size 或 sha256: {rel_so}")
        if os.path.getsize(src) != int(rec["size"]):
            raise PackPartitionError(f"编译产物大小与摘要记录不符: {rel_so}")
        if manifest_mod.sha256_file(src) != rec["sha256"]:
            raise PackPartitionError(f"编译产物 SHA-256 与摘要记录不符: {rel_so}")
        entries.append((rel_so, src))
        py_left = os.path.join(extract_dir, rel_py)
        if os.path.exists(py_left):
            raise PackPartitionError(f"编译后仍残留受保护源码: {rel_py}")
    return entries


def scan_runtime_inventory(runtime_ctx, expected):
    files = []
    for dirpath, dirnames, filenames in os.walk(runtime_ctx):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), runtime_ctx).replace(os.sep, "/")
            files.append(rel)
    errors = []
    for rel in expected.get("protected", []):
        if rel in files:
            errors.append(f"Runtime 上下文含受保护源码: {rel}")
        base = os.path.splitext(rel)[0]
        if any(f.startswith(base + ".") and f.endswith(".so") for f in files):
            errors.append(f"Runtime 上下文含受保护扩展: {rel}")
    for rel in expected.get("policy", []):
        if rel in files or (rel + ".enc") in files:
            errors.append(f"Runtime 上下文含策略文件: {rel}")
    if "pack.conf" in files:
        errors.append("Runtime 上下文含 pack.conf")
    return errors


def build_partitioned(args):
    expected = json.loads(Path(args.expected).read_text(encoding="utf-8"))
    src_abs = os.path.abspath(args.src_abs)
    profile_dir = os.path.abspath(args.profile_dir)
    delivery_tmp = os.path.abspath(args.delivery_tmp)
    os.makedirs(delivery_tmp, exist_ok=True)

    signing_key = Path(args.signing_key).read_bytes()
    trusted_pub = Path(args.trusted_pubkey).read_bytes()
    core_key = partition.load_key_from_source(
        key_file=args.core_key_file, env_name="KILN_CORE_KEY", label="core_key"
    )
    has_policy = bool(expected.get("policy"))
    policy_key = None
    if has_policy:
        policy_key = partition.load_key_from_source(
            key_file=args.policy_key_file, env_name="KILN_POLICY_KEY", label="policy_key"
        )

    extra = json.loads(args.extra_build_args or "[]")
    builder_tag = f"kiln-builder-{args.build_id}".lower()
    builder_iid = os.path.join(delivery_tmp, "builder.iid")
    compile_ctx = os.path.abspath(args.compile_ctx)

    build_cmd = [
        "docker", "build",
        "--iidfile", builder_iid,
        "--target", "builder",
        "--build-arg", f"BUILDER_BASE={args.builder_base}",
        "--build-arg", f"RUNTIME_BASE={args.runtime_base}",
        "--build-arg", f"PIP_REQUIREMENTS={args.pip_requirements}",
        "--build-arg", f"PIP_INSTALL_ARGS={args.pip_install_args}",
        "--build-arg", f"KILN_STRICT={'1' if args.strict else '0'}",
        "-f", os.path.join(profile_dir, "Dockerfile"),
        "-t", builder_tag,
        *extra,
        compile_ctx,
    ]
    run(build_cmd)
    builder_id = Path(builder_iid).read_text(encoding="utf-8").strip()
    extract_dir = os.path.join(delivery_tmp, "compiled")
    extract_builder_tree(builder_id, extract_dir)

    actual_path = os.path.join(extract_dir, ".kiln", "actual-compile.json")
    if not os.path.isfile(actual_path):
        raise PackPartitionError("编译阶段没有写出 actual-compile.json")
    actual = json.loads(Path(actual_path).read_text(encoding="utf-8"))
    errors = manifest_mod.verify_compiler_output(
        expected,
        actual,
        extension_suffixes=tuple(actual.get("extension_suffixes") or ()),
        soabi=actual.get("soabi"),
        extract_dir=extract_dir,
    )
    if errors:
        raise PackPartitionError("编译清单核对失败: " + "; ".join(errors))

    runtime_ctx = os.path.join(delivery_tmp, "runtime-ctx")
    prepare_runtime_context(src_abs, expected, os.path.join(compile_ctx, ".kiln"), runtime_ctx)
    inv_errors = scan_runtime_inventory(runtime_ctx, expected)
    if inv_errors:
        raise PackPartitionError("Runtime 公开集合不安全: " + "; ".join(inv_errors))

    runtime_tag = args.cand_tag
    runtime_iid = os.path.join(delivery_tmp, "runtime.iid")
    runtime_df_src = Path(profile_dir, "Dockerfile.runtime")
    runtime_df = runtime_df_src
    if args.profile == "serve" and args.health_start_period:
        import re as _re
        rendered = _re.sub(
            r"--start-period=[0-9a-zA-Z]+",
            f"--start-period={args.health_start_period}",
            runtime_df_src.read_text(encoding="utf-8"),
        )
        runtime_df = Path(delivery_tmp, "Dockerfile.runtime.rendered")
        runtime_df.write_text(rendered, encoding="utf-8")
    runtime_cmd = [
        "docker", "build",
        "--iidfile", runtime_iid,
        "--build-arg", f"RUNTIME_BASE={args.runtime_base}",
        "--build-arg", f"PIP_REQUIREMENTS={args.pip_requirements}",
        "--build-arg", f"PIP_INSTALL_ARGS={args.pip_install_args}",
        "--build-arg", f"KILN_APP={args.app_name}",
        "--build-arg", f"KILN_VERSION={args.version}",
        "--build-arg", f"KILN_BUILD_ID={args.build_id}",
        "--build-arg", f"KILN_BUILT_AT={args.built_at}",
        "--build-arg", f"KILN_UID={args.runtime_uid}",
        "--build-arg", f"KILN_GID={args.runtime_gid}",
    ]
    if args.profile == "train":
        runtime_cmd.extend(["--build-arg", f"KILN_OUTPUT_DIR={args.output_dir}"])
    else:
        runtime_cmd.extend(["--build-arg", f"EXPOSE_PORT={args.expose_port}"])
    runtime_cmd.extend(["-f", str(runtime_df), "-t", runtime_tag, *extra, runtime_ctx])
    run(runtime_cmd)
    runtime_id = Path(runtime_iid).read_text(encoding="utf-8").strip()

    runtime_tar = os.path.join(delivery_tmp, "runtime.tar")
    run(["docker", "save", "-o", runtime_tar, runtime_id])

    soabi = actual.get("soabi") or ""
    arch = None
    if "aarch64" in soabi:
        arch = "aarch64"
    elif "x86_64" in soabi:
        arch = "x86_64"
    compat_id = partition.compute_compat_id(
        arch=arch,
        python_version=actual.get("python_version"),
        soabi=soabi,
        framework=args.framework,
    )
    core_info = partition.pack_kpkg(
        entries=collect_core_entries(extract_dir, expected, actual),
        out_path=os.path.join(delivery_tmp, "core.kpkg"),
        key=core_key,
        role="core",
        app_name=args.app_name,
        version=args.version,
        compat_id=compat_id,
    )
    policy_info = None
    if has_policy:
        policy_entries = []
        for rel in expected["policy"]:
            policy_entries.append((rel, os.path.join(src_abs, rel)))
        policy_info = partition.pack_kpkg(
            entries=policy_entries,
            out_path=os.path.join(delivery_tmp, "policy.kpkg"),
            key=policy_key,
            role="policy",
            app_name=args.app_name,
            version=args.version,
            compat_id=compat_id,
        )

    runtime_info = {
        "file": "runtime.tar",
        "role": "runtime",
        "size": os.path.getsize(runtime_tar),
        "sha256": partition.sha256_file(runtime_tar),
        "image_id": runtime_id,
    }
    signed = partition.build_signed_manifest(
        app_name=args.app_name,
        version=args.version,
        profile=args.profile,
        compat_id=compat_id,
        platform_info={
            "python": actual.get("python_version"),
            "soabi": actual.get("soabi"),
            "extension_suffixes": actual.get("extension_suffixes"),
            "runtime_uid": int(args.runtime_uid),
            "runtime_gid": int(args.runtime_gid),
        },
        image_id=runtime_id,
        runtime_info=runtime_info,
        core_info=core_info,
        policy_info=policy_info,
        private_key_pem=signing_key,
        has_policy=has_policy,
    )
    Path(delivery_tmp, "manifest.json").write_text(
        json.dumps(signed, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    partition.verify_delivery_bundle(
        delivery_tmp, trusted_pub, expected_compat_id=compat_id, expected_image_id=runtime_id
    )

    evidence = {
        "builder_id": builder_id,
        "runtime_id": runtime_id,
        "compat_id": compat_id,
        "core_files": [rel for rel, _ in collect_core_entries(extract_dir, expected, actual)],
        "has_policy": has_policy,
    }
    Path(args.evidence_out).write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": "built", **evidence}, ensure_ascii=False))
    subprocess.run(["docker", "image", "rm", "-f", builder_tag], check=False, stdout=subprocess.DEVNULL)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="kiln-pack 分区构建")
    p.add_argument("--expected", required=True)
    p.add_argument("--src-abs", required=True)
    p.add_argument("--compile-ctx", required=True)
    p.add_argument("--profile-dir", required=True)
    p.add_argument("--profile", required=True)
    p.add_argument("--delivery-tmp", required=True)
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--app-name", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--build-id", required=True)
    p.add_argument("--built-at", required=True)
    p.add_argument("--builder-base", required=True)
    p.add_argument("--runtime-base", required=True)
    p.add_argument("--pip-requirements", default="")
    p.add_argument("--pip-install-args", default="")
    p.add_argument("--runtime-uid", default="10001")
    p.add_argument("--runtime-gid", default="10001")
    p.add_argument("--expose-port", default="8000")
    p.add_argument("--health-start-period", default="20s")
    p.add_argument("--output-dir", default="/workspace/output")
    p.add_argument("--cand-tag", required=True)
    p.add_argument("--signing-key", required=True)
    p.add_argument("--trusted-pubkey", required=True)
    p.add_argument("--core-key-file", default=None)
    p.add_argument("--policy-key-file", default=None)
    p.add_argument("--framework", default="generic")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--extra-build-args", default="[]")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    norm_argv = []
    i = 0
    while i < len(raw_argv):
        if raw_argv[i] == "--pip-install-args" and i + 1 < len(raw_argv):
            norm_argv.append(f"--pip-install-args={raw_argv[i + 1]}")
            i += 2
        else:
            norm_argv.append(raw_argv[i])
            i += 1
    args = p.parse_args(norm_argv)
    try:
        return build_partitioned(args)
    except (PackPartitionError, partition.PartitionError, manifest_mod.ManifestError, subprocess.CalledProcessError) as exc:
        print(f"!! {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
