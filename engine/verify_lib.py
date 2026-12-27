#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 验收共用逻辑与统一运行器（仅依赖标准库）：
  1. 统一状态模型：PASS / FAIL / ERROR / SKIP / UNKNOWN（只有全部必需项 PASS 才通过）；
  2. loss 解析与收敛校验：支持引号、科学计数法、自定义 LOSS_TAG，拒绝中途 NaN/Inf/溢出/单点；
  3. 流式 docker save / OCI 归档逐层扫描：支持 plain tar、gzip、zstd，区分未命中与工具错误；
  4. 日志与 checkpoint 机密标记泄漏扫描（仅输出标记名，绝不打印标记值）；
  5. stop / PID 1 结果判定：running=True/timed_out=True 锁 FAIL；serve 143 仅限主动 SIGTERM 演练；
  6. checkpoint 校验：支持嵌套 glob，拒绝任意父目录或叶节点符号链接、越界、空文件；
  7. 统一 run-verify 入口：将 serve/train/partitioned 三套重复 Shell 验收脚本收敛为薄包装。
"""
import argparse
import base64
import fnmatch
import gzip
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import List, Optional, Sequence, Tuple

VALID_STATUSES = ("PASS", "FAIL", "ERROR", "SKIP", "UNKNOWN")


@dataclass
class CheckResult:
    name: str
    target: str
    required: bool
    status: str  # PASS | FAIL | ERROR | SKIP | UNKNOWN
    reason: str
    evidence: str = ""

    def __post_init__(self):
        if self.status not in VALID_STATUSES:
            raise ValueError(f"非法状态: {self.status}")


def summarize_results(results: Sequence[CheckResult]) -> dict:
    """汇总全部检查项；只有所有必需项均为 PASS 时 overall 才为 PASS。"""
    counts = {s: 0 for s in VALID_STATUSES}
    blocking = []
    for r in results:
        counts[r.status] += 1
        if r.required and r.status != "PASS":
            blocking.append({"name": r.name, "status": r.status, "reason": r.reason})
    if blocking:
        overall = "FAIL"
        if any(b["status"] == "ERROR" for b in blocking):
            overall = "ERROR"
        elif all(b["status"] == "UNKNOWN" for b in blocking):
            overall = "UNKNOWN"
        exit_code = 1
    else:
        overall = "PASS"
        exit_code = 0
    return {
        "schema": "kiln.verify_report.v1",
        "overall": overall,
        "exit_code": exit_code,
        "counts": counts,
        "blocking": blocking,
        "checks": [asdict(r) for r in results],
    }


def check_required_coverage(results: Sequence[CheckResult], required_names: Sequence[str]) -> Optional[CheckResult]:
    """核对必需检查项是否全部存在结果记录，防止静默漏项假通过。"""
    present = {r.name for r in results}
    missing = [name for name in required_names if name not in present]
    if missing:
        return CheckResult(
            name="required_coverage",
            target=",".join(required_names),
            required=True,
            status="ERROR",
            reason=f"缺少必需检查项结果记录: {', '.join(missing)}",
        )
    return None


def write_report(report: dict, output_path: str) -> None:
    """安全写入 JSON 验收报告，失败时抛出 OSError 绝不吞错。"""
    parent = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{output_path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, output_path)
    except OSError:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def parse_losses(log_text: str, loss_tag: str = "loss=") -> List[Tuple[str, Optional[float]]]:
    """从训练日志中按 loss_tag 提取全部 (原始字符串, 浮点数或 None) 样本。

    遇到 loss= 后直接为空、截断、非数值或 NaN/Inf/溢出时均保留 (raw, None) 以触发失败（T05）。
    """
    escaped = re.escape(loss_tag)
    pattern = re.compile(escaped + r"""(['"]?)([^\s,'"}]*)""")
    samples = []
    for match in pattern.finditer(log_text):
        raw = match.group(2).strip().strip("'\"")
        if not raw:
            samples.append((raw, None))
            continue
        try:
            val = float(raw)
        except ValueError:
            samples.append((raw, None))
            continue
        samples.append((raw, val))
    return samples


def evaluate_losses(
    log_text: str,
    loss_tag: str = "loss=",
    enabled: bool = True,
    mode: str = "non_increasing",
) -> CheckResult:
    """校验 loss 采样是否全部有限、至少两点、并满足趋势要求。"""
    if not enabled:
        return CheckResult(
            name="loss_trend",
            target=loss_tag,
            required=False,
            status="SKIP",
            reason="显式设置 VERIFY_LOSS=off，跳过 loss 检查（未验证）",
        )
    samples = parse_losses(log_text, loss_tag=loss_tag)
    if not samples:
        return CheckResult(
            name="loss_trend",
            target=loss_tag,
            required=True,
            status="FAIL",
            reason=f"日志中未抓到以 {loss_tag!r} 开头的 loss 采样",
        )
    for idx, (raw, val) in enumerate(samples):
        if val is None:
            return CheckResult(
                name="loss_trend",
                target=loss_tag,
                required=True,
                status="FAIL",
                reason=f"第 {idx + 1} 个 loss 采样无法解析为数值: {raw!r}",
            )
        if not math.isfinite(val):
            return CheckResult(
                name="loss_trend",
                target=loss_tag,
                required=True,
                status="FAIL",
                reason=f"第 {idx + 1} 个 loss 采样非有限（NaN/Inf/溢出）: {raw!r}",
            )
    if len(samples) < 2:
        return CheckResult(
            name="loss_trend",
            target=loss_tag,
            required=True,
            status="FAIL",
            reason=f"loss 趋势检查至少需要 2 个采样点，实际仅有 {len(samples)} 个",
        )
    first_raw, first_val = samples[0]
    last_raw, last_val = samples[-1]
    if mode == "strict_decreasing":
        ok = last_val < first_val
        desc = "严格下降"
    else:
        ok = last_val <= first_val
        desc = "非上升"
    if ok:
        return CheckResult(
            name="loss_trend",
            target=loss_tag,
            required=True,
            status="PASS",
            reason=f"全部 {len(samples)} 个采样有限且首末{desc}: {first_raw} -> {last_raw}",
        )
    return CheckResult(
        name="loss_trend",
        target=loss_tag,
        required=True,
        status="FAIL",
        reason=f"loss 未满足{desc}: {first_raw} -> {last_raw}（共 {len(samples)} 个采样）",
    )


def evaluate_stop_result(
    stop_rc: Optional[int],
    inspect_rc: Optional[int],
    exit_code_raw: Optional[str],
    oom_killed: Optional[bool] = False,
    timed_out: bool = False,
    too_short: bool = False,
    launcher: str = "single",
    worker_ckpt_ok: bool = False,
    stop_timeout_sec: int = 30,
    running: bool = False,
    profile: str = "train",
    active_sigterm: bool = True,
) -> CheckResult:
    """判定容器停止与 PID 1 信号语义（P0-1）。

    规则：
      - running=True 或 timed_out=True 即使 exit_code=0 也必须 FAIL；
      - serve 的 143 仅在主动 SIGTERM 演练（active_sigterm=True）时视为 PASS；
      - 137 或 OOMKilled 一律 FAIL。
    """
    if too_short:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="UNKNOWN",
            reason="作业过短，在发出停止信号前已结束，未能验证 SIGTERM 语义",
        )
    if timed_out:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="FAIL",
            reason=f"等待 docker stop 或作业运行超时（>{stop_timeout_sec}s）",
        )
    if running:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="FAIL",
            reason="容器仍处于 Running 状态（即使 ExitCode=0 也视为未停止/超时失败）",
        )
    if stop_rc is None or stop_rc != 0:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="ERROR",
            reason=f"docker stop 命令异常退出（rc={stop_rc}）",
        )
    if inspect_rc is None or inspect_rc != 0:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="ERROR",
            reason=f"docker inspect 命令异常退出（rc={inspect_rc}）",
        )
    if oom_killed:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="FAIL",
            reason="容器被 OOMKilled",
        )
    if exit_code_raw is None or not str(exit_code_raw).strip().isdigit():
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="ERROR",
            reason=f"容器退出码缺失或非法: {exit_code_raw!r}",
        )
    ec = int(str(exit_code_raw).strip())
    if ec == 137:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="FAIL",
            reason=f"容器被强杀（退出码 137）：SIGTERM 未生效或超过 {stop_timeout_sec}s 未退出",
        )
    if ec == 0:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="PASS",
            reason="docker stop 后正常退出（退出码 0）",
        )
    if ec == 143 and active_sigterm:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="PASS",
            reason=f"{profile} 主动 SIGTERM 演练后退出（退出码 143）",
        )
    if launcher in ("torchrun", "deepspeed", "accelerate") and worker_ckpt_ok:
        return CheckResult(
            name="stop_signal",
            target=launcher,
            required=True,
            status="PASS",
            reason=f"{launcher} 收到 SIGTERM 后退出（码 {ec}），且已验证 worker 完成收尾证据",
        )
    return CheckResult(
        name="stop_signal",
        target=launcher,
        required=True,
        status="FAIL",
        reason=f"容器收到 SIGTERM 后异常退出（码 {ec}，且无 worker 完成收尾证据）",
    )


