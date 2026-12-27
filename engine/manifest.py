#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 唯一文件选择、路径校验与清单核对模块（仅依赖标准库）。

负责：
  1. 在受信构建侧一次解析并规范化 PROTECT_GLOBS / PUBLIC_GLOBS / CONFIG_GLOBS / PACK_KEEP；
  2. PROTECT_GLOBS 支持真正的递归 ** 匹配（例如 app/**/logic.py 命中根层及任意深层）；
  3. CONFIG_GLOBS 第一版明确拒绝 **（在文件系统展开前拒绝，不依赖目录深度）；
  4. 校验路径安全：拒绝绝对路径、越界、符号链接及其父目录、保留 .kiln 路径、特殊文件、大小写/规范化冲突；
  5. 分区模式（partitioned）下对应用文件做穷尽且互斥的归属分类（public / core / policy / build_only / excluded）；
  6. 生成 builder 侧私有 expected 清单，并独立核对 actual 编译清单与交付物 inventory。
"""
import argparse
import fnmatch
import hashlib
import importlib.machinery
import json
import os
import re
import stat
import sys
import sysconfig
from pathlib import Path

SENSITIVE_NAMES = (
    "*.env", ".env.*", ".envrc",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".netrc", ".pypirc", ".npmrc", "pip.conf", ".git-credentials",
    "credentials.json", "service-account*.json",
)
SENSITIVE_DIRS = (".ssh", ".aws", ".gnupg")
BUILD_ONLY_DIRS = (".git", "delivery", "evidence", "experiments", "__pycache__")
BUILD_ONLY_SUFFIXES = (".pyc", ".pyo", ".so", ".pyd", ".c", ".pyx")
RESERVED_ROOT_NAMES = (".kiln",)
FORBIDDEN_OUTPUT_DIRS = ("/", "/app", "/opt/kiln", "/bin", "/usr", "/etc", "/lib", "/var", "/proc", "/sys", "/dev")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MANIFEST_SCHEMA = "kiln.expected.v1"


class ManifestError(ValueError):
    """文件选择、路径校验或清单核对失败。"""

    def __init__(self, message, exit_code=2):
        super().__init__(message)
        self.exit_code = exit_code


def _is_sensitive_in_dir(rel_posix):
    parts = rel_posix.split("/")
    return any(part in SENSITIVE_DIRS for part in parts[:-1])


def is_sensitive_path(rel_posix):
    """判断相对路径是否命中敏感文件规则。.enc 加密配置不算。"""
    name = rel_posix.rsplit("/", 1)[-1]
    if name.endswith(".enc"):
        return False
    if _is_sensitive_in_dir(rel_posix):
        return True
    return any(fnmatch.fnmatchcase(name, pat) for pat in SENSITIVE_NAMES)


def normalize_rel_path(rel, allow_reserved=False):
    """规范化相对 POSIX 路径，拒绝绝对路径、空路径、越界与保留路径。"""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ManifestError(f"非法路径: {rel!r}")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", rel):
        raise ManifestError(f"必须是源码目录内的相对路径，拒绝绝对路径: {rel}")
    posix = rel.replace("\\", "/")
    parts = [p for p in posix.split("/") if p not in ("", ".")]
    if not parts:
        raise ManifestError(f"非法空相对路径: {rel}")
    if any(p == ".." for p in parts):
        raise ManifestError(f"路径禁止越界 (..): {rel}")
    if not allow_reserved and parts[0] in RESERVED_ROOT_NAMES:
        raise ManifestError(f"路径使用了保留目录 .kiln: {rel}")
    return "/".join(parts)


def validate_output_dir(output_dir, src_abs=None, extra_forbidden=()):
    """校验 OUTPUT_DIR 不能是 /、应用代码、工具目录及其祖先。"""
    if not output_dir or not output_dir.startswith("/") or "\x00" in output_dir:
        raise ManifestError(f"OUTPUT_DIR 必须是绝对路径: {output_dir!r}")
    norm = os.path.normpath(output_dir)
    if norm == "/":
        raise ManifestError("OUTPUT_DIR 不能是根目录 /")
    forbidden = list(FORBIDDEN_OUTPUT_DIRS) + list(extra_forbidden)
    if src_abs:
        forbidden.append(os.path.normpath(os.path.abspath(src_abs)))
    for target in forbidden:
        t = os.path.normpath(target)
        if t == "/":
            continue
        if norm == t or t.startswith(norm + "/"):
            raise ManifestError(f"OUTPUT_DIR ({norm}) 不能是受保护目录或其祖先 ({t})")
    return norm


DELIVERY_MARKER_NAME = ".kiln-delivery"
DELIVERY_MARKER_PREFIX = "kiln.delivery.v1"


def _has_valid_delivery_marker(dir_path):
    marker = os.path.join(dir_path, DELIVERY_MARKER_NAME)
    if not os.path.isfile(marker) or os.path.islink(marker):
        return False
    try:
        content = Path(marker).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return content.startswith(DELIVERY_MARKER_PREFIX)


def _is_managed_delivery_symlink(norm):
    """仅当 symlink 目标严格位于相邻受管 .{name}.releases/ 内且含合法 .kiln-delivery 标记时视为受管链接。"""
    if not os.path.islink(norm):
        return False
    parent = os.path.dirname(norm)
    name = os.path.basename(norm)
    releases_root = os.path.realpath(os.path.join(parent, f".{name}.releases"))
    raw_target = os.readlink(norm)
    resolved = os.path.realpath(os.path.join(parent, raw_target) if not os.path.isabs(raw_target) else raw_target)
    if not resolved.startswith(releases_root + os.sep):
        return False
    if not os.path.isdir(resolved):
        return False
    return _has_valid_delivery_marker(resolved)


def get_delivery_generation(delivery_dir):
    """返回交付入口当前代次标识；不存在时返回 'ABSENT'。"""
    norm = os.path.normpath(delivery_dir)
    if os.path.islink(norm):
        if not _is_managed_delivery_symlink(norm):
            raise ManifestError(f"DELIVERY_DIR 是未受管的符号链接，拒绝认领: {norm}")
        parent = os.path.dirname(norm)
        raw_target = os.readlink(norm)
        resolved = os.path.realpath(os.path.join(parent, raw_target) if not os.path.isabs(raw_target) else raw_target)
        return f"symlink:{os.path.basename(resolved)}"
    if not os.path.exists(norm):
        return "ABSENT"
    if not os.path.isdir(norm):
        raise ManifestError(f"DELIVERY_DIR 已存在但不是目录: {norm}")
    entries = os.listdir(norm)
    if not entries:
        return "EMPTY"
    if not _has_valid_delivery_marker(norm):
        raise ManifestError(
            f"DELIVERY_DIR ({norm}) 非空且不是受管的 kiln 交付目录（缺少有效 {DELIVERY_MARKER_NAME}），拒绝认领或覆盖"
        )
    mf_path = os.path.join(norm, "manifest.json")
    digest = sha256_file(mf_path) if os.path.isfile(mf_path) and not os.path.islink(mf_path) else "no-manifest"
    return f"legacy:{digest}"


def is_managed_publish_entry(full_path, name, delivery_name="delivery"):
    """精确识别受管发布状态条目（不泛化忽略所有隐藏文件）。"""
    if name == f".{delivery_name}.kiln-publish.lock":
        try:
            st = os.lstat(full_path)
            return stat.S_ISREG(st.st_mode)
        except OSError:
            return False
    if name == f".{delivery_name}.releases":
        try:
            st = os.lstat(full_path)
            if not stat.S_ISDIR(st.st_mode):
                return False
            children = os.listdir(full_path)
            if not children:
                return True
            return all(
                (c.startswith("gen-") or c.startswith(f".{delivery_name}.commit-"))
                and os.path.isdir(os.path.join(full_path, c))
                and not os.path.islink(os.path.join(full_path, c))
                for c in children
            )
        except OSError:
            return False
    if name.startswith(f".{delivery_name}.prev-"):
        return (
            os.path.isdir(full_path)
            and not os.path.islink(full_path)
            and _has_valid_delivery_marker(full_path)
        )
    if name.startswith(f".{delivery_name}.commit-") or name.startswith(f".{delivery_name}.link-"):
        return True
    return False


def validate_delivery_dir(delivery_dir, src_abs=None, project_root=None, allow_existing_managed=True):
    """校验 DELIVERY_DIR 安全性（P0-5 / P07）：禁止盲删，拒绝根目录/项目根及其祖先/未受管符号链接/仅含 manifest.json 的普通目录。"""
    if not delivery_dir or not delivery_dir.startswith("/") or "\x00" in delivery_dir:
        raise ManifestError(f"DELIVERY_DIR 必须是绝对路径: {delivery_dir!r}")
    norm = os.path.normpath(delivery_dir)
    if norm == "/":
        raise ManifestError("DELIVERY_DIR 不能是根目录 /")
    forbidden = list(FORBIDDEN_OUTPUT_DIRS)
    for extra in (src_abs, project_root):
        if extra:
            forbidden.append(os.path.normpath(os.path.abspath(extra)))
    for target in forbidden:
        t = os.path.normpath(target)
        if t == "/":
            continue
        if norm == t or t.startswith(norm + "/"):
            raise ManifestError(f"DELIVERY_DIR ({norm}) 不能是受保护目录或其祖先 ({t})")
    if os.path.islink(norm):
        if allow_existing_managed and _is_managed_delivery_symlink(norm):
            return norm
        raise ManifestError(f"DELIVERY_DIR 不能是未受管的符号链接: {norm}")
    if os.path.exists(norm):
        if not os.path.isdir(norm):
            raise ManifestError(f"DELIVERY_DIR 已存在但不是目录: {norm}")
        entries = os.listdir(norm)
        if entries:
            is_managed = _has_valid_delivery_marker(norm)
            if not allow_existing_managed or not is_managed:
                raise ManifestError(
                    f"DELIVERY_DIR ({norm}) 非空且不是受管的 kiln 交付目录（缺少有效 {DELIVERY_MARKER_NAME}），拒绝覆盖或删除"
                )
    return norm


def validate_env_name(name):
    if not ENV_NAME_RE.match(name):
        raise ManifestError(f"非法环境变量名: {name!r}")
    return name


def check_no_symlink_components(root_abs, rel_posix):
    """检查从 root_abs 到 rel_posix 的每一级都不存在符号链接，且目标必须是普通文件。"""
    cur = root_abs
    parts = rel_posix.split("/")
    for i, part in enumerate(parts):
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise ManifestError(f"路径不存在或无法访问: {rel_posix} ({exc})") from None
        if stat.S_ISLNK(st.st_mode):
            raise ManifestError(f"拒绝符号链接或其父目录为符号链接: {rel_posix} (命中 {part})")
        is_last = (i == len(parts) - 1)
        if is_last:
            if not stat.S_ISREG(st.st_mode):
                raise ManifestError(f"只允许普通文件，拒绝特殊文件/目录: {rel_posix}")
        else:
            if not stat.S_ISDIR(st.st_mode):
                raise ManifestError(f"父路径不是目录: {rel_posix}")


def validate_glob_pattern(pattern, kind, allow_globstar):
    """在文件系统展开前校验单个 glob 模式。"""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ManifestError(f"{kind} 含空模式")
    if "\x00" in pattern:
        raise ManifestError(f"{kind} 含非法空字符")
    pat = pattern.replace("\\", "/")
    if pat.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", pat):
        raise ManifestError(f"{kind} 必须是源码目录内的相对路径，拒绝绝对路径: {pattern}")
    parts = pat.split("/")
    if any(p == ".." for p in parts):
        raise ManifestError(f"{kind} 必须是源码目录内的相对路径，禁止使用 .. 越界: {pattern}")
    if parts[0] in RESERVED_ROOT_NAMES:
        raise ManifestError(f"{kind} 禁止引用保留目录 .kiln: {pattern}")
    if not allow_globstar and "**" in pat:
        raise ManifestError(
            f"{kind} 第一版不支持 **（已在展开前拒绝）: {pattern}。"
            " 请逐层写明具体模式，例如 configs/*.yaml。"
        )
    return pat


def _match_segments(pat_parts, path_parts):
    """支持 ** 匹配零个或多个目录层的精确段匹配。"""
    if not pat_parts:
        return not path_parts
    head = pat_parts[0]
    if head == "**":
        # 匹配零层 或 吞掉一层继续匹配 **
        return _match_segments(pat_parts[1:], path_parts) or (
            bool(path_parts) and _match_segments(pat_parts, path_parts[1:])
        )
    if not path_parts:
        return False
    if fnmatch.fnmatchcase(path_parts[0], head):
        return _match_segments(pat_parts[1:], path_parts[1:])
    return False


def match_glob(pattern, rel_posix):
    """用统一段语义匹配相对路径（支持 ** 匹配零层或多层）。"""
    pat_parts = [p for p in pattern.replace("\\", "/").split("/") if p not in ("", ".")]
    path_parts = [p for p in rel_posix.replace("\\", "/").split("/") if p not in ("", ".")]
    return _match_segments(pat_parts, path_parts)


def parse_pattern_list(raw):
    """解析列表或旧式空白分隔字符串。结构化 list 原样保留文件名空格。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x) != ""]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ManifestError(f"结构化 glob 列表不是合法 JSON: {exc}") from None
        if not isinstance(data, list):
            raise ManifestError("结构化 glob 必须是 JSON 数组")
        return [str(x) for x in data if str(x) != ""]
    return text.split()


