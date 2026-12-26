#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""把受保护的 .py 编译成原生扩展模块（.so），删除对应明文源码。

在镜像的构建阶段执行，不进入最终运行镜像。
用法:
    python compile_protect.py <SRC_ROOT> --files-json <targets.json> [--actual-out <actual.json>] [--strict]
    python compile_protect.py <SRC_ROOT> <glob> [<glob> ...]   # 兼容旧调用方式

对每个目标 .py:
  1. 用 Cython 编译成同名 .so（import 方式完全不变）；
  2. 仅对本次生成的 .so 执行 strip 符号表（严格模式下缺失或非零退出直接失败）；
  3. 删除原始 .py 和编译中间产物 .c；
  4. 校验每个目标恰有一个符合平台 EXTENSION_SUFFIXES / SOABI 的扩展；
  5. 输出 actual 清单 JSON（源路径 -> 扩展路径、SHA-256、平台 ABI 信息）；
  6. 做一次 import 自检，校验实际加载的 origin/loader 来自 root 下的预期 .so。
"""
import argparse
import glob as globmod
import hashlib
import importlib
import importlib.machinery
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig

# START_CMD 里由 python 直接启动的目标：python [选项] -m 模块，或 python [选项] 脚本.py。
ENTRY_PATTERN = re.compile(
    r"(?:^|[\s;&|(])(?:\S*/)?python[0-9.]*\s+(?:-(?![mc]\b)\S+\s+)*"
    r"(?:-m\s+(?P<module>[\w.]+)|(?P<script>[^\s;&|()\"']+\.py))(?=$|[\s;&|)])"
)


def protected_entries(start_cmd, protected_rels):
    """返回 START_CMD 里用 python 直接启动、却会被编成 .so 的目标。

    .so 里没有字节码，python -m 会报 No code object available；脚本的 .py 已经删了，也找不到文件。
    import 自检查不出来，要到运行时才炸，所以打包时就拦下。
    """
    protected = {os.path.normpath(rel) for rel in protected_rels}
    hits = []
    for match in ENTRY_PATTERN.finditer(start_cmd):
        module, script = match.group("module"), match.group("script")
        if module:
            path = module.replace(".", os.sep)
            if {path + ".py", os.path.join(path, "__main__.py")} & protected:
                hits.append(f"python -m {module}")
        else:
            path = os.path.normpath(script)
            app_prefix = os.sep + "app" + os.sep
            if path.startswith(app_prefix):
                path = path[len(app_prefix):]
            if path in protected:
                hits.append(f"python {script}")
    return hits


def missing_gpu_driver(exc):
    """这个 import 错误是不是因为缺 GPU 驱动的库。

    这些库由驱动提供，运行时才挂进容器，docker build 里本来就没有。SGLang 的 sgl_kernel 这类
    框架一 import 就要 libcuda.so.1，在 builder 里必定失败，但和编译产物好不好没有关系。
    """
    return re.search(r"lib(cuda|nvcuda|nvidia[-\w]*)\.so", str(exc)) is not None


def check_entries(root, targets):
    start_cmd_file = os.path.join(root, ".kiln", "start_cmd.sh")
    if not os.path.exists(start_cmd_file):
        return
    with open(start_cmd_file, encoding="utf-8") as f:
        start_cmd = f.read()
    hits = protected_entries(start_cmd, [os.path.relpath(t, root) for t in targets])
    if hits:
        print(f"!! START_CMD 不能直接启动受保护的模块: {', '.join(hits)}", file=sys.stderr)
        print("!! 编成 .so 后没有字节码，这样启动会失败。入口留明文，或改成", file=sys.stderr)
        print('!! python -c "from 模块 import main; main()"', file=sys.stderr)
        sys.exit(6)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_generated_extensions(target_py, root):
    """查找与 target_py 对应的、符合平台 EXTENSION_SUFFIXES 的扩展文件。"""
    prefix = os.path.splitext(target_py)[0]
    suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    soabi = sysconfig.get_config_var("SOABI")
    found = []
    for suf in suffixes:
        cand = prefix + suf
        if os.path.isfile(cand) and not os.path.islink(cand):
            if soabi and suf.startswith(".") and suf != ".so" and soabi not in suf:
                continue
            found.append(os.path.relpath(cand, root).replace(os.sep, "/"))
    return sorted(set(found))


def _strip_single(so_path, strict=False):
    """仅对本次生成的单个 .so 执行 strip。"""
    strip_bin = shutil.which("strip")
    if not strip_bin:
        msg = f"未找到 strip 工具，无法剥离符号表: {so_path}"
        if strict:
            raise RuntimeError(msg)
        print(f"  [WARN] {msg}", file=sys.stderr)
        return False
    proc = subprocess.run([strip_bin, so_path], check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        msg = f"strip 失败（码 {proc.returncode}）: {so_path} {detail}".strip()
        if strict:
            raise RuntimeError(msg)
        print(f"  [WARN] {msg}", file=sys.stderr)
        return False
    return True


def verify_import_origin(mod_name, expected_so_abs, importer=None):
    """检查导入模块的真实 origin 和 loader，防止误载底座同名包。"""
    if importer is None:
        importer = importlib.import_module
    mod = importer(mod_name)
    spec = getattr(mod, "__spec__", None)
    origin = getattr(spec, "origin", None) or getattr(mod, "__file__", None)
    if not origin:
        raise RuntimeError(f"模块 {mod_name} 缺少 origin/__file__，无法确认加载来源")
    origin_real = os.path.realpath(origin)
    expected_real = os.path.realpath(expected_so_abs)
    if origin_real != expected_real:
        raise RuntimeError(
            f"模块 {mod_name} 加载来源不匹配（可能误载底座同名包）: "
            f"actual={origin_real}, expected={expected_real}"
        )
    loader = getattr(spec, "loader", None)
    if loader is not None and not isinstance(loader, importlib.machinery.ExtensionFileLoader):
        # 兼容部分测试替身，真实运行要求标准 ExtensionFileLoader
        if loader.__class__.__name__ != "ExtensionFileLoader":
            raise RuntimeError(
                f"模块 {mod_name} 未使用标准 ExtensionFileLoader: {type(loader).__name__}"
            )
    return origin_real


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def _resolve_targets_from_globs(root, patterns):
    targets = []
    seen = set()
    for pat in patterns:
        matches = sorted(globmod.glob(os.path.join(root, pat), recursive=True))
        if not matches:
            print(f"!! glob 没有匹配到任何文件: {pat}", file=sys.stderr)
            sys.exit(3)
        for m in matches:
            norm = os.path.normpath(m)
            if os.path.islink(norm) or not os.path.isfile(norm):
                print(f"!! 目标不是普通文件: {norm}", file=sys.stderr)
                sys.exit(4)
            base = os.path.basename(norm)
            if base in ("__init__.py", "__main__.py"):
                print(f"!! 拒绝编译包入口/初始化文件: {norm}", file=sys.stderr)
                sys.exit(4)
            if norm not in seen:
                seen.add(norm)
                targets.append(norm)
    return sorted(targets)


def _resolve_targets_from_json(root, files_json):
    with open(files_json, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        rels = data.get("protected", [])
    elif isinstance(data, list):
        rels = data
    else:
        raise ValueError("files-json 必须是列表或包含 protected 键的对象")
    targets = []
    seen = set()
    for rel in rels:
        abs_path = os.path.normpath(os.path.join(root, rel))
        if os.path.islink(abs_path) or not os.path.isfile(abs_path):
            print(f"!! 清单里的目标不是普通文件: {rel}", file=sys.stderr)
            sys.exit(4)
        base = os.path.basename(abs_path)
        if base in ("__init__.py", "__main__.py"):
            print(f"!! 拒绝编译包入口/初始化文件: {rel}", file=sys.stderr)
            sys.exit(4)
        if abs_path not in seen:
            seen.add(abs_path)
            targets.append(abs_path)
    return sorted(targets)


def main(argv=None):
    parser = argparse.ArgumentParser(description="kiln-pack Cython 编译保护")
    parser.add_argument("root", help="源码根目录")
    parser.add_argument("patterns", nargs="*", help="旧式 glob 模式（未指定 --files-json 时使用）")
    parser.add_argument("--files-json", default=None, help="由 manifest.py 生成的显式目标列表 JSON")
    parser.add_argument("--actual-out", default=None, help="输出 actual 编译清单 JSON 路径")
    parser.add_argument("--strict", action="store_true", help="严格模式：strip 缺失或失败时报错退出")
    parser.add_argument("--skip-import-check", action="store_true", help="跳过 import 自检（仅限无驱动构建，须在目标环境补验）")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.root)
    if args.files_json:
        targets = _resolve_targets_from_json(root, args.files_json)
    elif args.patterns:
        targets = _resolve_targets_from_globs(root, args.patterns)
    else:
        parser.print_help()
        return 2

    if not targets:
        print("没有需要编译的文件", file=sys.stderr)
        return 3

    check_entries(root, targets)

    build_dir = os.path.join(root, "build")
    build_existed_before = os.path.isdir(build_dir)

    # 逐个编译成 .so。--no-docstrings 连文档字符串一起去掉，减少可读信息。
    for f in targets:
        run([
            sys.executable, "-m", "Cython.Build.Cythonize",
            "-3", "-i", "-q", "--no-docstrings", "-X", "binding=True", f,
        ])

    # 仅收集和 strip 本次生成的扩展，绝不遍历 strip 无关 .so。
    mapping = {}
    artifacts = {}
    generated_so_list = []
    for f in targets:
        rel_py = os.path.relpath(f, root).replace(os.sep, "/")
        exts = _find_generated_extensions(f, root)
        if len(exts) != 1:
            print(f"!! 编译后未找到唯一合法扩展（预期 1 个，实际 {len(exts)} 个）: {rel_py} -> {exts}", file=sys.stderr)
            return 5
        rel_so = exts[0]
        so_abs = os.path.join(root, rel_so)
        _strip_single(so_abs, strict=args.strict)
        mapping[rel_py] = rel_so
        artifacts[rel_so] = {
            "source": rel_py,
            "sha256": _sha256(so_abs),
            "size": os.path.getsize(so_abs),
        }
        generated_so_list.append((f, rel_py, rel_so, so_abs))

    # 删除明文源码与中间产物
    removed = []
    for f in targets:
        for ext in (".py", ".c"):
            p = os.path.splitext(f)[0] + ext
            if os.path.exists(p):
                os.remove(p)
                removed.append(p)
    print("已删除明文:", *[os.path.relpath(p, root) for p in removed])

    # 仅清理本次 Cython/distutils 新建的 build/ 目录，绝不删除项目原本就有的 build/。
    if not build_existed_before and os.path.isdir(build_dir):
        shutil.rmtree(build_dir, ignore_errors=True)
        print("已清理本次编译中间目录:", os.path.relpath(build_dir, root))

    kiln_dir = os.path.join(root, ".kiln")
    rels = [os.path.relpath(t, root).replace(os.sep, "/") for t in targets]
    actual_manifest = {
        "schema": "kiln.actual.v1",
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "soabi": sysconfig.get_config_var("SOABI"),
        "extension_suffixes": list(importlib.machinery.EXTENSION_SUFFIXES),
        "sources": sorted(rels),
        "mapping": dict(sorted(mapping.items())),
        "artifacts": dict(sorted(artifacts.items())),
    }

    if args.actual_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.actual_out)), exist_ok=True)
        with open(args.actual_out, "w", encoding="utf-8") as fh:
            json.dump(actual_manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        print("已写入 actual 清单:", args.actual_out)

    # 保留旧诊断文件 .kiln/protected.list（供诊断与旧工具兼容）
    if os.path.isdir(kiln_dir):
        with open(os.path.join(kiln_dir, "protected.list"), "w", encoding="utf-8") as fh:
            for rel in sorted(rels):
                fh.write(rel + os.linesep)
        with open(os.path.join(kiln_dir, "actual-compile.json"), "w", encoding="utf-8") as fh:
            json.dump(actual_manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")

    print("编译完成，产物:")
    for _f, _rel_py, rel_so, _so_abs in generated_so_list:
        print("  ", rel_so)

    if args.skip_import_check:
        print("  [WARN] 已显式跳过 import 自检，必须在目标运行环境中完成加载验收。")
        return 0

    # import 自检：确保编译产物本身能被正常加载，且来源是 root 下的预期 .so。
    sys.path.insert(0, root)
    passed = []
    for _f, rel_py, _rel_so, so_abs in generated_so_list:
        mod = os.path.splitext(rel_py)[0].replace("/", ".")
        try:
            verify_import_origin(mod, so_abs)
            passed.append(mod)
        except Exception as e:  # noqa: BLE001
            if not missing_gpu_driver(e):
                print(f"!! 自检失败：import {mod} 出错: {e}", file=sys.stderr)
                return 5
            print(f"  [WARN] 构建阶段没有 GPU 驱动，跳过 {mod} 的 import 自检（{e}），要靠验收在有卡的容器里确认。")
    if passed:
        print("import 自检通过:", ", ".join(passed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
