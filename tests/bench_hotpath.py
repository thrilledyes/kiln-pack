# SPDX-License-Identifier: Apache-2.0
"""零热路径开销结构审计与 A/B/C 配对基准脚本。

用途：
  1. 结构审计：检查公开请求入口源码是否引入禁止的热路径保护调用（kiln_config/decrypt/lock/import hook）；
     严格拒绝缺失函数、重复同名函数、语法错误、空检查集，避免假通过；
     支持普通函数、async def、类方法（Class.method）以及别名导入（import ... as ... / from ... import ... as ...）。
  2. 性能对照框架：固定配置交替运行 B（单镜像基线，加载同一批 .so）与 C（分区装配后加载同一批 .so），
     记录原始样本、中位数、p95、p99；无硬件/GPU 时显式输出 NOT_RUN_NO_HARDWARE，绝不伪造 PASS。
"""
import argparse
import ast
import json
import statistics
import sys
from pathlib import Path

FORBIDDEN_HOTPATH_CALLS = frozenset((
    "load_yaml",
    "decrypt_bytes",
    "verify_manifest_signature",
    "assemble_bundle",
    "unpack_kpkg_bytes",
    "parse_key",
    "load_key_from_source",
    "read_key_file",
    "kiln_config",
))

FORBIDDEN_MODULE_NAMES = frozenset((
    "kiln_config",
    "encrypt_config",
    "partition",
    "assemble",
))


def _collect_aliases(tree):
    """收集文件级和局部别名映射：alias -> canonical_name。"""
    aliases = {}
    module_aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                target = alias.name.split(".")[-1]
                aliases[local] = target
                if any(part in FORBIDDEN_MODULE_NAMES for part in alias.name.split(".")):
                    module_aliases.add(local)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            mod_hit = any(part in FORBIDDEN_MODULE_NAMES for part in mod.split("."))
            for alias in node.names:
                local = alias.asname or alias.name
                aliases[local] = alias.name
                if mod_hit:
                    aliases[local] = alias.name
                    if alias.name in FORBIDDEN_HOTPATH_CALLS:
                        module_aliases.add(local)
    return aliases, module_aliases


def _find_target_nodes(tree, func_spec):
    """查找目标函数节点，支持 func_name 或 ClassName.method_name。"""
    matches = []
    if "." in func_spec:
        cls_name, method_name = func_spec.split(".", 1)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == cls_name:
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == method_name:
                        matches.append(item)
    else:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_spec:
                matches.append(node)
    return matches


