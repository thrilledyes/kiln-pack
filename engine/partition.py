#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 分区交付打包、认证加密封装与离线 Ed25519 签名验证模块。

交付物：
  - runtime.tar   : 离线 Docker 运行环境、公共依赖、通用启动器、显式公开入口（不含私有源码/配方/密钥）
  - core.kpkg     : AES-256-GCM 认证加密的编译产物包（保留模块相对路径及真实 ABI 后缀）
  - policy.kpkg   : AES-256-GCM 认证加密的配置/执行计划包（无策略时显式声明不存在）
  - manifest.json : 格式版本、应用版本、兼容标识、平台、镜像 ID、分区摘要与 Ed25519 离线签名

安全边界：
  - Core 与 Policy 使用独立用途的 32 字节密钥，每次加密生成新随机 12 字节 nonce；
  - AAD 绑定 magic、role、format_version、app_name、version、compat_id，防止跨角色/跨版本混装；
  - 外层 manifest.json 由构建侧离线 Ed25519 私钥签名，客户端用独立固定的受信公钥校验；
  - 严格限制包大小、条目数和解压总量，拒绝链接、越界、重复条目、特殊文件、截断及尾随垃圾；
  - 错误信息中绝不打印密钥、私钥或明文内容。
  - 保护边界：本方案防离线未授权读取与篡改，不能阻止持有合法密钥且控制宿主机的运行方读取。
