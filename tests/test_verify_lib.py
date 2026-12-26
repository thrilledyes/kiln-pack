# SPDX-License-Identifier: Apache-2.0
"""V01 / V02 / V03 / V04 回归测试：验收假通过拦截、逐层扫描、loss 有限性、stop/PID 1 与 checkpoint 校验。"""
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "engine"))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

import verify_lib


def _make_docker_save_tar(path, layers, extra_manifest_layers=None):
    """构造最小 docker save 格式 tar，layers 为 [(name, bytes), ...]。"""
    with tarfile.open(path, "w") as tf:
        layer_names = []
        for name, data in layers:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
            layer_names.append(name)
        cfg_data = json.dumps({"architecture": "amd64"}).encode("utf-8")
        cinfo = tarfile.TarInfo(name="config.json")
        cinfo.size = len(cfg_data)
        tf.addfile(cinfo, io.BytesIO(cfg_data))
        mf_layers = extra_manifest_layers if extra_manifest_layers is not None else layer_names
        mf = json.dumps([{"Config": "config.json", "Layers": mf_layers}]).encode("utf-8")
        minfo = tarfile.TarInfo(name="manifest.json")
        minfo.size = len(mf)
        tf.addfile(minfo, io.BytesIO(mf))


class TestVerifyLib(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_v01_missing_layer_and_missing_zstd_are_error(self):
        """V01: 缺层、未知 zstd（工具缺失）、归档不存在均返回 ERROR，绝不虚假 PASS。"""
        # 归档不存在
        res, _ = verify_lib.scan_image_archive(str(self.root / "missing.tar"), control_marker="CTRL")
        self.assertEqual(verify_lib.summarize_results(res)["overall"], "ERROR")

        # manifest 引用了不存在的层（即使另一层有控制样本）
        t1 = self.root / "missing_layer.tar"
        _make_docker_save_tar(t1, [("layer1.tar", b"CTRL ok")], extra_manifest_layers=["layer1.tar", "layer2.tar"])
        res, _ = verify_lib.scan_image_archive(str(t1), control_marker="CTRL")
        self.assertEqual(verify_lib.summarize_results(res)["overall"], "ERROR")

        # zstd 压缩层但缺少 zstd 工具
        t2 = self.root / "zstd_layer.tar"
        _make_docker_save_tar(t2, [("layer1.tar", b"CTRL ok"), ("layer2.tar.zst", b"\x28\xb5\x2f\xfddead")])
        with mock.patch("shutil.which", return_value=None):
            res, _ = verify_lib.scan_image_archive(str(t2), control_marker="CTRL")
        self.assertEqual(verify_lib.summarize_results(res)["overall"], "ERROR")

        # 一层截断损坏，另一层控制样本正常：必须 ERROR，不能因控制样本而 PASS
        import gzip
        t3 = self.root / "truncated_layer.tar"
        good = gzip.compress(b"CTRL ok")
        truncated = gzip.compress(b"payload-without-secret")[:8]
        _make_docker_save_tar(t3, [("layer1.tar.gz", truncated), ("layer2.tar.gz", good)])
        res, _ = verify_lib.scan_image_archive(str(t3), control_marker="CTRL")
        self.assertEqual(verify_lib.summarize_results(res)["overall"], "ERROR")

        # 报告写入失败必须抛错，不能假装验收完成
        blocked = self.root / "not-a-dir"
        blocked.write_text("x", encoding="utf-8")
        with self.assertRaises(OSError):
            verify_lib.write_report({"overall": "PASS"}, str(blocked / "report.json"))

        # docker inspect 失败记 ERROR
        self.assertEqual(verify_lib.evaluate_stop_result(0, 125, "0").status, "ERROR")

    def test_v02_canary_in_deleted_layer_caught_without_leaking_value(self):
        """V02: 旧层（后续层删除）中的合成 canary 被拦截，且报告不含 canary 原值。"""
        canary = "SYNTHETIC_CANARY_9f8e7d6c5b"
        tar_path = self.root / "canary.tar"
        _make_docker_save_tar(
            tar_path,
            [
                ("layer_old.tar", f"old deleted file with {canary}".encode("utf-8")),
                ("layer_new.tar", b"[kiln] app=demo"),
            ],
        )
        res, meta = verify_lib.scan_image_archive(
            str(tar_path),
            secret_markers=[("SECRET_CANARY", canary)],
            control_marker="[kiln] app=",
        )
        rep = verify_lib.summarize_results(res)
        self.assertEqual(rep["overall"], "FAIL")
        self.assertEqual(meta["hit_labels"], ["SECRET_CANARY"])
        self.assertNotIn(canary, json.dumps(rep, ensure_ascii=False))

    def test_v03_loss_parsing_edge_cases(self):
        """V03: 5->NaN->1、单点、持平、上升、下降、引号与科学计数法。"""
        self.assertEqual(verify_lib.evaluate_losses("loss=5\nloss=NaN\nloss=1\n").status, "FAIL")
        self.assertEqual(verify_lib.evaluate_losses("loss=5\nloss=inf\nloss=1\n").status, "FAIL")
        self.assertEqual(verify_lib.evaluate_losses("loss=1.5\n").status, "FAIL")
        self.assertEqual(verify_lib.evaluate_losses("loss=1.5\nloss=2.0\n").status, "FAIL")
        self.assertEqual(verify_lib.evaluate_losses("loss=1.5\nloss=1.5\n", mode="non_increasing").status, "PASS")
        self.assertEqual(verify_lib.evaluate_losses("loss=1.5\nloss=1.5\n", mode="strict_decreasing").status, "FAIL")
        self.assertEqual(verify_lib.evaluate_losses("'loss': '1.2e+0'\n'loss': '3.4e-1'\n", loss_tag="'loss': ").status, "PASS")
        self.assertEqual(verify_lib.evaluate_losses("", enabled=False).status, "SKIP")

    def test_v03_checkpoint_rejects_empty_and_symlink(self):
        """V03: 拒绝 0 字节 checkpoint 和符号链接。"""
        empty = self.root / "model.pt"
        empty.write_bytes(b"")
        self.assertEqual(verify_lib.validate_checkpoints(str(self.root), "*.pt").status, "FAIL")

        empty.write_bytes(b"ok-weights")
        self.assertEqual(verify_lib.validate_checkpoints(str(self.root), "*.pt").status, "PASS")

        link = self.root / "link.pt"
        os.symlink(str(empty), str(link))
        self.assertEqual(verify_lib.validate_checkpoints(str(self.root), "*.pt").status, "FAIL")

    def test_v04_stop_and_pid1_semantics(self):
        """V04: 覆盖 137、OOM、stop 失败、空退出码、过短作业、torchrun worker 收尾证据。"""
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "137").status, "FAIL")
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "0", oom_killed=True).status, "FAIL")
        self.assertEqual(verify_lib.evaluate_stop_result(1, 0, "0").status, "ERROR")
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "").status, "ERROR")
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "0", too_short=True).status, "UNKNOWN")
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "0").status, "PASS")
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "1", launcher="torchrun", worker_ckpt_ok=False).status, "FAIL")
        self.assertEqual(verify_lib.evaluate_stop_result(0, 0, "1", launcher="torchrun", worker_ckpt_ok=True).status, "PASS")


if __name__ == "__main__":
    unittest.main()
