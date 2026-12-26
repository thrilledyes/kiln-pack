#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack 验收共用逻辑（仅依赖标准库）：
  1. 统一状态模型：PASS / FAIL / ERROR / SKIP / UNKNOWN（只有全部必需项 PASS 才通过）；
  2. loss 解析与收敛校验：支持引号、科学计数法、自定义 LOSS_TAG，拒绝中途 NaN/Inf/溢出/单点；
  3. 流式 docker save / OCI 归档逐层扫描：支持 plain tar、gzip、zstd，区分未命中与工具错误；
  4. stop / PID 1 结果判定：校验 stop 退出码、inspect 退出码、OOMKilled、137 及过短作业；
  5. checkpoint 校验：本次产生、根目录内、非链接、非空的普通文件。
"""
import argparse
import gzip
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from dataclasses import dataclass, asdict
from typing import Iterable, List, Optional, Sequence, Tuple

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

    兼容：
      - loss=1.23, loss=1e-3, loss=-0.5
      - 'loss': '1.23', 'loss': 1.23e-2
      - NaN / Inf / -Inf / nan / inf / 溢出或残缺标记
    """
    escaped = re.escape(loss_tag)
    pattern = re.compile(escaped + r"""['"]?([^\s,'"}]+)""")
    samples = []
    for match in pattern.finditer(log_text):
        raw = match.group(1).strip().strip("'\"")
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
) -> CheckResult:
    """判定容器停止与 PID 1 信号语义。"""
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
            reason=f"等待 docker stop 超时（>{stop_timeout_sec}s）",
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
            reason=f"docker stop 后正常退出（退出码 0）",
        )
    # torchrun 等启动器在收到信号后可能非零退出（如 1），但仅当 worker 完成证据成立时接受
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


def validate_checkpoints(host_out_dir: str, glob_pattern: str, started_after_ns: int = 0) -> CheckResult:
    """校验 checkpoint：本次产生、位于根目录内、普通文件、非符号链接、非空。"""
    import fnmatch
    if not os.path.isdir(host_out_dir):
        return CheckResult(
            name="checkpoint",
            target=glob_pattern,
            required=True,
            status="ERROR",
            reason=f"产物目录不存在: {host_out_dir}",
        )
    root_real = os.path.realpath(host_out_dir)
    matched = []
    for entry in sorted(os.scandir(host_out_dir), key=lambda e: e.name):
        if not fnmatch.fnmatchcase(entry.name, glob_pattern):
            continue
        st = os.lstat(entry.path)
        if stat.S_ISLNK(st.st_mode):
            return CheckResult(
                name="checkpoint",
                target=entry.name,
                required=True,
                status="FAIL",
                reason=f"checkpoint 不能是符号链接: {entry.name}",
            )
        if not stat.S_ISREG(st.st_mode):
            return CheckResult(
                name="checkpoint",
                target=entry.name,
                required=True,
                status="FAIL",
                reason=f"checkpoint 必须是普通文件: {entry.name}",
            )
        if os.path.realpath(entry.path) != os.path.join(root_real, entry.name):
            return CheckResult(
                name="checkpoint",
                target=entry.name,
                required=True,
                status="FAIL",
                reason=f"checkpoint 越出产物目录: {entry.name}",
            )
        if st.st_size <= 0:
            return CheckResult(
                name="checkpoint",
                target=entry.name,
                required=True,
                status="FAIL",
                reason=f"checkpoint 为空文件（0 字节）: {entry.name}",
            )
        if started_after_ns and st.st_mtime_ns < started_after_ns:
            continue
        matched.append(entry.name)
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
        # 仍完整读完以捕获压缩/截断错误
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
            proc = subprocess.Popen(
                [zstd_bin, "-dc"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            # 用线程/简化管道避免死锁：先按分块喂给 stdin 的风险较小时用 tempfile，这里写到临时文件更安全
            import tempfile
            with tempfile.TemporaryFile() as tmp_in:
                shutil.copyfileobj(raw_f, tmp_in)
                tmp_in.seek(0)
                proc.kill() if proc.poll() is None else None
                proc.communicate()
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
        # 保留去重顺序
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
    """扫描 docker save / OCI tar 归档的所有层，绝不在报告中输出敏感标记值。

    secret_markers: list of (label, value)，仅 label 会出现在报告中。
    """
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


def _cmd_loss(args):
    text = open(args.log_file, encoding="utf-8", errors="replace").read()
    res = evaluate_losses(text, loss_tag=args.loss_tag, enabled=(not args.disabled), mode=args.mode)
    print(json.dumps(asdict(res), ensure_ascii=False))
    if res.status == "PASS" or res.status == "SKIP":
        return 0
    return 1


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

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"overall": "ERROR", "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