"""
import base64
import binascii
import hashlib
import io
import json
import os
import platform
import stat
import sys
import sysconfig
import tarfile
import tempfile
from pathlib import Path

FORMAT_VERSION = "kiln.partition.v1"
CORE_MAGIC = b"KILNCRP1"
POLICY_MAGIC = b"KILNPLP1"
NONCE_LEN = 12
KEY_LEN = 32
DEFAULT_MAX_PACKAGE_BYTES = 512 * 1024 * 1024  # 512 MiB
DEFAULT_MAX_FILES = 10000
DEFAULT_MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024  # 1 GiB

ROLE_MAGICS = {
    "core": CORE_MAGIC,
    "policy": POLICY_MAGIC,
}


class PartitionError(RuntimeError):
    """分区打包、加密、验签或解包失败。"""


def _require_cryptography():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
        from cryptography.hazmat.primitives import serialization
        from cryptography.exceptions import InvalidSignature, InvalidTag
    except ImportError as exc:
        raise PartitionError(
            "分区交付需要 cryptography 库（>=38），请通过离线 wheel 安装后再试"
        ) from exc
    return AESGCM, Ed25519PrivateKey, Ed25519PublicKey, serialization, InvalidSignature, InvalidTag


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def parse_symmetric_key(text, label="key"):
    try:
        key = base64.b64decode((text or "").strip(), validate=True)
    except (binascii.Error, ValueError):
        raise PartitionError(f"{label} 不是合法的 base64") from None
    if len(key) != KEY_LEN:
        raise PartitionError(f"{label} 解码后必须是 {KEY_LEN} 字节")
    return key


def read_key_file(path, label="key", require_private_mode=True):
    """从受限权限的外部密钥文件读取 base64 密钥。"""
    if not path or not os.path.isfile(path) or os.path.islink(path):
        raise PartitionError(f"{label} 文件不存在或不是普通文件")
    st = os.lstat(path)
    if require_private_mode and (st.st_mode & 0o077):
        raise PartitionError(f"{label} 文件权限过宽（必须为 0600 或 0400）: {oct(st.st_mode & 0o777)}")
    raw = Path(path).read_text(encoding="utf-8").strip()
    return parse_symmetric_key(raw, label=label)


def load_key_from_source(key_file=None, key_fd=None, env_name=None, label="key"):
    """按优先级读取密钥：key_file > key_fd > env_name。绝不通过命令行传值。"""
    if key_file:
        return read_key_file(key_file, label=label)
    if key_fd is not None:
        with os.fdopen(int(key_fd), "r", encoding="utf-8", closefd=False) as f:
            return parse_symmetric_key(f.read().strip(), label=label)
    if env_name:
        val = os.environ.get(env_name, "")
        if not val:
            raise PartitionError(f"缺少必需的密钥（环境变量 {env_name} 或 --{label}-file）")
        return parse_symmetric_key(val, label=env_name)
    raise PartitionError(f"未提供 {label} 来源")


def generate_symmetric_key_b64():
    return base64.b64encode(os.urandom(KEY_LEN)).decode("ascii")


def generate_signing_keypair_pem():
    """生成离线 Ed25519 签名私钥/公钥 PEM（仅用于构建与测试）。"""
    _, Ed25519PrivateKey, _, serialization, _, _ = _require_cryptography()
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv_pem, pub_pem


def compute_compat_id(arch=None, python_version=None, soabi=None, framework="generic", extra=""):
    """根据平台 ABI、Python 主次版本、SOABI、框架生成确定性兼容标识。

    注意：不包含时间戳或随机 build_id，确保仅更新 Policy 时可复用同一 Runtime 与 Core。
    """
    payload = {
        "arch": arch or platform.machine(),
        "python": python_version or f"{sys.version_info.major}.{sys.version_info.minor}",
        "soabi": soabi if soabi is not None else (sysconfig.get_config_var("SOABI") or ""),
        "framework": framework or "generic",
        "extra": extra or "",
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "compat-" + hashlib.sha256(raw).hexdigest()[:24]


def _make_aad(role, format_version, app_name, version, compat_id):
    if role not in ROLE_MAGICS:
        raise PartitionError(f"未知分区角色: {role}")
    obj = {
        "magic": ROLE_MAGICS[role].decode("ascii"),
        "role": role,
        "format": format_version,
        "app": app_name,
        "compat_id": compat_id,
    }
    # Policy AAD 绑定 version 以防跨版本策略混装；Core AAD 不绑定 version，确保仅更新 Policy 时可字节级复用 Core。
    if role == "policy":
        obj["version"] = version
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _validate_archive_relpath(rel):
    if not rel or "\x00" in rel or rel.startswith("/") or rel.startswith("\\"):
        raise PartitionError(f"包内路径非法: {rel!r}")
    norm = rel.replace("\\", "/")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise PartitionError(f"包内路径禁止越界: {rel!r}")
    if parts[0] == ".kiln":
        raise PartitionError(f"包内禁止覆盖保留目录 .kiln: {rel!r}")
    return "/".join(parts)


def pack_kpkg(
    entries,
    out_path,
    key,
    role,
    app_name,
    version,
    compat_id,
    max_package_bytes=DEFAULT_MAX_PACKAGE_BYTES,
    max_files=DEFAULT_MAX_FILES,
    max_extracted_bytes=DEFAULT_MAX_EXTRACTED_BYTES,
):
    """将 [(rel_path, bytes_or_abs_path), ...] 封装为认证加密的 .kpkg。"""
    AESGCM, _, _, _, _, _ = _require_cryptography()
    if role not in ROLE_MAGICS:
        raise PartitionError(f"未知分区角色: {role}")
    if len(entries) > max_files:
        raise PartitionError(f"分区 {role} 条目数超限: {len(entries)} > {max_files}")

    buf = io.BytesIO()
    seen = set()
    total_bytes = 0
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel, src in sorted(entries, key=lambda x: x[0]):
            norm = _validate_archive_relpath(rel)
            if norm in seen:
                raise PartitionError(f"分区 {role} 存在重复条目: {norm}")
            seen.add(norm)
            if isinstance(src, (bytes, bytearray)):
                data = bytes(src)
                mode = 0o600 if role == "policy" else 0o444
            else:
                if os.path.islink(src) or not os.path.isfile(src):
                    raise PartitionError(f"分区 {role} 拒绝非普通文件/符号链接: {norm}")
                with open(src, "rb") as f:
                    data = f.read()
                mode = 0o600 if role == "policy" else 0o555 if norm.endswith(".so") else 0o444
            total_bytes += len(data)
            if total_bytes > max_extracted_bytes:
                raise PartitionError(f"分区 {role} 内容总量超限: {total_bytes} > {max_extracted_bytes}")
            info = tarfile.TarInfo(name=norm)
            info.size = len(data)
            info.mode = mode
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0  # 确定性打包：不含构建时间戳
            tf.addfile(info, io.BytesIO(data))

    plaintext_tar = buf.getvalue()
    magic = ROLE_MAGICS[role]
    nonce = os.urandom(NONCE_LEN)
    aad = _make_aad(role, FORMAT_VERSION, app_name, version, compat_id)
    ct = AESGCM(key).encrypt(nonce, plaintext_tar, aad)
    blob = magic + nonce + ct
    if len(blob) > max_package_bytes:
        raise PartitionError(f"分区 {role} 密文体积超限: {len(blob)} > {max_package_bytes}")

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    try:
        with open(tmp, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, out_path)
    except OSError:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise

    return {
        "file": out_path.name,
        "role": role,
        "size": len(blob),
        "sha256": sha256_bytes(blob),
        "file_count": len(seen),
    }


def unpack_kpkg_bytes(
    kpkg_path,
    key,
    role,
    app_name,
    version,
    compat_id,
    expected_sha256=None,
    expected_size=None,
    max_package_bytes=DEFAULT_MAX_PACKAGE_BYTES,
    max_files=DEFAULT_MAX_FILES,
    max_extracted_bytes=DEFAULT_MAX_EXTRACTED_BYTES,
):
    """校验摘要、认证解密并解析 .kpkg，返回 {rel_path: bytes}。"""
    AESGCM, _, _, _, _, InvalidTag = _require_cryptography()
    if role not in ROLE_MAGICS:
        raise PartitionError(f"未知分区角色: {role}")
    if not os.path.isfile(kpkg_path) or os.path.islink(kpkg_path):
        raise PartitionError(f"缺少分区包或为符号链接: {kpkg_path}")
    st = os.lstat(kpkg_path)
    if st.st_size > max_package_bytes:
        raise PartitionError(f"分区包 {role} 体积超限: {st.st_size} > {max_package_bytes}")
    if expected_size is not None and st.st_size != expected_size:
        raise PartitionError(f"分区包 {role} 大小与清单不符: 实际 {st.st_size}, 预期 {expected_size}")

    blob = Path(kpkg_path).read_bytes()
    if expected_sha256 is not None and sha256_bytes(blob) != expected_sha256:
        raise PartitionError(f"分区包 {role} SHA-256 摘要与清单不符")

    magic = ROLE_MAGICS[role]
    header_len = len(magic) + NONCE_LEN
    if len(blob) < header_len + 16:
        raise PartitionError(f"分区包 {role} 截断或过短")
    if not blob.startswith(magic):
        raise PartitionError(f"分区包 {role} 魔数不匹配（可能是错误角色或非 kiln 分区包）")

    nonce = blob[len(magic):header_len]
    ct = blob[header_len:]
    aad = _make_aad(role, FORMAT_VERSION, app_name, version, compat_id)
    try:
        plaintext_tar = AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise PartitionError(
            f"分区包 {role} 认证解密失败（密钥错误、内容被篡改、被替换角色或兼容标识/版本不匹配）"
        ) from None

    files = {}
    total_extracted = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(plaintext_tar), mode="r:") as tf:
            members = tf.getmembers()
            if len(members) > max_files:
                raise PartitionError(f"分区包 {role} 文件数超限: {len(members)} > {max_files}")
            for m in members:
                if not m.isfile():
                    raise PartitionError(f"分区包 {role} 含非法条目（仅允许普通文件，拒绝链接/特殊文件）: {m.name}")
                norm = _validate_archive_relpath(m.name)
                if norm in files:
                    raise PartitionError(f"分区包 {role} 含重复条目: {norm}")
                total_extracted += m.size
                if total_extracted > max_extracted_bytes:
                    raise PartitionError(f"分区包 {role} 解压总量超限: {total_extracted} > {max_extracted_bytes}")
                fobj = tf.extractfile(m)
                if fobj is None:
                    raise PartitionError(f"无法读取分区包 {role} 条目: {norm}")
                files[norm] = fobj.read()
    except tarfile.TarError as exc:
        raise PartitionError(f"分区包 {role} 内部 tar 损坏: {exc}") from None

    return files


def _canonical_manifest_payload(manifest):
    unsigned = {k: v for k, v in manifest.items() if k != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_manifest(manifest, private_key_pem):
    _, _, _, serialization, _, _ = _require_cryptography()
    priv = serialization.load_pem_private_key(private_key_pem, password=None)
    payload = _canonical_manifest_payload(manifest)
    sig = priv.sign(payload)
    signed = dict(manifest)
    signed["signature"] = {
        "alg": "Ed25519",
        "value": base64.b64encode(sig).decode("ascii"),
    }
    return signed


def verify_manifest_signature(manifest, trusted_public_key_pem):
    _, _, Ed25519PublicKey, serialization, InvalidSignature, _ = _require_cryptography()
    sig_info = manifest.get("signature")
    if not isinstance(sig_info, dict) or sig_info.get("alg") != "Ed25519":
        raise PartitionError("manifest 缺少有效的 Ed25519 签名字段")
    try:
        sig_bytes = base64.b64decode(sig_info.get("value", ""), validate=True)
    except (binascii.Error, ValueError):
        raise PartitionError("manifest 签名不是合法 base64") from None
    try:
        pub = serialization.load_pem_public_key(trusted_public_key_pem)
    except Exception as exc:  # noqa: BLE001
        raise PartitionError(f"无法加载受信公钥: {exc}") from None
    if not isinstance(pub, Ed25519PublicKey):
        raise PartitionError("受信公钥不是 Ed25519 公钥")
    payload = _canonical_manifest_payload(manifest)
    try:
        pub.verify(sig_bytes, payload)
    except InvalidSignature:
        raise PartitionError("manifest 签名校验失败（来源不受信任或清单被篡改）") from None
    return True


def build_signed_manifest(
    app_name,
    version,
    profile,
    compat_id,
    platform_info,
    image_id,
    runtime_info,
    core_info,
    policy_info,
    private_key_pem,
    has_policy=False,
):
    """构建并离线签名客户侧交付清单 manifest.json（不含密钥、明文超参、内部源清单）。"""
    if has_policy and not policy_info:
        raise PartitionError("声明了受保护策略但缺少 policy.kpkg")
    manifest = {
        "format_version": FORMAT_VERSION,
        "app_name": app_name,
        "version": version,
        "profile": profile,
        "delivery_mode": "partitioned",
        "compat_id": compat_id,
        "platform": platform_info,
        "image_id": image_id,
        "has_policy": bool(has_policy),
        "partitions": {
            "runtime": runtime_info,
            "core": core_info,
            "policy": policy_info if has_policy else None,
        },
    }
    return sign_manifest(manifest, private_key_pem)


def verify_delivery_bundle(
    delivery_dir,
    trusted_public_key_pem,
    expected_compat_id=None,
    expected_image_id=None,
):
    """在加载/装配前完整校验交付目录：签名、格式、兼容性、镜像 ID、分区文件存在与摘要。"""
    delivery_dir = Path(delivery_dir)
    manifest_path = delivery_dir / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise PartitionError("交付目录缺少 manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PartitionError(f"manifest.json JSON 解析失败: {exc}") from None

    verify_manifest_signature(manifest, trusted_public_key_pem)

    if manifest.get("format_version") != FORMAT_VERSION:
        raise PartitionError(f"不支持的清单格式版本: {manifest.get('format_version')}")
    if expected_compat_id and manifest.get("compat_id") != expected_compat_id:
        raise PartitionError(
            f"兼容标识不匹配: 交付包={manifest.get('compat_id')}, 当前环境={expected_compat_id}"
        )
    if expected_image_id and manifest.get("image_id") != expected_image_id:
        raise PartitionError(
            f"运行镜像 ID 不匹配: 清单={manifest.get('image_id')}, 已加载={expected_image_id}"
        )

    parts = manifest.get("partitions", {})
    for name in ("runtime", "core"):
        info = parts.get(name)
        if not isinstance(info, dict):
            raise PartitionError(f"manifest 缺少必需分区元数据: {name}")
        p = delivery_dir / info["file"]
        if not p.is_file() or p.is_symlink():
            raise PartitionError(f"缺少必需交付文件: {p.name}")
        if p.stat().st_size != info["size"]:
            raise PartitionError(f"交付文件大小不符: {p.name}")
        if sha256_file(p) != info["sha256"]:
            raise PartitionError(f"交付文件 SHA-256 不符: {p.name}")

    has_policy = bool(manifest.get("has_policy", False))
    pol_info = parts.get("policy")
    if has_policy:
        if not isinstance(pol_info, dict):
            raise PartitionError("manifest 声明 has_policy=true，但缺少 policy 分区元数据")
        p = delivery_dir / pol_info["file"]
        if not p.is_file() or p.is_symlink():
            raise PartitionError(f"缺少必需策略包: {p.name}")
        if p.stat().st_size != pol_info["size"]:
            raise PartitionError(f"策略包大小不符: {p.name}")
        if sha256_file(p) != pol_info["sha256"]:
            raise PartitionError(f"策略包 SHA-256 不符: {p.name}")
    elif pol_info is not None:
        raise PartitionError("manifest 声明 has_policy=false，但存在非空 policy 元数据")

    return manifest


def update_policy_only(
    existing_delivery_dir,
    out_delivery_dir,
    new_policy_entries,
    policy_key,
    private_key_pem,
    trusted_public_key_pem,
    new_version=None,
    expected_compat_id=None,
    allow_policy_path_change=False,
    policy_validator=None,
):
    """仅更新 Policy：复用完全相同的 runtime.tar、core.kpkg 和 compat_id，生成新的签名清单。

    安全保证（P01 / P02 / 策略候选校验）：
      - 绝不原地覆盖或修改 existing_delivery_dir（拒绝相同目录、父子嵌套目录或已存在非空目录）；
      - 保留旧策略中已有的全部逻辑路径（禁止静默重命名或删减，除非显式 allow_policy_path_change=True）；
      - 若提供 policy_validator(policy_dir)，在签名前使用业务声明的校验器验证候选（无需 Core 密钥）；
      - 先在同文件系统临时目录构建并从磁盘回读验签通过后，再原子重命名到 out_delivery_dir。
    """
    existing_dir = Path(existing_delivery_dir)
    out_dir = Path(out_delivery_dir)
    existing_real = existing_dir.resolve()
    out_real = out_dir.resolve()

    if out_real == existing_real:
        raise PartitionError(f"update-policy 禁止原地覆盖原交付目录: {out_dir}")
    if str(out_real).startswith(str(existing_real) + os.sep) or str(existing_real).startswith(str(out_real) + os.sep):
        raise PartitionError(f"update-policy 禁止在原交付目录内/外嵌套输出: {out_dir} vs {existing_dir}")
    if out_dir.is_symlink():
        raise PartitionError(f"update-policy 输出目录不能是符号链接: {out_dir}")
    if out_dir.exists():
        if not out_dir.is_dir():
            raise PartitionError(f"update-policy 输出路径已存在且不是目录: {out_dir}")
        if any(out_dir.iterdir()):
            raise PartitionError(f"update-policy 输出目录已存在且非空，拒绝覆盖: {out_dir}")

    old_manifest = verify_delivery_bundle(
        existing_dir,
        trusted_public_key_pem,
        expected_compat_id=expected_compat_id,
    )

    # P02: 校验新策略保留旧策略中的必需逻辑路径
    new_paths = {_validate_archive_relpath(rel) for rel, _ in new_policy_entries}
    if old_manifest.get("has_policy") and not allow_policy_path_change:
        old_pol_info = old_manifest["partitions"]["policy"]
        old_files = unpack_kpkg_bytes(
            kpkg_path=existing_dir / old_pol_info["file"],
            key=policy_key,
            role="policy",
            app_name=old_manifest["app_name"],
            version=old_manifest["version"],
            compat_id=old_manifest["compat_id"],
            expected_sha256=old_pol_info["sha256"],
            expected_size=old_pol_info["size"],
        )
        missing_paths = sorted(set(old_files.keys()) - new_paths)
        if missing_paths:
            raise PartitionError(
                f"update-policy 缺少原策略必需路径（禁止静默重命名或删减）: {missing_paths}"
            )

    import shutil
    if policy_validator is not None:
        val_dir = Path(tempfile.mkdtemp(prefix="kiln-policy-validate-"))
        try:
            for rel, src in new_policy_entries:
                norm = _validate_archive_relpath(rel)
                dst = val_dir / norm
                dst.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(src, (bytes, bytearray)):
                    dst.write_bytes(bytes(src))
                else:
                    shutil.copy2(src, dst)
            ok = policy_validator(str(val_dir))
            if ok is False:
                raise PartitionError("候选策略未通过声明的业务配置校验器")
        except PartitionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PartitionError(f"候选策略校验失败: {exc}") from None
        finally:
            shutil.rmtree(val_dir, ignore_errors=True)

    runtime_info = old_manifest["partitions"]["runtime"]
    core_info = old_manifest["partitions"]["core"]
    compat_id = old_manifest["compat_id"]
    app_name = old_manifest["app_name"]
    version = new_version or old_manifest["version"]

    out_dir.parent.mkdir(parents=True, exist_ok=True)
    cand_dir = Path(tempfile.mkdtemp(prefix=f".{out_dir.name}.cand-", dir=str(out_dir.parent)))
    try:
        for info in (runtime_info, core_info):
            src = existing_dir / info["file"]
            dst = cand_dir / info["file"]
            shutil.copy2(src, dst)
            if sha256_file(dst) != info["sha256"]:
                raise PartitionError(f"复用产物摘要变化，中止: {info['file']}")

        pol_info = pack_kpkg(
            entries=new_policy_entries,
            out_path=cand_dir / "policy.kpkg",
            key=policy_key,
            role="policy",
            app_name=app_name,
            version=version,
            compat_id=compat_id,
        )
        new_manifest = build_signed_manifest(
            app_name=app_name,
            version=version,
            profile=old_manifest["profile"],
            compat_id=compat_id,
            platform_info=old_manifest["platform"],
            image_id=old_manifest["image_id"],
            runtime_info=runtime_info,
            core_info=core_info,
            policy_info=pol_info,
            private_key_pem=private_key_pem,
            has_policy=True,
        )
        (cand_dir / "manifest.json").write_text(
            json.dumps(new_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (cand_dir / ".kiln-delivery").write_text("kiln.delivery.v1\n", encoding="utf-8")

        # 落盘后用受信公钥独立回读校验
        verify_delivery_bundle(cand_dir, trusted_public_key_pem, expected_compat_id=compat_id)

        if out_dir.exists() and out_dir.is_dir() and not any(out_dir.iterdir()):
            out_dir.rmdir()
        os.rename(cand_dir, out_dir)
        return new_manifest
    except BaseException:
        if cand_dir.exists():
            shutil.rmtree(cand_dir, ignore_errors=True)
        raise