def _has_symlink_ancestor(root_real: str, candidate_path: str) -> bool:
    rel = os.path.relpath(candidate_path, root_real)
    cur = root_real
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


def validate_checkpoints(host_out_dir: str, glob_pattern: str, started_after_ns: int = 0) -> CheckResult:
    """校验 checkpoint：支持嵌套 glob（如 step-*/model.pt），拒绝符号链接（含父目录）、越界、空文件。"""
    if not os.path.isdir(host_out_dir):
        return CheckResult(
            name="checkpoint",
            target=glob_pattern,
            required=True,
            status="ERROR",
            reason=f"产物目录不存在: {host_out_dir}",
        )
    root_real = os.path.realpath(host_out_dir)
    pat_norm = glob_pattern.replace("\\", "/").lstrip("./")
    is_nested = "/" in pat_norm
    import manifest as _manifest_mod
    matched = []

    for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
        # 跳过并检查符号链接子目录
        safe_dirs = []
        for d in sorted(dirnames):
            dp = os.path.join(dirpath, d)
            if os.path.islink(dp):
                rel_d = os.path.relpath(dp, root_real).replace(os.sep, "/")
                if _manifest_mod.match_glob(pat_norm, rel_d) or (not is_nested and fnmatch.fnmatchcase(d, pat_norm)):
                    return CheckResult("checkpoint", rel_d, True, "FAIL", f"checkpoint 不能是符号链接: {rel_d}")
                continue
            safe_dirs.append(d)
        dirnames[:] = safe_dirs

        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            rel_posix = os.path.relpath(full, root_real).replace(os.sep, "/")
            if is_nested:
                # D06: 段级匹配，确保 step-*/model.pt 中的单段 * 不跨 / 命中更深层目录
                hit = _manifest_mod.match_glob(pat_norm, rel_posix)
            else:
                hit = (dirpath == root_real) and fnmatch.fnmatchcase(fn, pat_norm)
            if not hit:
                continue
            if _has_symlink_ancestor(root_real, full):
                return CheckResult(
                    name="checkpoint",
                    target=rel_posix,
                    required=True,
                    status="FAIL",
                    reason=f"checkpoint 或其父目录含符号链接: {rel_posix}",
                )
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                return CheckResult(
                    name="checkpoint",
                    target=rel_posix,
                    required=True,
                    status="FAIL",
                    reason=f"checkpoint 必须是普通文件: {rel_posix}",
                )
            resolved = os.path.realpath(full)
            if not (resolved == root_real or resolved.startswith(root_real + os.sep)):
                return CheckResult(
                    name="checkpoint",
                    target=rel_posix,
                    required=True,
                    status="FAIL",
                    reason=f"checkpoint 越出产物目录: {rel_posix}",
                )
            if st.st_size <= 0:
                return CheckResult(
                    name="checkpoint",
                    target=rel_posix,
                    required=True,
                    status="FAIL",
                    reason=f"checkpoint 为空文件（0 字节）: {rel_posix}",
                )
            if started_after_ns and st.st_mtime_ns < started_after_ns:
                continue
            matched.append(rel_posix)

    if not matched:
        return CheckResult(
            name="checkpoint",
            target=glob_pattern,
            required=True,
            status="FAIL",
            reason=f"产物目录中没有本次产生的有效 checkpoint（匹配 {glob_pattern}）",
        )
    return CheckResult(
        name="checkpoint",
        target=glob_pattern,
        required=True,
        status="PASS",
        reason=f"检测到 {len(matched)} 个有效非空 checkpoint",
        evidence=", ".join(matched[:10]),
    )


def _scan_stream_for_markers(stream, markers_bytes: List[bytes], chunk_size: int = 256 * 1024) -> set:
    """流式有限内存字面量扫描，处理跨 chunk 边界，绝不打印命中值。"""
    if not markers_bytes:
        while stream.read(chunk_size):
            pass
        return set()
    max_len = max(len(m) for m in markers_bytes)
    overlap = b""
    hits = set()
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        buf = overlap + chunk
        for idx, m in enumerate(markers_bytes):
            if idx not in hits and m in buf:
                hits.add(idx)
        overlap = buf[-(max_len - 1):] if max_len > 1 else b""
    return hits


def scan_logs_and_checkpoints_for_leaks(
    log_text: str,
    host_out_dir: Optional[str],
    secret_markers: Sequence[Tuple[str, str]],
) -> CheckResult:
    """扫描日志与产物目录中是否泄漏敏感标记（仅记录标记名，绝不打印标记值）。"""
    active = [(lbl, val.encode("utf-8")) for lbl, val in secret_markers if val]
    if not active:
        return CheckResult(
            name="runtime_leak_scan",
            target="logs+checkpoints",
            required=False,
            status="SKIP",
            reason="未配置任何机密/策略标记，跳过日志与产物泄漏扫描",
        )
    labels = [lbl for lbl, _ in active]
    raw_markers = [b for _, b in active]
    hit_labels = set()

    log_bytes = (log_text or "").encode("utf-8", errors="replace")
    for idx, mb in enumerate(raw_markers):
        if mb in log_bytes:
            hit_labels.add(f"log:{labels[idx]}")

    if host_out_dir and os.path.isdir(host_out_dir):
        for dirpath, dirnames, filenames in os.walk(host_out_dir, followlinks=False):
            dirnames[:] = [d for d in sorted(dirnames) if not os.path.islink(os.path.join(dirpath, d))]
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                try:
                    with open(full, "rb") as f:
                        hits = _scan_stream_for_markers(f, raw_markers)
                    for idx in hits:
                        hit_labels.add(f"ckpt:{labels[idx]}")
                except OSError as exc:
                    return CheckResult(
                        name="runtime_leak_scan",
                        target="logs+checkpoints",
                        required=True,
                        status="ERROR",
                        reason=f"读取产物文件失败，无法完成泄漏扫描: {fn} ({exc})",
                    )

    if hit_labels:
        return CheckResult(
            name="runtime_leak_scan",
            target="logs+checkpoints",
            required=True,
            status="FAIL",
            reason=f"在日志或产物中检测到禁止泄漏的标记（已脱敏）: {', '.join(sorted(hit_labels))}",
        )
    return CheckResult(
        name="runtime_leak_scan",
        target="logs+checkpoints",
        required=True,
        status="PASS",
        reason=f"日志与产物未命中标记: {', '.join(labels)}",
    )


def _detect_compression(head: bytes) -> str:
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"\x28\xb5\x2f\xfd"):
        return "zstd"
    return "plain"


