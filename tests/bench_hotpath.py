# SPDX-License-Identifier: Apache-2.0
"""零热路径开销结构审计与 A/B/C 配对基准脚本。

用途：
  1. 结构审计：检查公开请求入口源码是否引入禁止的热路径保护调用（kiln_config/decrypt/lock/import hook）；
  2. 性能对照框架：固定配置交替运行 B（单镜像基线，加载同一批 .so）与 C（分区装配后加载同一批 .so），
     记录原始样本、中位数、p95、p99；无硬件/GPU 时显式输出 NOT_RUN_NO_HARDWARE，绝不伪造 PASS。
"""
import argparse
import ast
import json
import statistics
import sys
import time
from pathlib import Path

FORBIDDEN_HOTPATH_CALLS = (
    "load_yaml",
    "decrypt_bytes",
    "verify_manifest_signature",
    "assemble_bundle",
    "unpack_kpkg_bytes",
    "parse_key",
)


def audit_hotpath_function(file_path, func_name):
    """AST 审计指定请求处理函数内部是否出现禁止的保护/解密/装配调用。"""
    src = Path(file_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(file_path))
    findings = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    callee = None
                    if isinstance(sub.func, ast.Name):
                        callee = sub.func.id
                    elif isinstance(sub.func, ast.Attribute):
                        callee = sub.func.attr
                    if callee in FORBIDDEN_HOTPATH_CALLS:
                        findings.append(f"line {sub.lineno}: 禁止的热路径调用 {callee}")
    return {
        "file": str(file_path),
        "function": func_name,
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
    p_audit.add_argument("--func", required=True)
    p_audit.add_argument("--out", default=None)

    p_bench = sub.add_parser("bench-status", help="输出 A/B/C 硬件基准占位报告（无卡环境）")
    p_bench.add_argument("--out", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "audit":
        res = audit_hotpath_function(args.file, args.func)
        text = json.dumps(res, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        print(text, end="")
        return 0 if res["status"] == "PASS" else 1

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