def parse_pack_conf_globs(raw, src_abs=None):
    """解析 pack.conf 中的 glob 字段。

    优先 JSON 数组或按行分隔，以无损保留带空格的真实路径。
    旧式空格分隔仍可用；若整段恰好是源码树中的一个真实路径，则视为单条规则。
    无法表达的带空格模式明确拒绝，避免被拆成多个错误模式。
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x) != ""]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        return parse_pattern_list(text)
    if "\n" in text:
        items = []
        for line in text.splitlines():
            item = line.strip()
            if item:
                items.append(item)
        return items
    if src_abs and os.path.isfile(os.path.join(src_abs, text)):
        return [text.replace("\\", "/")]
    if " " in text:
        tokens = text.split()
        # 旧式：每个 token 都不含需要保留的空格路径
        if src_abs:
            spaced = [
                tok for tok in tokens
                if not os.path.exists(os.path.join(src_abs, tok)) and ("*" not in tok and "?" not in tok and "[" not in tok)
            ]
            # 若拆开后的字面路径都不存在，且原文含空格，拒绝以免误拆文件名
            existing_or_glob = []
            for tok in tokens:
                if any(ch in tok for ch in "*?["):
                    existing_or_glob.append(tok)
                elif os.path.exists(os.path.join(src_abs, tok)):
                    existing_or_glob.append(tok)
            if len(existing_or_glob) != len(tokens):
                raise ManifestError(
                    f"旧式空格分隔规则无法表达含空格的路径: {text!r}。"
                    " 请改用 JSON 数组或一行一条规则。"
                )
        return tokens
    return [text]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_source_tree(root_abs, ignore_dirs=(".git", "delivery"), delivery_name="delivery", delivery_dir=None):
    """安全扫描源树，拒绝符号链接（含目录符号链接）和特殊文件，检测规范化冲突。"""
    root_abs = os.path.abspath(root_abs)
    if not os.path.isdir(root_abs) or os.path.islink(root_abs):
        raise ManifestError(f"SRC_DIR 不是合法普通目录: {root_abs}")
    managed_rel_dir = ""
    managed_names = {delivery_name}
    if delivery_dir:
        d_norm = os.path.normpath(os.path.abspath(delivery_dir))
        if d_norm.startswith(root_abs + os.sep):
            d_rel = os.path.relpath(d_norm, root_abs).replace(os.sep, "/")
            if "/" in d_rel:
                managed_rel_dir, d_base = d_rel.rsplit("/", 1)
            else:
                managed_rel_dir, d_base = "", d_rel
            managed_names.add(d_base)
    files = {}
    folded_seen = {}

    def _walk(cur_dir, rel_dir):
        try:
            entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        except OSError as exc:
            raise ManifestError(f"无法读取目录 {cur_dir}: {exc}") from None
        for entry in entries:
            name = entry.name
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if rel_dir == "" and name in ignore_dirs:
                continue
            if rel_dir == managed_rel_dir and name in managed_names:
                continue
            if rel_dir == "" and is_managed_publish_entry(entry.path, name, delivery_name="delivery"):
                continue
            if rel_dir == managed_rel_dir and any(
                is_managed_publish_entry(entry.path, name, delivery_name=mn) for mn in managed_names
            ):
                continue
            st = os.lstat(entry.path)
            if stat.S_ISLNK(st.st_mode):
                raise ManifestError(f"源树内禁止符号链接: {rel}")
            if stat.S_ISDIR(st.st_mode):
                if name == ".git":
                    continue
                if rel == ".kiln" or rel.startswith(".kiln/"):
                    raise ManifestError(f"源树内禁止保留目录 .kiln: {rel}")
                _walk(entry.path, rel)
            elif stat.S_ISREG(st.st_mode):
                norm = normalize_rel_path(rel)
                folded = norm.casefold()
                if folded in folded_seen and folded_seen[folded] != norm:
                    raise ManifestError(
                        f"存在大小写规范化冲突: {folded_seen[folded]} vs {norm}"
                    )
                folded_seen[folded] = norm
                files[norm] = {
                    "size": st.st_size,
                    "sha256": sha256_file(entry.path),
                }
            else:
                raise ManifestError(f"源树内禁止特殊文件（FIFO/socket/设备）: {rel}")

    _walk(root_abs, "")
    return files


def _select_by_patterns(all_files, patterns, kind, allow_globstar, require_match=True):
    selected = set()
    for raw_pat in patterns:
        pat = validate_glob_pattern(raw_pat, kind, allow_globstar=allow_globstar)
        matched = [rel for rel in all_files if match_glob(pat, rel)]
        if require_match and not matched:
            raise ManifestError(f"{kind} 的 '{raw_pat}' 没有匹配到文件")
        selected.update(matched)
    return sorted(selected)


def _is_build_only_file(rel_posix):
    parts = rel_posix.split("/")
    if any(p in BUILD_ONLY_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    if name == "pack.conf" or name == ".gitignore" or name == ".dockerignore":
        return True
    if name.endswith(BUILD_ONLY_SUFFIXES):
        return True
    return False


def _validate_pack_keep(all_files, pack_keep_list):
    keep = set()
    for raw in pack_keep_list:
        if any(ch in raw for ch in "*?["):
            raise ManifestError(f"PACK_KEEP 只接受完整相对路径，不支持通配: {raw}")
        rel = normalize_rel_path(raw)
        if rel not in all_files:
            raise ManifestError(f"PACK_KEEP 里的 '{rel}' 不是源码目录内的普通文件")
        if not is_sensitive_path(rel):
            raise ManifestError(f"PACK_KEEP 里的 '{rel}' 没有命中敏感规则，不需要放行")
        if _is_sensitive_in_dir(rel):
            raise ManifestError(f"{rel} 在凭据目录里，不能放行")
        keep.add(rel)
    return sorted(keep)


def build_expected_manifest(
    src_abs,
    protect_globs=(),
    config_globs=(),
    public_globs=(),
    pack_keep=(),
    exclude_globs=(),
    config_encrypt=False,
    delivery_mode="monolithic",
    config_materialize=(),
    start_cmd="",
    app_name="",
    version="",
    profile="serve",
    strict_partition=True,
    allow_symlinks=False,
    delivery_dir=None,
):
    """生成构建前唯一的 expected 清单。"""
    if delivery_mode not in ("monolithic", "partitioned"):
        raise ManifestError(f"未知 DELIVERY_MODE: {delivery_mode!r}")

    src_abs = os.path.abspath(src_abs)
    # 无论是否允许，先把 CONFIG_GLOBS 的 ** 在展开前拒绝
    config_pats = parse_pattern_list(config_globs)
    for pat in config_pats:
        validate_glob_pattern(pat, "CONFIG_GLOBS", allow_globstar=False)

    protect_pats = parse_pattern_list(protect_globs)
    for pat in protect_pats:
        validate_glob_pattern(pat, "PROTECT_GLOBS", allow_globstar=True)

    public_pats = parse_pattern_list(public_globs)
    for pat in public_pats:
        validate_glob_pattern(pat, "PUBLIC_GLOBS", allow_globstar=True)

    exclude_pats = parse_pattern_list(exclude_globs)
    for pat in exclude_pats:
        validate_glob_pattern(pat, "EXCLUDE_GLOBS", allow_globstar=True)

    all_files = scan_source_tree(src_abs, delivery_dir=delivery_dir)
    keep_list = _validate_pack_keep(all_files, parse_pattern_list(pack_keep))
    keep_set = set(keep_list)

    # 敏感文件（优先于公开规则）
    sensitive_dropped = sorted(
        rel for rel in all_files if is_sensitive_path(rel) and rel not in keep_set
    )
    sensitive_set = set(sensitive_dropped)

    # build_only 文件
    build_only = set(rel for rel in all_files if _is_build_only_file(rel))
    excluded_explicit = set(
        _select_by_patterns(all_files, exclude_pats, "EXCLUDE_GLOBS", allow_globstar=True, require_match=False)
    )

    # 受保护源码（Core）
    protected = _select_by_patterns(
        all_files, protect_pats, "PROTECT_GLOBS", allow_globstar=True, require_match=True
    )
    for rel in protected:
        base = rel.rsplit("/", 1)[-1]
        if base in ("__init__.py", "__main__.py"):
            raise ManifestError(
                f"拒绝编译包入口/初始化文件: {rel}（请将其留在 PUBLIC_GLOBS 中，把逻辑移到子模块）",
                exit_code=4,
            )
        if not rel.endswith(".py"):
            raise ManifestError(f"PROTECT_GLOBS 只能匹配 .py 文件: {rel}", exit_code=4)
        if rel in sensitive_set:
            raise ManifestError(f"受保护文件命中敏感规则，拒绝继续: {rel}", exit_code=4)
        if rel in keep_set:
            raise ManifestError(f"PACK_KEEP 不能覆盖受保护文件: {rel}", exit_code=4)

    # 入口检查（复用 compile_protect.protected_entries 的契约）
    if start_cmd:
        from compile_protect import protected_entries
        hits = protected_entries(start_cmd, protected)
        if hits:
            raise ManifestError(
                f"START_CMD 不能直接启动受保护的模块: {', '.join(hits)}。"
                ' 入口留明文，或改成 python -c "from 模块 import main; main()"',
                exit_code=6,
            )

    # 受保护配置（Policy）
    configs = []
    if config_encrypt:
        if not config_pats:
            raise ManifestError("CONFIG_ENCRYPT=on 时必须设置 CONFIG_GLOBS")
        configs = _select_by_patterns(
            all_files, config_pats, "CONFIG_GLOBS", allow_globstar=False, require_match=True
        )
        for rel in configs:
            if rel in sensitive_set:
                raise ManifestError(f"配置加密目标命中敏感规则: {rel}", exit_code=4)
    else:
        for pat in config_pats:
            # 即使 off，若写了也已校验 **
            pass

    materialize_list = parse_pattern_list(config_materialize)
    config_set = set(configs)
    for raw in materialize_list:
        rel = normalize_rel_path(raw)
        if rel not in config_set:
            raise ManifestError(f"CONFIG_MATERIALIZE 里的 '{rel}' 不在 CONFIG_GLOBS 匹配到的文件里")

    protected_set = set(protected)
    # 跨分区冲突检查
    core_policy_overlap = sorted(protected_set & config_set)
    if core_policy_overlap:
        raise ManifestError(f"文件同时归属 Core 与 Policy（跨分区冲突）: {core_policy_overlap}")

    # EXCLUDE_GLOBS 不得与受保护/策略/放行规则冲突（D02）
    excl_core_conflict = sorted(excluded_explicit & protected_set)
    if excl_core_conflict:
        raise ManifestError(f"EXCLUDE_GLOBS 与 PROTECT_GLOBS 冲突（请移除重叠）: {excl_core_conflict}")
    excl_pol_conflict = sorted(excluded_explicit & config_set)
    if excl_pol_conflict:
        raise ManifestError(f"EXCLUDE_GLOBS 与 CONFIG_GLOBS 冲突（请移除重叠）: {excl_pol_conflict}")
    excl_keep_conflict = sorted(excluded_explicit & keep_set)
    if excl_keep_conflict:
        raise ManifestError(f"EXCLUDE_GLOBS 与 PACK_KEEP 冲突（请移除重叠）: {excl_keep_conflict}")

    # 分区模式分类
    public = []
    if delivery_mode == "partitioned":
        if public_pats:
            public_selected = _select_by_patterns(
                all_files, public_pats, "PUBLIC_GLOBS", allow_globstar=True, require_match=True
            )
            public_set = set(public_selected)
            pub_core_conflict = sorted(public_set & protected_set)
            if pub_core_conflict:
                raise ManifestError(f"PUBLIC_GLOBS 与 PROTECT_GLOBS 冲突: {pub_core_conflict}")
            pub_pol_conflict = sorted(public_set & config_set)
            if pub_pol_conflict:
                raise ManifestError(f"PUBLIC_GLOBS 与 CONFIG_GLOBS 冲突: {pub_pol_conflict}")
            pub_sens_conflict = sorted(public_set & sensitive_set)
            if pub_sens_conflict:
                raise ManifestError(f"敏感规则优先于公开规则，拒绝将敏感文件列入 PUBLIC_GLOBS: {pub_sens_conflict}")
            pub_excl_conflict = sorted(public_set & excluded_explicit)
            if pub_excl_conflict:
                raise ManifestError(f"PUBLIC_GLOBS 与 EXCLUDE_GLOBS 冲突（请移除重叠）: {pub_excl_conflict}")
            pub_build_conflict = sorted(public_set & build_only)
            if pub_build_conflict:
                raise ManifestError(f"PUBLIC_GLOBS 命中仅构建/中间文件（禁止进入公开层）: {pub_build_conflict}")
            public = sorted(public_set)
        else:
            # 未显式指定 PUBLIC_GLOBS 时，除已分类项外的普通文件视为公开（但 strict_partition 下报错提示显式声明）
            if strict_partition:
                raise ManifestError(
                    "DELIVERY_MODE=partitioned 时必须显式声明 PUBLIC_GLOBS（列出公开入口、__init__.py 等）"
                )
            accounted = protected_set | config_set | sensitive_set | build_only | excluded_explicit
            public = sorted(rel for rel in all_files if rel not in accounted)

        # 检查是否还有未归属文件
        if strict_partition:
            accounted = set(public) | protected_set | config_set | sensitive_set | build_only | excluded_explicit
            unclassified = sorted(rel for rel in all_files if rel not in accounted)
            if unclassified:
                raise ManifestError(
                    f"分区模式下存在未归属文件，必须归入 PUBLIC_GLOBS / PROTECT_GLOBS / CONFIG_GLOBS / EXCLUDE_GLOBS: "
                    f"{unclassified[:10]}"
                )
    else:
        accounted = protected_set | config_set | sensitive_set | build_only | excluded_explicit
        public = sorted(rel for rel in all_files if rel not in accounted)

    return {
        "schema": MANIFEST_SCHEMA,
        "app_name": app_name,
        "version": version,
        "profile": profile,
        "delivery_mode": delivery_mode,
        "src_snapshot": {rel: all_files[rel] for rel in sorted(all_files)},
        "protected": protected,
        "policy": configs,
        "config_materialize": sorted(set(normalize_rel_path(x) for x in materialize_list)),
        "public": public,
        "pack_keep": keep_list,
        "excluded_sensitive": sensitive_dropped,
        "excluded_explicit": sorted(excluded_explicit),
        "build_only": sorted(build_only),
    }


def expected_so_prefix(rel_py):
    return os.path.splitext(rel_py)[0]


def is_valid_extension_name(rel_so, expected_rel_py, extension_suffixes=None, soabi=None):
    """核对 .so 相对路径是否匹配源模块与目标平台 EXTENSION_SUFFIXES / SOABI。"""
    if extension_suffixes is None:
        extension_suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    if soabi is None:
        soabi = sysconfig.get_config_var("SOABI")
    prefix = expected_so_prefix(expected_rel_py)
    if not rel_so.startswith(prefix):
        return False
    suffix = rel_so[len(prefix):]
    if suffix not in extension_suffixes:
        return False
    if soabi and suffix.startswith(".") and suffix != ".so":
        if soabi not in suffix:
            return False
    return True


def verify_compiler_output(expected, actual, extension_suffixes=None, soabi=None, extract_dir=None):
    """独立核对 expected 清单与编译器 actual 清单。

    要求：
      - expected.protected 与 actual.sources 集合完全相等；
      - 每个目标恰有一个符合平台 EXTENSION_SUFFIXES / SOABI 的扩展；
      - 映射中无重复产物路径、无源明文残留；
      - 若提供 artifacts 摘要记录且给出 extract_dir，核对磁盘字节 SHA-256 与大小（D03）。
    """
    errors = []
    exp_prot = set(expected.get("protected", []))
    act_sources = set(actual.get("sources", []))
    mapping = actual.get("mapping", {})
    artifacts = actual.get("artifacts") if isinstance(actual.get("artifacts"), dict) else None

    missing = sorted(exp_prot - act_sources)
    extra = sorted(act_sources - exp_prot)
    if missing:
        errors.append(f"编译器少报受保护文件: {missing}")
    if extra:
        errors.append(f"编译器多报未预期文件: {extra}")

    seen_outputs = set()
    if exp_prot and artifacts is None:
        errors.append("缺少编译产物证据字段 artifacts")
    for rel_py in sorted(exp_prot):
        outs = mapping.get(rel_py)
        if outs is None:
            errors.append(f"缺少编译产物映射: {rel_py}")
            continue
        if isinstance(outs, str):
            outs = [outs]
        if len(outs) != 1:
            errors.append(f"目标应恰有一个扩展产物，实际 {len(outs)} 个: {rel_py} -> {outs}")
            continue
        rel_so = normalize_rel_path(outs[0])
        if not is_valid_extension_name(rel_so, rel_py, extension_suffixes, soabi):
            errors.append(f"扩展名不符合当前平台 ABI/EXTENSION_SUFFIXES: {rel_py} -> {rel_so}")
        if rel_so in seen_outputs:
            errors.append(f"重复的编译产物路径: {rel_so}")
        seen_outputs.add(rel_so)
        if artifacts is not None:
            rec = artifacts.get(rel_so)
            if not isinstance(rec, dict):
                errors.append(f"缺少编译产物摘要记录: {rel_so}")
            else:
                if rec.get("source") and normalize_rel_path(rec["source"]) != rel_py:
                    errors.append(f"编译产物来源不匹配: {rel_so} 记录为 {rec.get('source')}，预期 {rel_py}")
                if rec.get("size") is None or rec.get("sha256") is None or not str(rec.get("sha256")):
                    errors.append(f"编译产物摘要记录缺少 size 或 sha256: {rel_so}")
                elif extract_dir:
                    disk_path = os.path.join(extract_dir, rel_so)
                    if not os.path.isfile(disk_path) or os.path.islink(disk_path):
                        errors.append(f"编译产物缺失或非普通文件: {rel_so}")
                    else:
                        if os.path.getsize(disk_path) != int(rec["size"]):
                            errors.append(f"编译产物大小与摘要记录不符: {rel_so}")
                        if sha256_file(disk_path) != rec["sha256"]:
                            errors.append(f"编译产物 SHA-256 与摘要记录不符: {rel_so}")

    return errors


def verify_delivery_inventory(expected, actual_files, require_no_unknown=False, extension_suffixes=None, soabi=None):
    """独立核对最终交付物文件列表（inventory）。"""
    errors = []
    file_set = set(actual_files)
    exp_prot = set(expected.get("protected", []))
    exp_policy = set(expected.get("policy", []))
    exp_public = set(expected.get("public", []))

    for rel in sorted(exp_prot):
        if rel in file_set:
            errors.append(f"受保护源码明文仍存在于交付物: {rel}")
        base = expected_so_prefix(rel)
        matches = [
            f for f in file_set
            if is_valid_extension_name(f, rel, extension_suffixes, soabi)
        ]
        if len(matches) != 1:
            errors.append(f"受保护模块应恰有一个合法扩展（{base}*.so），实际匹配: {matches}")

    for rel in sorted(file_set):
        if rel.endswith((".c", ".pyx")):
            errors.append(f"交付物残留中间产物: {rel}")
        if rel == "pack.conf":
            errors.append("交付物包含 pack.conf")
        if is_sensitive_path(rel) and rel not in set(expected.get("pack_keep", [])):
            errors.append(f"交付物包含敏感文件: {rel}")

    for rel in sorted(exp_policy):
        if rel in file_set:
            errors.append(f"受保护配置明文仍存在于交付物: {rel}")

    if require_no_unknown:
        allowed_prefixes = (".kiln/",)
        known = set(exp_public)
        for rel in exp_prot:
            known.update(
                f for f in file_set
                if is_valid_extension_name(f, rel, extension_suffixes, soabi)
            )
        for rel in exp_policy:
            known.add(rel + ".enc")
        unknown = sorted(
            f for f in file_set
            if f not in known and not f.startswith(allowed_prefixes)
        )
        if unknown:
            errors.append(f"交付物中存在未解释的未知文件: {unknown}")

    return errors


def verify_view_inventory(
    expected,
    view,
    actual_files,
    extension_suffixes=None,
    soabi=None,
):
    """三向视角清单核对（P0-2）：支持 runtime / core / policy / assembled / monolithic 五种视角。"""
    errors = []
    file_set = set(actual_files)
    exp_prot = set(expected.get("protected", []))
    exp_policy = set(expected.get("policy", []))
    exp_public = set(expected.get("public", []))
    pack_keep = set(expected.get("pack_keep", []))

    for rel in sorted(file_set):
        if rel.endswith((".c", ".pyx")):
            errors.append(f"[{view}] 残留中间产物: {rel}")
        if rel == "pack.conf":
            errors.append(f"[{view}] 禁止包含 pack.conf")
        if is_sensitive_path(rel) and rel not in pack_keep:
            errors.append(f"[{view}] 禁止包含敏感文件: {rel}")

    if view == "runtime":
        # runtime 只能含 public，绝不含 protected 源码/.so 或 policy 明文
        for rel in sorted(exp_prot):
            if rel in file_set:
                errors.append(f"[runtime] 受保护源码明文泄漏到 Runtime: {rel}")
            matches = [f for f in file_set if is_valid_extension_name(f, rel, extension_suffixes, soabi)]
            if matches:
                errors.append(f"[runtime] Core 扩展泄漏到 Runtime: {matches}")
        for rel in sorted(exp_policy):
            if rel in file_set:
                errors.append(f"[runtime] Policy 明文泄漏到 Runtime: {rel}")
        unknown = sorted(f for f in file_set if f not in exp_public and not f.startswith(".kiln/"))
        if unknown:
            errors.append(f"[runtime] 存在未归属的未知文件: {unknown}")
    elif view == "core":
        # core 只能含 protected 对应的合法扩展
        seen_known = set()
        for rel in sorted(exp_prot):
            if rel in file_set:
                errors.append(f"[core] 受保护源码明文泄漏到 Core: {rel}")
            matches = [f for f in file_set if is_valid_extension_name(f, rel, extension_suffixes, soabi)]
            if len(matches) != 1:
                errors.append(f"[core] 受保护模块应恰有一个合法扩展（{rel}），实际: {matches}")
            seen_known.update(matches)
        unknown = sorted(file_set - seen_known)
        if unknown:
            errors.append(f"[core] 存在非 Core 产物文件: {unknown}")
    elif view == "policy":
        missing = sorted(exp_policy - file_set)
        extra = sorted(file_set - exp_policy)
        if missing:
            errors.append(f"[policy] 缺少声明的策略文件: {missing}")
        if extra:
            errors.append(f"[policy] 存在未声明的额外文件: {extra}")
    elif view in ("assembled", "monolithic"):
        require_no_unknown = (view == "assembled")
        errors.extend(
            verify_delivery_inventory(
                expected,
                actual_files,
                require_no_unknown=require_no_unknown,
                extension_suffixes=extension_suffixes,
                soabi=soabi,
            )
        )
    else:
        raise ManifestError(f"未知 inventory 视角: {view!r}")
    return errors


def _cmd_build(args):
    req = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
    manifest = build_expected_manifest(
        src_abs=req["src_abs"],
        protect_globs=req.get("protect_globs", []),
        config_globs=req.get("config_globs", []),
        public_globs=req.get("public_globs", []),
        pack_keep=req.get("pack_keep", []),
        exclude_globs=req.get("exclude_globs", []),
        config_encrypt=bool(req.get("config_encrypt", False)),
        delivery_mode=req.get("delivery_mode", "monolithic"),
        config_materialize=req.get("config_materialize", []),
        start_cmd=req.get("start_cmd", ""),
        app_name=req.get("app_name", ""),
        version=req.get("version", ""),
        profile=req.get("profile", "serve"),
        strict_partition=bool(req.get("strict_partition", True)),
        delivery_dir=req.get("delivery_dir"),
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


def _cmd_validate_output_dir(args):
    validate_output_dir(args.output_dir, src_abs=args.src_abs)
    return 0


def _cmd_validate_delivery_dir(args):
    validate_delivery_dir(args.delivery_dir, src_abs=args.src_abs, project_root=args.project_root)
    return 0


def _cmd_current_generation(args):
    print(get_delivery_generation(args.delivery_dir))
    return 0


def _copy_release_files(cand_src, target_dir):
    import shutil

    for fn in ("runtime.tar", "core.kpkg", "manifest.json", "policy.kpkg"):
        src_f = cand_src / fn
        if src_f.is_file():
            dst_f = target_dir / fn
            shutil.copy2(src_f, dst_f)
            with open(dst_f, "rb") as df:
                os.fsync(df.fileno())
    marker = target_dir / DELIVERY_MARKER_NAME
    with open(marker, "w", encoding="utf-8") as mf:
        mf.write(DELIVERY_MARKER_PREFIX + "\n")
        mf.flush()
        os.fsync(mf.fileno())


def _fsync_dir(dir_path):
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def commit_delivery_dir(
    candidate_dir,
    delivery_dir,
    src_abs=None,
    project_root=None,
    expected_generation=None,
    migrate_legacy=False,
):
    """不可变版本目录 + 单次原子切换受管入口 + 代次乐观并发检查（P07 / P08）。"""
    import fcntl
    import shutil
    import tempfile
    import time

    norm = os.path.normpath(delivery_dir)
    cand_src = Path(candidate_dir)
    if not cand_src.is_dir():
        raise ManifestError(f"候选交付目录不存在: {candidate_dir}")
    for req in ("runtime.tar", "core.kpkg", "manifest.json"):
        if not (cand_src / req).is_file():
            raise ManifestError(f"候选交付目录缺少必需文件: {req}")

    parent = Path(norm).parent
    name = Path(norm).name
    parent.mkdir(parents=True, exist_ok=True)
    lock_path = parent / f".{name}.kiln-publish.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            validate_delivery_dir(norm, src_abs=src_abs, project_root=project_root)
            current_gen = get_delivery_generation(norm)
            if expected_generation is not None and current_gen != expected_generation:
                raise ManifestError(
                    f"目标交付目录代次已变化（预期 {expected_generation}，实际 {current_gen}），"
                    "检测到并发覆盖冲突，请重新构建",
                    exit_code=1,
                )

            if os.path.exists(norm) and not os.path.islink(norm) and os.path.isdir(norm):
                entries = os.listdir(norm)
                if entries and not migrate_legacy:
                    raise ManifestError(
                        f"DELIVERY_DIR ({norm}) 是旧版实体目录，无法在不移走原件的情况下原子切换为受管版本链接；"
                        "请显式传入 --migrate-legacy 迁移（原目录会保留为 .prev-*）",
                        exit_code=2,
                    )

            releases_root = parent / f".{name}.releases"
            releases_root.mkdir(parents=True, exist_ok=True)
            gen_name = f"gen-{time.time_ns()}-{os.getpid()}"
            gen_dir = releases_root / gen_name
            tmp_gen = Path(tempfile.mkdtemp(prefix=f".{name}.commit-", dir=str(releases_root)))
            try:
                _copy_release_files(cand_src, tmp_gen)
                _fsync_dir(tmp_gen)
                os.rename(tmp_gen, gen_dir)
                _fsync_dir(releases_root)
            except BaseException:
                shutil.rmtree(tmp_gen, ignore_errors=True)
                raise

            tmp_link = parent / f".{name}.link-{os.getpid()}-{time.time_ns()}"
            try:
                os.symlink(os.path.relpath(gen_dir, parent), tmp_link)
                if os.path.islink(norm) or not os.path.exists(norm):
                    os.replace(tmp_link, norm)
                elif os.path.isdir(norm):
                    entries = os.listdir(norm)
                    if not entries:
                        os.rmdir(norm)
                        os.replace(tmp_link, norm)
                    else:
                        # 仅在显式 migrate_legacy=True 时执行旧实体目录迁移，并保留原件
                        old_dir = parent / f".{name}.prev-{os.getpid()}-{time.time_ns()}"
                        os.rename(norm, old_dir)
                        try:
                            os.replace(tmp_link, norm)
                        except BaseException:
                            os.rename(old_dir, norm)
                            raise
                _fsync_dir(parent)
                return norm
            except BaseException:
                if os.path.lexists(tmp_link):
                    os.unlink(tmp_link)
                raise
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def _cmd_commit_delivery(args):
    commit_delivery_dir(
        args.candidate,
        args.delivery_dir,
        src_abs=args.src_abs,
        project_root=args.project_root,
        expected_generation=args.expected_generation,
        migrate_legacy=bool(args.migrate_legacy),
    )
    return 0


def _cmd_verify_actual(args):
    expected = json.loads(Path(args.expected).read_text(encoding="utf-8"))
    actual = json.loads(Path(args.actual).read_text(encoding="utf-8"))
    errors = verify_compiler_output(expected, actual)
    if errors:
        for e in errors:
            print(f"!! {e}", file=sys.stderr)
        return 1
    print("expected/actual 清单核对一致")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="kiln-pack 文件选择与清单校验")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="生成 expected 清单")
    p_build.add_argument("--input-json", required=True)
    p_build.add_argument("--output", required=True)
    p_build.set_defaults(func=_cmd_build)

    p_out = sub.add_parser("validate-output-dir", help="校验 OUTPUT_DIR 安全性")
    p_out.add_argument("--output-dir", required=True)
    p_out.add_argument("--src-abs", default=None)
    p_out.set_defaults(func=_cmd_validate_output_dir)

    p_del = sub.add_parser("validate-delivery-dir", help="校验 DELIVERY_DIR 安全性（防误删）")
    p_del.add_argument("--delivery-dir", required=True)
    p_del.add_argument("--src-abs", default=None)
    p_del.add_argument("--project-root", default=None)
    p_del.set_defaults(func=_cmd_validate_delivery_dir)

    p_gen = sub.add_parser("current-generation", help="获取交付目录当前代次标识")
    p_gen.add_argument("--delivery-dir", required=True)
    p_gen.set_defaults(func=_cmd_current_generation)

    p_cd = sub.add_parser("commit-delivery", help="原子切换受管交付目录并校验代次并发冲突")
    p_cd.add_argument("--candidate", required=True)
    p_cd.add_argument("--delivery-dir", required=True)
    p_cd.add_argument("--src-abs", default=None)
    p_cd.add_argument("--project-root", default=None)
    p_cd.add_argument("--expected-generation", default=None)
    p_cd.add_argument("--migrate-legacy", action="store_true")
    p_cd.set_defaults(func=_cmd_commit_delivery)

    p_va = sub.add_parser("verify-actual", help="独立核对 expected 与 actual 编译清单")
    p_va.add_argument("--expected", required=True)
    p_va.add_argument("--actual", required=True)
    p_va.set_defaults(func=_cmd_verify_actual)

    try:
        args = parser.parse_args(argv)
        return args.func(args)
    except ManifestError as exc:
        print(f"!! {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