def audit_hotpath_function(file_path, func_name):
    """AST 审计指定请求处理函数内部是否出现禁止的保护/解密/装配调用。"""
    p = Path(file_path)
    if not func_name or not str(func_name).strip():
        return {
            "file": str(file_path),
            "function": func_name,
            "added_protection_ops": None,
            "findings": ["目标函数名为空（空检查集禁止 PASS）"],
            "status": "ERROR",
        }
    if not p.is_file():
        return {
            "file": str(file_path),
            "function": func_name,
            "added_protection_ops": None,
            "findings": [f"文件不存在: {file_path}"],
            "status": "ERROR",
        }
    try:
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(file_path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        return {
            "file": str(file_path),
            "function": func_name,
            "added_protection_ops": None,
            "findings": [f"无法解析源码: {exc}"],
            "status": "ERROR",
        }

    matches = _find_target_nodes(tree, func_name.strip())
    if not matches:
        return {
            "file": str(file_path),
            "function": func_name,
            "added_protection_ops": None,
            "findings": [f"未找到目标函数/方法: {func_name}（拒绝假 PASS）"],
            "status": "FAIL",
        }
    if len(matches) > 1:
        lines = [m.lineno for m in matches]
        return {
            "file": str(file_path),
            "function": func_name,
            "added_protection_ops": None,
            "findings": [f"存在多个同名函数定义（行 {lines}），请使用 Class.method 或消除歧义"],
            "status": "ERROR",
        }

    target_node = matches[0]
    aliases, module_aliases = _collect_aliases(tree)
    findings = []
    for sub in ast.walk(target_node):
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            if isinstance(sub, ast.Import):
                for alias in sub.names:
                    if any(part in FORBIDDEN_MODULE_NAMES for part in alias.name.split(".")):
                        findings.append(f"line {sub.lineno}: 函数内禁止延迟导入受保护模块 {alias.name}")
            else:
                mod = sub.module or ""
                if any(part in FORBIDDEN_MODULE_NAMES for part in mod.split(".")):
                    findings.append(f"line {sub.lineno}: 函数内禁止延迟导入 {mod}")
            continue
        if isinstance(sub, ast.Call):
            callee = None
            resolved = None
            if isinstance(sub.func, ast.Name):
                callee = sub.func.id
                resolved = aliases.get(callee, callee)
            elif isinstance(sub.func, ast.Attribute):
                callee = sub.func.attr
                resolved = aliases.get(callee, callee)
                if isinstance(sub.func.value, ast.Name) and sub.func.value.id in module_aliases:
                    if callee in FORBIDDEN_HOTPATH_CALLS or resolved in FORBIDDEN_HOTPATH_CALLS:
                        findings.append(f"line {sub.lineno}: 禁止的热路径调用 {sub.func.value.id}.{callee} -> {resolved}")
                        continue
            if callee in FORBIDDEN_HOTPATH_CALLS or resolved in FORBIDDEN_HOTPATH_CALLS:
                detail = f"{callee} -> {resolved}" if resolved != callee else callee
                findings.append(f"line {sub.lineno}: 禁止的热路径调用 {detail}")

    return {
        "file": str(file_path),
        "function": func_name,
        "line": target_node.lineno,
        "added_protection_ops": len(findings),
        "findings": findings,
        "status": "PASS" if not findings else "FAIL",
    }


def summarize_samples(samples_ms):
    if not samples_ms:
        return None
    ordered = sorted(samples_ms)
    n = len(ordered)

    def pct(p):
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return ordered[idx]

    return {
        "n": n,
        "median_ms": round(statistics.median(ordered), 6),
        "p95_ms": round(pct(95), 6),
        "p99_ms": round(pct(99), 6),
        "min_ms": round(ordered[0], 6),
        "max_ms": round(ordered[-1], 6),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="kiln-pack 零热路径开销结构审计与 A/B/C 基准")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_audit = sub.add_parser("audit", help="AST 检查热路径函数是否包含保护调用")
    p_audit.add_argument("--file", required=True)
    p_audit.add_argument("--func", action="append", required=True, help="目标函数或 Class.method，可重复传入")
    p_audit.add_argument("--out", default=None)

    p_bench = sub.add_parser("bench-status", help="输出 A/B/C 硬件基准占位报告（无卡环境）")
    p_bench.add_argument("--out", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "audit":
        funcs = [f for f in (args.func or []) if f is not None]
        if not funcs:
            print(json.dumps({"status": "ERROR", "reason": "空检查集"}, ensure_ascii=False))
            return 1
        if len(funcs) == 1:
            res = audit_hotpath_function(args.file, funcs[0])
            text = json.dumps(res, ensure_ascii=False, indent=2) + "\n"
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
            print(text, end="")
            return 0 if res["status"] == "PASS" else 1
        results = [audit_hotpath_function(args.file, fn) for fn in funcs]
        overall = "PASS" if all(r["status"] == "PASS" for r in results) else "FAIL"
        payload = {"status": overall, "results": results}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        print(text, end="")
        return 0 if overall == "PASS" else 1

    report = {
        "schema": "kiln.hotpath_bench.v1",
        "hardware_status": "NOT_RUN_NO_HARDWARE",
        "structural_note": "结构检查通过不等于硬件性能已验证；须在目标 GPU/NPU 固定环境下交替运行至少 5 组 B/C 配对轮次。",
        "groups": {
            "A_raw": None,
            "B_monolithic_same_so": None,
            "C_partitioned_same_so": None,
        },
        "metrics_required": [
            "tpot_p50_ms", "tpot_p95_ms", "tpot_p99_ms",
            "ttft_ms", "throughput_tok_s", "cpu_step_ms",
            "peak_vram_mb", "graph_breaks", "captured_buckets", "replay_hits",
        ],
    }
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