def _scan_layer_blob(tf: tarfile.TarFile, member_name: str, markers_bytes: List[bytes]) -> Tuple[set, Optional[str]]:
    """逐层解压并扫描，区分正常未命中与缺工具/损坏/截断 ERROR。"""
    try:
        member = tf.getmember(member_name)
    except KeyError:
        return set(), f"归档缺少层或元数据: {member_name}"
    raw_f = tf.extractfile(member)
    if raw_f is None:
        return set(), f"归档条目不是普通文件: {member_name}"
    head = raw_f.read(8)
    raw_f.close()
    raw_f = tf.extractfile(member)
    if raw_f is None:
        return set(), f"无法重新打开归档条目: {member_name}"
    comp = _detect_compression(head)
    try:
        if comp == "gzip":
            with gzip.GzipFile(fileobj=raw_f, mode="rb") as gf:
                hits = _scan_stream_for_markers(gf, markers_bytes)
            return hits, None
        elif comp == "zstd":
            zstd_bin = shutil.which("zstd")
            if not zstd_bin:
                return set(), f"层 {member_name} 使用 zstd 压缩，但当前环境缺少 zstd 工具"
            with tempfile.TemporaryFile() as tmp_in:
                shutil.copyfileobj(raw_f, tmp_in)
                tmp_in.seek(0)
                zproc = subprocess.Popen(
                    [zstd_bin, "-dc"],
                    stdin=tmp_in,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                assert zproc.stdout is not None
                hits = _scan_stream_for_markers(zproc.stdout, markers_bytes)
                _, stderr_data = zproc.communicate()
                if zproc.returncode != 0:
                    return set(), f"zstd 解压层失败 {member_name}（rc={zproc.returncode}）: {stderr_data.decode('utf-8', 'replace').strip()}"
                return hits, None
        else:
            hits = _scan_stream_for_markers(raw_f, markers_bytes)
            return hits, None
    except Exception as exc:  # noqa: BLE001
        return set(), f"读取/解压层失败 {member_name}: {exc}"
    finally:
        raw_f.close()


def _resolve_archive_entries(tf: tarfile.TarFile) -> Tuple[List[str], Optional[str]]:
    """根据 manifest.json 或 OCI index.json 枚举全部有效层、配置及元数据。"""
    names = set(tf.getnames())
    entries = []
    if "manifest.json" in names:
        mf = tf.extractfile("manifest.json")
        if mf is None:
            return [], "manifest.json 无法读取"
        manifest = json.loads(mf.read().decode("utf-8"))
        if not isinstance(manifest, list) or not manifest:
            return [], "manifest.json 格式无效或为空"
        entries.append("manifest.json")
        for item in manifest:
            cfg = item.get("Config")
            if cfg:
                entries.append(cfg)
            layers = item.get("Layers") or []
            if not layers:
                return [], "manifest.json 中缺少 Layers"
            entries.extend(layers)
        seen = set()
        return [e for e in entries if not (e in seen or seen.add(e))], None

    if "index.json" in names:
        idx_f = tf.extractfile("index.json")
        if idx_f is None:
            return [], "index.json 无法读取"
        index = json.loads(idx_f.read().decode("utf-8"))
        entries.append("index.json")
        for desc in index.get("manifests", []):
            digest = desc.get("digest", "")
            if not digest.startswith("sha256:"):
                continue
            blob_path = f"blobs/sha256/{digest.split(':', 1)[1]}"
            if blob_path not in names:
                return [], f"OCI 归档缺少 manifest blob: {blob_path}"
            entries.append(blob_path)
            mf_blob = tf.extractfile(blob_path)
            if mf_blob is None:
                return [], f"无法读取 OCI manifest blob: {blob_path}"
            m_data = json.loads(mf_blob.read().decode("utf-8"))
            cfg_digest = m_data.get("config", {}).get("digest", "")
            if cfg_digest.startswith("sha256:"):
                entries.append(f"blobs/sha256/{cfg_digest.split(':', 1)[1]}")
            for layer in m_data.get("layers", []):
                ld = layer.get("digest", "")
                if ld.startswith("sha256:"):
                    entries.append(f"blobs/sha256/{ld.split(':', 1)[1]}")
        seen = set()
        return [e for e in entries if not (e in seen or seen.add(e))], None

    return [], "归档中既无 manifest.json 也无 index.json，未知镜像布局"


def scan_image_archive(
    archive_path: str,
    secret_markers: Sequence[Tuple[str, str]] = (),
    control_marker: Optional[str] = None,
) -> Tuple[List[CheckResult], dict]:
    """扫描 docker save / OCI tar 归档的所有层，绝不在报告中输出敏感标记值。"""
    results: List[CheckResult] = []
    meta = {"layers_scanned": 0, "layers_total": 0, "control_found": False, "hit_labels": []}
    if not os.path.isfile(archive_path):
        results.append(CheckResult("layer_scan", archive_path, True, "ERROR", f"归档文件不存在: {archive_path}"))
        return results, meta

    marker_labels = [lbl for lbl, val in secret_markers if val]
    markers_bytes = [val.encode("utf-8") for _lbl, val in secret_markers if val]
    ctrl_idx = None
    if control_marker:
        ctrl_idx = len(markers_bytes)
        markers_bytes.append(control_marker.encode("utf-8"))

    all_hits = set()
    try:
        with tarfile.open(archive_path, mode="r:*") as tf:
            entries, err = _resolve_archive_entries(tf)
            if err:
                results.append(CheckResult("layer_scan", archive_path, True, "ERROR", err))
                return results, meta
            meta["layers_total"] = len(entries)
            for entry in entries:
                hits, lerr = _scan_layer_blob(tf, entry, markers_bytes)
                if lerr:
                    results.append(CheckResult("layer_scan", entry, True, "ERROR", lerr))
                    return results, meta
                meta["layers_scanned"] += 1
                all_hits.update(hits)
    except (tarfile.TarError, OSError, json.JSONDecodeError) as exc:
        results.append(CheckResult("layer_scan", archive_path, True, "ERROR", f"打开/解析镜像归档失败: {exc}"))
        return results, meta

    if ctrl_idx is not None:
        meta["control_found"] = (ctrl_idx in all_hits)
        if not meta["control_found"]:
            results.append(CheckResult(
                "layer_scan_control", archive_path, True, "ERROR",
                "未扫到控制样本，层扫描结果不可信",
            ))
            return results, meta
        results.append(CheckResult(
            "layer_scan_control", archive_path, True, "PASS",
            f"控制样本命中，完成全部 {meta['layers_scanned']}/{meta['layers_total']} 个条目扫描",
        ))

    if not marker_labels:
        results.append(CheckResult(
            "layer_scan_markers", archive_path, False, "SKIP",
            "未配置任何机密标记，跳过标记泄漏判定（未验证所有机密）",
        ))
        return results, meta

    hit_labels = [marker_labels[i] for i in sorted(all_hits) if i < len(marker_labels)]
    meta["hit_labels"] = hit_labels
    if hit_labels:
        results.append(CheckResult(
            "layer_scan_markers", archive_path, True, "FAIL",
            f"在镜像层或元数据中检测到禁止交付的标记（已脱敏，不打印值）: {', '.join(hit_labels)}",
        ))
    else:
        results.append(CheckResult(
            "layer_scan_markers", archive_path, True, "PASS",
            f"全部 {meta['layers_scanned']} 个层/元数据条目均未命中标记: {', '.join(marker_labels)}",
        ))
    return results, meta


# ---------------------------------------------------------------------------
# 统一验收运行器（供 serve / train / partitioned 三个薄 Shell 包装共同调用）
# ---------------------------------------------------------------------------

def _run(cmd: Sequence[str], env: Optional[dict] = None, timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, capture_output=True, text=True, env=env, timeout=timeout)


PACK_CONF_WHITELIST = (
    "APP_NAME", "VERSION", "PROFILE", "DELIVERY_MODE",
    "VERIFY_STRICT", "EXPOSE_PORT", "VERIFY_HOST_PORT", "VERIFY_TIMEOUT", "VERIFY_STOP_TIMEOUT",
    "HEALTHCHECK_CMD", "VERIFY_CMD", "VERIFY_START_CMD", "VERIFY_ENV", "VERIFY_DOCKER_ARGS",
    "VERIFY_LOG_CONTAINS", "VERIFY_LOSS", "LOSS_TAG", "CKPT_GLOB", "OUTPUT_DIR", "CONFIG_ENCRYPT",
    "SECRET_MARKER", "CONFIG_MARKER", "ORIGIN_MARKERS", "PACK_KEEP", "LAUNCHER", "RUNTIME_UID", "RUNTIME_GID",
)


def _load_pack_conf(project_dir: str) -> dict:
    """读取受信任 pack.conf 白名单字段。同一次 pack.sh 任务优先消费 KILN_PACK_CONF_JSON，避免重复读取。"""
    preloaded = os.environ.get("KILN_PACK_CONF_JSON", "").strip()
    if preloaded:
        data = json.loads(preloaded)
        if not isinstance(data, dict):
            raise RuntimeError("KILN_PACK_CONF_JSON 不是合法 JSON 对象")
        return {k: str(data.get(k, "") or "") for k in PACK_CONF_WHITELIST}
    conf_path = os.path.join(project_dir, "pack.conf")
    if not os.path.isfile(conf_path):
        raise RuntimeError(f"找不到 {conf_path}")
    keys_export = (
        'set -a; source "$1"; set +a; '
        'python3 -c \'import json,os; keys=["APP_NAME","VERSION","PROFILE","DELIVERY_MODE",'
        '"VERIFY_STRICT","EXPOSE_PORT","VERIFY_HOST_PORT","VERIFY_TIMEOUT","VERIFY_STOP_TIMEOUT",'
        '"HEALTHCHECK_CMD","VERIFY_CMD","VERIFY_START_CMD","VERIFY_ENV","VERIFY_DOCKER_ARGS",'
        '"VERIFY_LOG_CONTAINS","VERIFY_LOSS","LOSS_TAG","CKPT_GLOB","OUTPUT_DIR","CONFIG_ENCRYPT",'
        '"SECRET_MARKER","CONFIG_MARKER","ORIGIN_MARKERS","PACK_KEEP","LAUNCHER","RUNTIME_UID","RUNTIME_GID"]; '
        'print(json.dumps({k: os.environ.get(k, "") for k in keys}))\''
    )
    proc = _run(["bash", "-c", keys_export, "_", conf_path])
    if proc.returncode != 0:
        raise RuntimeError(f"读取 pack.conf 失败: {(proc.stderr or proc.stdout).strip()}")
    return json.loads(proc.stdout)


def _check_origin_metadata(image_ref: str, origin_markers_raw: str) -> CheckResult:
    """检查镜像 inspect 与构建历史中的来源痕迹（D07 默认检查 github.com；D08 尊重 kiln.runtime.begin 边界）。"""
    markers = [m for m in (origin_markers_raw or "").split() if m]
    if not markers:
        markers = ["github.com"]
    insp = _run(["docker", "image", "inspect", image_ref])
    if insp.returncode != 0:
        return CheckResult("origin_metadata", image_ref, True, "ERROR", "docker image inspect 失败")
    hist = _run(["docker", "history", "--no-trunc", image_ref])
    if hist.returncode != 0:
        return CheckResult("origin_metadata", image_ref, True, "ERROR", "docker history 失败")
    inspect_text = insp.stdout or ""
    history_lines = (hist.stdout or "").splitlines()
    # D08: docker history 按从新到旧排列；只检查 kiln.runtime.begin 之前的当前应用层，排除底座镜像自身历史。
    scoped_history_lines = []
    for ln in history_lines:
        if "kiln.runtime.begin" in ln:
            break
        scoped_history_lines.append(ln)
    history_text = "\n".join(scoped_history_lines)
    hits = []
    for m in markers:
        if m in inspect_text:
            hits.append(f"inspect:{m}")
        if m in history_text:
            hits.append(f"history:{m}")
    if hits:
        return CheckResult("origin_metadata", image_ref, True, "FAIL", f"镜像元数据或构建历史命中来源痕迹标记: {len(hits)} 项")
    return CheckResult("origin_metadata", image_ref, True, "PASS", f"镜像 inspect 与 history（当前应用层）均未命中 {len(markers)} 项来源标记")


def check_log_contains(log_text: str, required_substr: str) -> CheckResult:
    """校验训练日志包含 VERIFY_LOG_CONTAINS 指定关键字（例如多卡/启动器标记）。"""
    needle = (required_substr or "").strip()
    if not needle:
        return CheckResult("log_contains", "", False, "SKIP", "未设置 VERIFY_LOG_CONTAINS")
    if needle in (log_text or ""):
        return CheckResult("log_contains", needle, True, "PASS", f"日志包含必需标记: {needle}")
    return CheckResult("log_contains", needle, True, "FAIL", f"日志缺少必需标记: {needle}")


def _print_and_summarize(results: List[CheckResult], report_out: Optional[str] = None) -> int:
    rep = summarize_results(results)
    if report_out:
        write_report(rep, report_out)
    for r in results:
        tag = f"[{r.status}]"
        print(f"  {tag:9s} {r.name}: {r.reason}")
    print(f"汇总: {rep['overall']} ({rep['counts']})")
    return rep["exit_code"]


def _check_listing_rules(listing_lines: List[str], protected: List[str], policy: List[str], pack_keep: str, is_runtime_only: bool) -> List[CheckResult]:
    import manifest as _manifest_mod
    out: List[CheckResult] = []
    files = set(listing_lines)
    keep_set = set(_manifest_mod.parse_pattern_list(pack_keep))
    for rel in protected:
        base = rel[:-3] if rel.endswith(".py") else rel
        if f"/app/{rel}" in files:
            out.append(CheckResult(f"no_plain:{rel}", rel, True, "FAIL", f"仍存在受保护源码明文: /app/{rel}"))
        else:
            out.append(CheckResult(f"no_plain:{rel}", rel, True, "PASS", f"无明文: {rel}"))
        has_so = any(re.match(rf"^/app/{re.escape(base)}\..*\.so$", p) for p in files)
        if is_runtime_only:
            out.append(CheckResult(
                f"runtime_no_so:{base}", base, True,
                "FAIL" if has_so else "PASS",
                "Runtime 泄漏 Core 扩展" if has_so else "Runtime 无 Core 扩展",
            ))
        else:
            out.append(CheckResult(
                f"has_so:{base}", base, True,
                "PASS" if has_so else "FAIL",
                f"有编译产物: {base}*.so" if has_so else f"缺编译产物: {base}*.so",
            ))
    if is_runtime_only:
        for rel in policy:
            out.append(CheckResult(
                f"runtime_no_policy:{rel}", rel, True,
                "FAIL" if f"/app/{rel}" in files else "PASS",
                "Runtime 泄漏策略明文" if f"/app/{rel}" in files else "Runtime 无策略明文",
            ))
    has_mid = any(p.endswith((".c", ".pyx")) for p in files)
    out.append(CheckResult("no_intermediate", "/app", True, "FAIL" if has_mid else "PASS", "残留 .c/.pyx" if has_mid else "无 .c/.pyx 中间产物"))
    has_conf = "/app/pack.conf" in files
    out.append(CheckResult("no_pack_conf", "/app/pack.conf", True, "FAIL" if has_conf else "PASS", "镜像含 pack.conf" if has_conf else "无 pack.conf"))
    # 检查 .git 目录与敏感文件（恢复与 main 分支一致的防泄漏检查）
    git_hits = sorted(p for p in files if p == "/app/.git" or p.startswith("/app/.git/"))
    out.append(CheckResult(
        "no_git_dir", "/app/.git", True,
        "FAIL" if git_hits else "PASS",
        f"镜像包含 .git 目录文件: {len(git_hits)} 个" if git_hits else "无 .git 文件",
    ))
    sens_hits = []
    for p in sorted(files):
        rel = p[len("/app/"):] if p.startswith("/app/") else p.lstrip("/")
        if rel.startswith(".kiln/"):
            continue
        if _manifest_mod.is_sensitive_path(rel) and rel not in keep_set:
            sens_hits.append(rel)
    out.append(CheckResult(
        "no_sensitive_files", "/app", True,
        "FAIL" if sens_hits else "PASS",
        f"镜像包含敏感文件: {', '.join(sens_hits[:10])}" if sens_hits else "无敏感文件",
    ))
    return out


def _prepare_train_output_dir(uid: int, gid: int) -> str:
    """创建训练验收产物目录；不再放宽至 0777，无法匹配 UID/GID 时明确报错。"""
    host_out = tempfile.mkdtemp(prefix="kiln-verify-out-")
    os.chmod(host_out, 0o775)
    try:
        os.chown(host_out, uid, gid)
    except PermissionError:
        host_uid = os.geteuid()
        host_gids = {os.getegid()} | set(os.getgroups())
        if host_uid != uid and gid not in host_gids:
            shutil.rmtree(host_out, ignore_errors=True)
            raise RuntimeError(
                f"无法chown 临时验收产物目录到 {uid}:{gid}，且当前用户 (UID={host_uid}) 不在组 GID={gid} 内。"
                f" 请使用 UID={uid} 或 root 运行验收，或将当前用户加入组 {gid}。"
            ) from None
    return host_out


def _generate_wrong_key_b64(avoid_key: str = "") -> str:
    """生成合法长度（32 字节 base64）且不同于真实密钥的错误密钥。"""
    while True:
        cand = base64.b64encode(os.urandom(32)).decode("ascii")
        if cand != avoid_key:
            return cand


def _check_monolithic_config_key_rejection(image_ref: str, uid: int, gid: int, out_dir: str, docker_extra: List[str], env_kv: List[str], verify_start_cmd: str) -> List[CheckResult]:
    """恢复单镜像训练 CONFIG_ENCRYPT=on 负例：无密钥 / 错密钥使用独立临时产物目录，防止污染正常验收 (T01)。"""
    checks: List[CheckResult] = []
    wrong_key = _generate_wrong_key_b64(os.environ.get("KILN_CONFIG_KEY", ""))
    cases = [
        ("config_missing_key", None, "缺少必需环境变量: KILN_CONFIG_KEY", "无密钥启动被拒绝"),
        ("config_wrong_key", wrong_key, "解密失败", "错误密钥启动被拒绝"),
    ]
    for name, key_val, expected_msg, ok_desc in cases:
        tname = f"kiln-verify-neg-{name}-{os.getpid()}-{int(time.time()) % 10000}"
        neg_out = _prepare_train_output_dir(uid, gid)
        cmd = ["docker", "run", "--name", tname, *docker_extra]
        for kv in env_kv:
            cmd.extend(["-e", kv])
        if verify_start_cmd:
            cmd.extend(["-e", f"KILN_VERIFY_START_CMD={verify_start_cmd}"])
        if key_val is not None:
            cmd.extend(["-e", f"KILN_CONFIG_KEY={key_val}"])
        cmd.extend(["-v", f"{neg_out}:{out_dir}", image_ref])
        try:
            proc = _run(cmd, timeout=30)
            combined = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode != 0 and expected_msg in combined:
                checks.append(CheckResult(name, image_ref, True, "PASS", f"{ok_desc}（码 {proc.returncode}）"))
            else:
                checks.append(CheckResult(
                    name, image_ref, True, "FAIL",
                    f"未按预期拒绝（rc={proc.returncode}，期望包含 {expected_msg!r}）",
                ))
        finally:
            _run(["docker", "rm", "-fv", tname])
            shutil.rmtree(neg_out, ignore_errors=True)
    return checks


def run_verify(mode: str, project_dir: str, delivery_dir: Optional[str] = None) -> int:
    """统一执行 serve / train / partitioned 验收，返回 0 仅当全部必需项 PASS。"""
    engine_dir = os.path.dirname(os.path.abspath(__file__))
    project_dir = os.path.abspath(project_dir)
    cfg = _load_pack_conf(project_dir)
    profile = cfg.get("PROFILE") or "serve"
    if mode in ("serve", "train"):
        profile = mode
    verify_strict = os.environ.get("KILN_VERIFY_STRICT") or cfg.get("VERIFY_STRICT") or ("on" if mode == "partitioned" else "off")
    results: List[CheckResult] = []
    secret_markers: List[Tuple[str, str]] = []
    if cfg.get("SECRET_MARKER"):
        secret_markers.append(("SECRET_MARKER", cfg["SECRET_MARKER"]))
    if cfg.get("CONFIG_MARKER"):
        secret_markers.append(("CONFIG_MARKER", cfg["CONFIG_MARKER"]))
    if cfg.get("CONFIG_ENCRYPT") == "on" and os.environ.get("KILN_CONFIG_KEY"):
        secret_markers.append(("CONFIG_KEY", os.environ["KILN_CONFIG_KEY"]))

    cname = f"kiln-verify-{mode}-{os.getpid()}-{int(time.time()) % 10000}"
    stop_cname = f"{cname}-stop"
    instance_id = f"verify-{os.getpid()}"
    stop_instance_id = f"{instance_id}-stop"
    base_dir = os.environ.get("KILN_ASSEMBLE_BASE") or ("/dev/shm" if os.path.isdir("/dev/shm") else "")
    allow_disk = (os.environ.get("KILN_ALLOW_DISK", "0") == "1")
    if mode == "partitioned" and not base_dir:
        results.append(CheckResult(
            "assemble_base", "tmpfs", True, "ERROR",
            "当前环境没有 /dev/shm 且未指定 KILN_ASSEMBLE_BASE；拒绝自动降级到普通磁盘（不自动附加 --allow-disk）。",
        ))
        return _print_and_summarize(results)

    host_out = None
    stop_host_out = None
    save_tar = None
    spec_tmp_path = None
    cleanup_errors: List[str] = []
    run_log_text = ""

    def _required_check_names() -> List[str]:
        if mode == "partitioned":
            req = ["bundle_verify", "runtime_view_inventory", "layer_scan_markers", "stop_signal", "runtime_leak_scan"]
        else:
            req = ["origin_metadata", "layer_scan_markers", "stop_signal", "runtime_leak_scan"]
        if profile == "serve":
            req.extend(["healthcheck"])
        else:
            req.extend(["train_exit", "checkpoint"])
        return req

    def _finalize() -> int:
        cov = check_required_coverage(results, _required_check_names())
        if cov is not None:
            results.append(cov)
        return _print_and_summarize(results)

    try:
        if mode == "partitioned":
            if not delivery_dir:
                raise RuntimeError("partitioned 模式需要传入交付目录")
            delivery_dir = os.path.abspath(delivery_dir)
            trusted_pub = os.environ.get("KILN_TRUSTED_PUBKEY", "")
            core_key_file = os.environ.get("KILN_CORE_KEY_FILE", "")
            policy_key_file = os.environ.get("KILN_POLICY_KEY_FILE", "")
            exp_path = os.environ.get("KILN_EXPECTED_MANIFEST", "")
            vproc = _run([sys.executable, os.path.join(engine_dir, "kiln_cli.py"), "verify", delivery_dir, "--trusted-pubkey", trusted_pub])
            if vproc.returncode != 0:
                results.append(CheckResult("bundle_verify", delivery_dir, True, "FAIL", f"交付清单校验失败: {(vproc.stderr or vproc.stdout).strip()}"))
                return _print_and_summarize(results)
            results.append(CheckResult("bundle_verify", delivery_dir, True, "PASS", "交付清单签名与分区摘要通过"))
            manifest = json.loads(open(os.path.join(delivery_dir, "manifest.json"), encoding="utf-8").read())
            image_ref = manifest["image_id"]
            if _run(["docker", "load", "-i", os.path.join(delivery_dir, "runtime.tar")]).returncode != 0:
                results.append(CheckResult("docker_load", "runtime.tar", True, "ERROR", "docker load runtime.tar 失败"))
                return _print_and_summarize(results)
            exp = json.loads(open(exp_path, encoding="utf-8").read()) if exp_path and os.path.isfile(exp_path) else {}
            list_proc = _run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", image_ref, "-c", "find /app -type f | sort"])
            if list_proc.returncode != 0:
                results.append(CheckResult("image_listing", image_ref, True, "ERROR", "枚举 Runtime /app 失败"))
            else:
                listing = [ln.strip() for ln in list_proc.stdout.splitlines() if ln.strip()]
                results.extend(_check_listing_rules(listing, exp.get("protected", []), exp.get("policy", []), cfg.get("PACK_KEEP", ""), is_runtime_only=True))
                if exp:
                    import manifest as _manifest_mod
                    rel_files = [p[len("/app/"):] if p.startswith("/app/") else p.lstrip("/") for p in listing]
                    view_errs = _manifest_mod.verify_view_inventory(exp, "runtime", rel_files)
                    results.append(CheckResult(
                        "runtime_view_inventory", image_ref, True,
                        "FAIL" if view_errs else "PASS",
                        "; ".join(view_errs) if view_errs else "Runtime 视角清单核对通过",
                    ))
                else:
                    results.append(CheckResult(
                        "runtime_view_inventory", image_ref, (verify_strict == "on"),
                        "ERROR" if verify_strict == "on" else "SKIP",
                        "缺少构建方私有 expected 清单（KILN_EXPECTED_MANIFEST），无法完成独立视图核对",
                    ))
            scan_res, _ = scan_image_archive(os.path.join(delivery_dir, "runtime.tar"), secret_markers=secret_markers, control_marker="[kiln] app=")
            results.extend(scan_res)
            # 检查配套包和 manifest 中无策略明文标记
            if cfg.get("CONFIG_MARKER"):
                cm_bytes = cfg["CONFIG_MARKER"].encode("utf-8")
                leaked = []
                for fn in ("core.kpkg", "policy.kpkg", "manifest.json"):
                    fp = os.path.join(delivery_dir, fn)
                    if os.path.isfile(fp) and cm_bytes in open(fp, "rb").read():
                        leaked.append(fn)
                results.append(CheckResult(
                    "bundle_no_policy_marker", delivery_dir, True,
                    "FAIL" if leaked else "PASS",
                    f"配套包出现策略明文标记: {leaked}" if leaked else "配套包与清单无策略明文标记",
                ))
        else:
            image_ref = os.environ.get("KILN_VERIFY_IMAGE_ID") or f"{cfg['APP_NAME']}:{cfg['VERSION']}"
            id_proc = _run(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref])
            if id_proc.returncode != 0 or not id_proc.stdout.strip():
                results.append(CheckResult("resolve_image", image_ref, True, "ERROR", f"无法解析镜像 ID: {image_ref}"))
                return _print_and_summarize(results)
            image_ref = id_proc.stdout.strip()
            exp_path = os.environ.get("KILN_EXPECTED_MANIFEST", "")
            exp = json.loads(open(exp_path, encoding="utf-8").read()) if exp_path and os.path.isfile(exp_path) else {}
            list_proc = _run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", image_ref, "-c", "find /app -type f | sort"])
            prot_proc = _run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", image_ref, "-c", "cat /app/.kiln/protected.list 2>/dev/null"])
            if list_proc.returncode != 0 or prot_proc.returncode != 0:
                results.append(CheckResult("image_listing", image_ref, True, "ERROR", "枚举镜像 /app 或 protected.list 失败"))
            else:
                listing = [ln.strip() for ln in list_proc.stdout.splitlines() if ln.strip()]
                prot_list = [ln.strip() for ln in prot_proc.stdout.splitlines() if ln.strip()]
                if not prot_list:
                    results.append(CheckResult("protected_list", image_ref, True, "FAIL", "镜像缺少 /app/.kiln/protected.list"))
                else:
                    results.extend(_check_listing_rules(listing, prot_list, [], cfg.get("PACK_KEEP", ""), is_runtime_only=False))
                if exp:
                    import manifest as _manifest_mod
                    rel_files = [p[len("/app/"):] if p.startswith("/app/") else p.lstrip("/") for p in listing]
                    view_errs = _manifest_mod.verify_view_inventory(exp, "assembled", rel_files)
                    results.append(CheckResult(
                        "monolithic_view_inventory", image_ref, True,
                        "FAIL" if view_errs else "PASS",
                        "; ".join(view_errs) if view_errs else "单镜像视图清单核对通过",
                    ))
            results.append(_check_origin_metadata(image_ref, cfg.get("ORIGIN_MARKERS", "")))
            fd, save_tar = tempfile.mkstemp(prefix="kiln-save-", suffix=".tar")
            os.close(fd)
            if _run(["docker", "save", "-o", save_tar, image_ref]).returncode != 0:
                results.append(CheckResult("docker_save", image_ref, True, "ERROR", "docker save 失败"))
            else:
                ctrl = "KILNCFG1" if (profile == "train" and cfg.get("CONFIG_ENCRYPT") == "on") else "[kiln] app="
                scan_res, _ = scan_image_archive(save_tar, secret_markers=secret_markers, control_marker=ctrl)
                results.extend(scan_res)

        # 启动容器执行业务验收
        stop_timeout = int(cfg.get("VERIFY_STOP_TIMEOUT") or 30)
        run_timeout = int(cfg.get("VERIFY_TIMEOUT") or (60 if profile == "serve" else 300))
        env_kv = shlex.split(cfg.get("VERIFY_ENV") or "")
        docker_extra = shlex.split(cfg.get("VERIFY_DOCKER_ARGS") or "")
        out_dir = cfg.get("OUTPUT_DIR") or "/workspace/output"
        verify_start_cmd = cfg.get("VERIFY_START_CMD") or ""
        if profile == "train":
            uid = int(cfg.get("RUNTIME_UID") or 10001)
            gid = int(cfg.get("RUNTIME_GID") or uid)
            host_out = _prepare_train_output_dir(uid, gid)
            if mode != "partitioned" and cfg.get("CONFIG_ENCRYPT") == "on":
                results.extend(_check_monolithic_config_key_rejection(
                    image_ref, uid, gid, out_dir, docker_extra, env_kv, verify_start_cmd,
                ))

        def _build_start_cmd(target_cname: str, target_inst: str, train_out_dir: Optional[str] = None) -> List[str]:
            mount_out = train_out_dir or host_out
            if mode == "partitioned":
                cmd = [
                    sys.executable, os.path.join(engine_dir, "kiln_cli.py"), "start", delivery_dir,
                    "--trusted-pubkey", os.environ["KILN_TRUSTED_PUBKEY"],
                    "--core-key-file", os.environ["KILN_CORE_KEY_FILE"],
                    "--base-dir", base_dir, "--instance-id", target_inst, "--name", target_cname, "--detach",
                ]
                if allow_disk:
                    cmd.append("--allow-disk")
                if os.environ.get("KILN_POLICY_KEY_FILE"):
                    cmd.extend(["--policy-key-file", os.environ["KILN_POLICY_KEY_FILE"]])
                if spec_tmp_path:
                    cmd.extend(["--runtime-spec", spec_tmp_path])
                if profile == "serve":
                    hp = cfg.get("VERIFY_HOST_PORT") or "0"
                    ep = cfg.get("EXPOSE_PORT") or "8000"
                    cmd.extend(["--port", f"127.0.0.1::{ep}" if hp == "0" else f"127.0.0.1:{hp}:{ep}"])
                else:
                    if verify_start_cmd:
                        cmd.extend(["-e", f"KILN_VERIFY_START_CMD={verify_start_cmd}"])
                    cmd.extend(["-v", f"{mount_out}:{out_dir}"])
                for kv in env_kv:
                    cmd.extend(["-e", kv])
                return cmd
            cmd = ["docker", "run", "-d", "--name", target_cname, *docker_extra]
            for kv in env_kv:
                cmd.extend(["-e", kv])
            if cfg.get("CONFIG_ENCRYPT") == "on" and os.environ.get("KILN_CONFIG_KEY"):
                cmd.extend(["-e", "KILN_CONFIG_KEY"])
            if profile == "serve":
                hp = cfg.get("VERIFY_HOST_PORT") or "0"
                ep = cfg.get("EXPOSE_PORT") or "8000"
                cmd.extend(["-p", f"127.0.0.1::{ep}" if hp == "0" else f"127.0.0.1:{hp}:{ep}"])
            else:
                if verify_start_cmd:
                    cmd.extend(["-e", f"KILN_VERIFY_START_CMD={verify_start_cmd}"])
                cmd.extend(["-v", f"{mount_out}:{out_dir}"])
            cmd.append(image_ref)
            return cmd

        if mode == "partitioned" and docker_extra:
            from runtime_spec import parse_legacy_docker_args
            parsed_spec = parse_legacy_docker_args(cfg.get("VERIFY_DOCKER_ARGS") or "")
            fd_s, spec_tmp_path = tempfile.mkstemp(prefix="kiln-rspec-", suffix=".json")
            with os.fdopen(fd_s, "w", encoding="utf-8") as sf:
                json.dump(asdict(parsed_spec), sf)

        sproc = _run(_build_start_cmd(cname, instance_id, train_out_dir=host_out))
        if sproc.returncode != 0:
            results.append(CheckResult("container_start", cname, True, "ERROR", f"启动失败: {(sproc.stderr or sproc.stdout).strip()}"))
            return _print_and_summarize(results)

        def _parse_exit_state(proc_obj: subprocess.CompletedProcess) -> Tuple[Optional[str], Optional[bool], Optional[bool], Optional[str]]:
            if proc_obj.returncode != 0:
                return None, None, None, f"docker inspect 失败（rc={proc_obj.returncode}）"
            parts = (proc_obj.stdout or "").strip().split("\t")
            if len(parts) != 3:
                return None, None, None, f"docker inspect 字段不完整: {(proc_obj.stdout or '').strip()!r}"
            ec_s, run_s, oom_s = parts
            if not ec_s.isdigit() or run_s not in ("true", "false") or oom_s not in ("true", "false"):
                return None, None, None, f"docker inspect 字段格式非法: {parts!r}"
            return ec_s, (run_s == "true"), (oom_s == "true"), None

        def _is_noop_probe(cmd_str: str) -> bool:
            norm = " ".join((cmd_str or "").strip().split())
            return norm in ("", "true", "/bin/true", ":", "exit 0")

        deadline = time.monotonic() + run_timeout
        stop_started = False
        if profile == "serve":
            hc_noop = _is_noop_probe(cfg.get("HEALTHCHECK_CMD") or "")
            vc_noop = _is_noop_probe(cfg.get("VERIFY_CMD") or "")
            if verify_strict == "on" and hc_noop:
                results.append(CheckResult("healthcheck", cname, True, "FAIL", "严格模式拒绝空操作 HEALTHCHECK_CMD"))
                healthy = False
            else:
                healthy = False
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    insp_run = _run(["docker", "inspect", "-f", "{{.State.Running}}", cname])
                    if insp_run.returncode != 0 or insp_run.stdout.strip() != "true":
                        break
                    exec_timeout = max(1, int(math.ceil(remaining)))
                    try:
                        hp = _run(["docker", "exec", cname, "/bin/sh", "/app/.kiln/healthcheck.sh"], timeout=exec_timeout)
                    except subprocess.TimeoutExpired:
                        break
                    if hp.returncode == 0 and time.monotonic() < deadline:
                        healthy = True
                        break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(1)
                results.append(CheckResult("healthcheck", cname, True, "PASS" if healthy else "FAIL", "健康检查通过" if healthy else f"{run_timeout}s 内健康检查未通过"))
            if healthy:
                if vc_noop:
                    st = "FAIL" if verify_strict == "on" else "SKIP"
                    results.append(CheckResult("verify_cmd", cname, (verify_strict == "on"), st, "未提供有效 VERIFY_CMD（严格模式拒绝空操作）"))
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        results.append(CheckResult("verify_cmd", cname, True, "FAIL", f"共享验收截止时间已耗尽（>{run_timeout}s），跳过接口探针"))
                    else:
                        port_proc = _run(["docker", "port", cname, f"{cfg.get('EXPOSE_PORT') or '8000'}/tcp"])
                        port_out = (port_proc.stdout or "").strip()
                        actual_port = port_out.splitlines()[0].rsplit(":", 1)[-1].strip() if port_out else ""
                        if port_proc.returncode != 0 or not actual_port.isdigit() or not (1 <= int(actual_port) <= 65535):
                            results.append(CheckResult("verify_cmd", cname, True, "ERROR", f"无法查询有效映射端口（rc={port_proc.returncode}, out={port_out!r}）"))
                        else:
                            v_env = dict(os.environ, VERIFY_BASE_URL=f"http://127.0.0.1:{actual_port}", VERIFY_CONTAINER=cname, VERSION=cfg["VERSION"], PROJECT_DIR=project_dir)
                            probe_timeout = max(1, int(math.ceil(remaining)))
                            try:
                                vp = _run(["bash", "-euo", "pipefail", "-c", cfg["VERIFY_CMD"]], env=v_env, timeout=probe_timeout)
                                if time.monotonic() >= deadline:
                                    results.append(CheckResult("verify_cmd", cname, True, "FAIL", f"接口探针超过共享截止时间（>{run_timeout}s）"))
                                else:
                                    results.append(CheckResult("verify_cmd", cname, True, "PASS" if vp.returncode == 0 else "FAIL", "接口探针通过" if vp.returncode == 0 else f"接口探针失败（码 {vp.returncode}）"))
                            except subprocess.TimeoutExpired:
                                results.append(CheckResult("verify_cmd", cname, True, "FAIL", f"接口探针超时（剩余预算 {probe_timeout}s）"))
            insp_sr = _run(["docker", "inspect", "-f", "{{.State.Running}}", cname])
            if insp_sr.returncode != 0:
                results.append(CheckResult("stop_signal", cname, True, "ERROR", f"停止演练前 docker inspect 失败（rc={insp_sr.returncode}）"))
            elif insp_sr.stdout.strip() == "true":
                sp = _run(["docker", "stop", "-t", str(stop_timeout), cname])
                ip = _run(["docker", "inspect", "-f", "{{.State.ExitCode}}\t{{.State.Running}}\t{{.State.OOMKilled}}", cname])
                ec, is_run, oom, perr = _parse_exit_state(ip)
                if perr:
                    results.append(CheckResult("stop_signal", cname, True, "ERROR", perr))
                else:
                    results.append(evaluate_stop_result(
                        stop_rc=sp.returncode, inspect_rc=ip.returncode, exit_code_raw=ec,
                        oom_killed=oom, running=bool(is_run),
                        profile="serve", active_sigterm=True, stop_timeout_sec=stop_timeout,
                    ))
            else:
                results.append(CheckResult("stop_signal", cname, True, "UNKNOWN", "服务已不在运行，无法验证停止信号"))
            lproc = _run(["docker", "logs", cname])
            if lproc.returncode != 0:
                results.append(CheckResult("runtime_leak_scan", cname, True, "ERROR", f"读取容器日志失败（rc={lproc.returncode}），无法完成泄漏扫描"))
            else:
                run_log_text = (lproc.stdout or "") + (lproc.stderr or "")
                results.append(scan_logs_and_checkpoints_for_leaks(run_log_text, None, secret_markers))
        else:
            timed_out = True
            while time.monotonic() < deadline:
                insp_run = _run(["docker", "inspect", "-f", "{{.State.Running}}", cname])
                if insp_run.returncode != 0:
                    timed_out = False
                    break
                if insp_run.stdout.strip() != "true":
                    timed_out = False
                    break
                time.sleep(1)
            ip = _run(["docker", "inspect", "-f", "{{.State.ExitCode}}\t{{.State.Running}}\t{{.State.OOMKilled}}", cname])
            ec, is_run, oom, perr = _parse_exit_state(ip)
            train_exit_ok = False
            if perr:
                results.append(CheckResult("train_exit", cname, True, "ERROR", perr))
            elif timed_out or is_run:
                results.append(CheckResult("train_exit", cname, True, "FAIL", f"训练作业超时或仍在运行（ExitCode={ec}, Running={is_run}）"))
            elif ec == "0" and not oom:
                train_exit_ok = True
                results.append(CheckResult("train_exit", cname, True, "PASS", "训练作业正常退出（码 0）"))
            else:
                results.append(CheckResult("train_exit", cname, True, "FAIL", f"训练作业异常退出（ExitCode={ec}, OOMKilled={oom}）"))
            lproc = _run(["docker", "logs", cname])
            if lproc.returncode != 0:
                results.append(CheckResult("container_logs", cname, True, "ERROR", f"读取训练容器日志失败（rc={lproc.returncode}）"))
                run_log_text = ""
            else:
                run_log_text = (lproc.stdout or "") + (lproc.stderr or "")
            ckpt_res = validate_checkpoints(host_out, cfg.get("CKPT_GLOB") or "*.pt")
            results.append(ckpt_res)
            loss_ok = False
            log_ok = False
            leak_ok = False
            if lproc.returncode == 0:
                loss_res = evaluate_losses(run_log_text, loss_tag=cfg.get("LOSS_TAG") or "loss=", enabled=(cfg.get("VERIFY_LOSS") != "off"))
                log_res = check_log_contains(run_log_text, cfg.get("VERIFY_LOG_CONTAINS") or "")
                leak_res = scan_logs_and_checkpoints_for_leaks(run_log_text, host_out, secret_markers)
                results.extend([loss_res, log_res, leak_res])
                loss_ok = (loss_res.status in ("PASS", "SKIP"))
                log_ok = (log_res.status in ("PASS", "SKIP"))
                leak_ok = (leak_res.status in ("PASS", "SKIP"))
            main_train_ok = train_exit_ok and (lproc.returncode == 0) and (ckpt_res.status == "PASS") and loss_ok and log_ok and leak_ok
            # 仅在主作业具备完整成功证据后，才用独立产物目录启动第二个 -stop 业务实例
            if timed_out or is_run:
                _run(["docker", "stop", "-t", str(stop_timeout), cname], timeout=stop_timeout + 15)
                _run(["docker", "rm", "-fv", cname], timeout=stop_timeout + 15)
                results.append(CheckResult(
                    "stop_signal", cfg.get("LAUNCHER") or "single", True, "FAIL",
                    "主训练作业超时仍在运行，已先停止/清理主容器并跳过二次停止演练",
                ))
            elif not main_train_ok:
                results.append(CheckResult(
                    "stop_signal", cfg.get("LAUNCHER") or "single", True, "SKIP",
                    "主训练作业未通过完整成功证据检查，跳过二次停止演练",
                ))
            else:
                stop_host_out = _prepare_train_output_dir(uid, gid)
                stop_started = True
                sd_start = _run(_build_start_cmd(stop_cname, stop_instance_id, train_out_dir=stop_host_out))
                if sd_start.returncode == 0:
                    time.sleep(2)
                    sd_insp = _run(["docker", "inspect", "-f", "{{.State.Running}}", stop_cname])
                    if sd_insp.returncode != 0:
                        results.append(CheckResult(
                            "stop_signal", cfg.get("LAUNCHER") or "single", True, "ERROR",
                            f"停止演练 docker inspect 失败（rc={sd_insp.returncode}）",
                        ))
                    elif sd_insp.stdout.strip() == "true":
                        sp = _run(["docker", "stop", "-t", str(stop_timeout), stop_cname], timeout=stop_timeout + 15)
                        sip = _run(["docker", "inspect", "-f", "{{.State.ExitCode}}\t{{.State.Running}}\t{{.State.OOMKilled}}", stop_cname])
                        sec, sis_run, soom, sperr = _parse_exit_state(sip)
                        if sperr:
                            results.append(CheckResult("stop_signal", cfg.get("LAUNCHER") or "single", True, "ERROR", sperr))
                        else:
                            results.append(evaluate_stop_result(
                                stop_rc=sp.returncode, inspect_rc=sip.returncode, exit_code_raw=sec,
                                oom_killed=soom, running=bool(sis_run),
                                launcher=cfg.get("LAUNCHER") or "single",
                                profile="train", active_sigterm=True, stop_timeout_sec=stop_timeout,
                            ))
                    else:
                        results.append(CheckResult(
                            name="stop_signal",
                            target=cfg.get("LAUNCHER") or "single",
                            required=(verify_strict == "on"),
                            status="UNKNOWN",
                            reason="冒烟作业在发出停止信号前已结束（<2s），未能验证 SIGTERM 语义",
                        ))
                else:
                    results.append(CheckResult("stop_signal", stop_cname, True, "ERROR", f"停止演练容器启动失败: {(sd_start.stderr or sd_start.stdout).strip()}"))
    finally:
        cleanup_budget = int(cfg.get("VERIFY_STOP_TIMEOUT") or 30) + 15
        if mode == "partitioned":
            for cn, iid in ((cname, instance_id), (stop_cname, stop_instance_id)):
                if cn == stop_cname and not (profile == "train" and locals().get("stop_started", False)):
                    continue
                try:
                    cp = _run(
                        [sys.executable, os.path.join(engine_dir, "kiln_cli.py"), "stop", "--name", cn, "--instance-id", iid, "--base-dir", base_dir, "--timeout", str(cfg.get("VERIFY_STOP_TIMEOUT") or 30)],
                        timeout=cleanup_budget,
                    )
                    if cp.returncode != 0:
                        cleanup_errors.append(f"清理容器/实例失败 ({cn}): {(cp.stderr or cp.stdout).strip()}")
                except subprocess.TimeoutExpired:
                    cleanup_errors.append(f"清理容器/实例超时 ({cn}, >{cleanup_budget}s)")
        else:
            try:
                rm1 = _run(["docker", "rm", "-fv", cname], timeout=cleanup_budget)
                if rm1.returncode != 0:
                    cleanup_errors.append(f"清理容器失败 ({cname}, rc={rm1.returncode})")
            except subprocess.TimeoutExpired:
                cleanup_errors.append(f"清理容器超时 ({cname}, >{cleanup_budget}s)")
            if profile == "train" and locals().get("stop_started", False):
                try:
                    rm2 = _run(["docker", "rm", "-fv", stop_cname], timeout=cleanup_budget)
                    if rm2.returncode != 0:
                        cleanup_errors.append(f"清理容器失败 ({stop_cname}, rc={rm2.returncode})")
                except subprocess.TimeoutExpired:
                    cleanup_errors.append(f"清理容器超时 ({stop_cname}, >{cleanup_budget}s)")
        if save_tar and os.path.exists(save_tar):
            os.unlink(save_tar)
        if spec_tmp_path and os.path.exists(spec_tmp_path):
            os.unlink(spec_tmp_path)
        if host_out and os.path.isdir(host_out):
            shutil.rmtree(host_out, ignore_errors=True)
        if stop_host_out and os.path.isdir(stop_host_out):
            shutil.rmtree(stop_host_out, ignore_errors=True)
    if cleanup_errors:
        results.append(CheckResult("cleanup", cname, True, "ERROR", "; ".join(cleanup_errors)))
    return _finalize()


def _cmd_loss(args):
    text = open(args.log_file, encoding="utf-8", errors="replace").read()
    res = evaluate_losses(text, loss_tag=args.loss_tag, enabled=(not args.disabled), mode=args.mode)
    print(json.dumps(asdict(res), ensure_ascii=False))
    return 0 if res.status in ("PASS", "SKIP") else 1


def _cmd_scan(args):
    markers = []
    for spec in args.marker_env:
        label, env_name = spec.split("=", 1)
        val = os.environ.get(env_name, "")
        if val:
            markers.append((label, val))
    results, meta = scan_image_archive(args.archive, secret_markers=markers, control_marker=args.control)
    rep = summarize_results(results)
    rep["meta"] = meta
    if args.report_out:
        write_report(rep, args.report_out)
    print(json.dumps(rep, ensure_ascii=False))
    return rep["exit_code"]


def _cmd_checkpoint(args):
    res = validate_checkpoints(args.dir, args.glob, started_after_ns=args.after_ns)
    print(json.dumps(asdict(res), ensure_ascii=False))
    return 0 if res.status == "PASS" else 1


def _cmd_run_verify(args):
    return run_verify(args.mode, args.project_dir, args.delivery_dir)


def main(argv=None):
    parser = argparse.ArgumentParser(description="kiln-pack 验收共用工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_loss = sub.add_parser("loss")
    p_loss.add_argument("--log-file", required=True)
    p_loss.add_argument("--loss-tag", default="loss=")
    p_loss.add_argument("--mode", choices=("non_increasing", "strict_decreasing"), default="non_increasing")
    p_loss.add_argument("--disabled", action="store_true")
    p_loss.set_defaults(func=_cmd_loss)

    p_scan = sub.add_parser("scan-archive")
    p_scan.add_argument("--archive", required=True)
    p_scan.add_argument("--control", default=None)
    p_scan.add_argument("--marker-env", action="append", default=[], help="格式: label=ENV_NAME")
    p_scan.add_argument("--report-out", default=None)
    p_scan.set_defaults(func=_cmd_scan)

    p_ckpt = sub.add_parser("checkpoint")
    p_ckpt.add_argument("--dir", required=True)
    p_ckpt.add_argument("--glob", required=True)
    p_ckpt.add_argument("--after-ns", type=int, default=0)
    p_ckpt.set_defaults(func=_cmd_checkpoint)

    p_run = sub.add_parser("run-verify", help="统一验收入口（serve/train/partitioned）")
    p_run.add_argument("--mode", choices=("serve", "train", "partitioned"), required=True)
    p_run.add_argument("project_dir")
    p_run.add_argument("delivery_dir", nargs="?", default=None)
    p_run.set_defaults(func=_cmd_run_verify)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"overall": "ERROR", "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
