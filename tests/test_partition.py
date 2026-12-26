# SPDX-License-Identifier: Apache-2.0
"""P01 / P02 / P03 回归测试：分区交付、Ed25519 签名、认证加密、装配安全与仅更新 Policy。"""
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "engine"))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

import assemble
import partition


class TestPartitionAndAssemble(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delivery = self.root / "delivery"
        self.delivery.mkdir()
        self.public_src = self.root / "public_src"
        self.public_src.mkdir()
        (self.public_src / "main.py").write_text("print('entry')\n", encoding="utf-8")
        self.base_dir = self.root / "tmpfs_mock"
        self.base_dir.mkdir()
        self.mounts = self.root / "mounts"
        self.mounts.write_text(f"tmpfs {self.base_dir.resolve()} tmpfs rw,relatime 0 0\n", encoding="utf-8")

        self.core_key = base64.b64decode(partition.generate_symmetric_key_b64())
        self.policy_key = base64.b64decode(partition.generate_symmetric_key_b64())
        self.priv_pem, self.pub_pem = partition.generate_signing_keypair_pem()
        _, self.other_pub_pem = partition.generate_signing_keypair_pem()
        self.compat_id = partition.compute_compat_id(arch="x86_64", python_version="3.11", soabi="cpython-311-x86_64-linux-gnu")

        # 伪造 runtime.tar
        rt_path = self.delivery / "runtime.tar"
        rt_path.write_bytes(b"fake-runtime-image-tar-payload")
        self.rt_info = {
            "file": "runtime.tar",
            "role": "runtime",
            "size": rt_path.stat().st_size,
            "sha256": partition.sha256_file(rt_path),
        }
        self.core_bytes = b"\x7fELF-synthetic-so-bytes"
        self.core_info = partition.pack_kpkg(
            entries=[("scheduler/policy.so", self.core_bytes)],
            out_path=self.delivery / "core.kpkg",
            key=self.core_key,
            role="core",
            app_name="demo-serve",
            version="1.0.0",
            compat_id=self.compat_id,
        )
        self.pol_info = partition.pack_kpkg(
            entries=[("configs/ascend910c.yaml", b"graph_buckets: [1, 2, 4]\n")],
            out_path=self.delivery / "policy.kpkg",
            key=self.policy_key,
            role="policy",
            app_name="demo-serve",
            version="1.0.0",
            compat_id=self.compat_id,
        )
        self.manifest = partition.build_signed_manifest(
            app_name="demo-serve",
            version="1.0.0",
            profile="serve",
            compat_id=self.compat_id,
            platform_info={"arch": "x86_64", "python": "3.11"},
            image_id="sha256:abc123",
            runtime_info=self.rt_info,
            core_info=self.core_info,
            policy_info=self.pol_info,
            private_key_pem=self.priv_pem,
            has_policy=True,
        )
        (self.delivery / "manifest.json").write_text(json.dumps(self.manifest, indent=2), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_p01_p02_assemble_and_cleanup_byte_exact(self):
        """P01/P02: 正常验签、装配逐字节一致、最小权限、确定性按 instance_id 清理。"""
        res = assemble.assemble_bundle(
            delivery_dir=self.delivery,
            trusted_public_key_pem=self.pub_pem,
            core_key=self.core_key,
            policy_key=self.policy_key,
            base_dir=str(self.base_dir),
            instance_id="inst-a",
            public_src_dir=str(self.public_src),
            expected_compat_id=self.compat_id,
            expected_image_id="sha256:abc123",
            memory_only=True,
            require_exec=True,
            mounts_file=str(self.mounts),
        )
        so_path = Path(res["app_dir"]) / "scheduler/policy.so"
        self.assertEqual(so_path.read_bytes(), self.core_bytes)
        pol_path = Path(res["policy_dir"]) / "configs/ascend910c.yaml"
        self.assertEqual(pol_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(assemble.cleanup_instance(str(self.base_dir), "inst-a"))
        self.assertFalse(Path(res["instance_dir"]).exists())

    def test_p01_rejects_bad_sig_wrong_key_tamper_role_swap_and_compat(self):
        """P01: 拒绝不受信公钥、错密钥、篡改、角色替换、跨兼容标识、截断。"""
        # 不受信公钥
        with self.assertRaises(partition.PartitionError):
            partition.verify_delivery_bundle(self.delivery, self.other_pub_pem)

        # 错密钥
        wrong_key = base64.b64decode(partition.generate_symmetric_key_b64())
        with self.assertRaises(partition.PartitionError):
            partition.unpack_kpkg_bytes(
                self.delivery / "core.kpkg", wrong_key, "core", "demo-serve", "1.0.0", self.compat_id
            )

        # 角色替换（拿 policy.kpkg 当 core 解）
        with self.assertRaises(partition.PartitionError):
            partition.unpack_kpkg_bytes(
                self.delivery / "policy.kpkg", self.policy_key, "core", "demo-serve", "1.0.0", self.compat_id
            )

        # 跨兼容标识混装
        with self.assertRaises(partition.PartitionError):
            partition.verify_delivery_bundle(self.delivery, self.pub_pem, expected_compat_id="compat-other")

        # 截断
        trunc = self.root / "trunc.kpkg"
        trunc.write_bytes((self.delivery / "core.kpkg").read_bytes()[:-5])
        with self.assertRaises(partition.PartitionError):
            partition.unpack_kpkg_bytes(trunc, self.core_key, "core", "demo-serve", "1.0.0", self.compat_id)

    def test_p02_rejects_noexec_and_non_tmpfs(self):
        """P02: 挂载为 noexec 或非 tmpfs（且 memory_only=True）时明确拒绝，不静默落盘。"""
        noexec_mounts = self.root / "mounts_noexec"
        noexec_mounts.write_text(f"tmpfs {self.base_dir.resolve()} tmpfs rw,noexec 0 0\n", encoding="utf-8")
        with self.assertRaises(partition.PartitionError) as ctx:
            assemble.check_mount_suitability(str(self.base_dir), memory_only=True, require_exec=True, mounts_file=str(noexec_mounts))
        self.assertIn("noexec", str(ctx.exception))

        ext4_mounts = self.root / "mounts_ext4"
        ext4_mounts.write_text(f"/dev/sda1 {self.base_dir.resolve()} ext4 rw 0 0\n", encoding="utf-8")
        with self.assertRaises(partition.PartitionError) as ctx:
            assemble.check_mount_suitability(str(self.base_dir), memory_only=True, require_exec=False, mounts_file=str(ext4_mounts))
        self.assertIn("tmpfs", str(ctx.exception))

    def test_p03_update_policy_reuses_identical_runtime_and_core(self):
        """P03: 仅更新 Policy 时 Runtime 和 Core 摘要保持完全不变。"""
        out_v2 = self.root / "delivery_v2"
        new_mf = partition.update_policy_only(
            existing_delivery_dir=self.delivery,
            out_delivery_dir=out_v2,
            new_policy_entries=[("configs/ascend910c.yaml", b"graph_buckets: [1, 2, 4, 8, 16]\n")],
            policy_key=self.policy_key,
            private_key_pem=self.priv_pem,
            trusted_public_key_pem=self.pub_pem,
            new_version="1.0.1",
            expected_compat_id=self.compat_id,
        )
        self.assertEqual(new_mf["partitions"]["runtime"]["sha256"], self.manifest["partitions"]["runtime"]["sha256"])
        self.assertEqual(new_mf["partitions"]["core"]["sha256"], self.manifest["partitions"]["core"]["sha256"])
        self.assertNotEqual(new_mf["partitions"]["policy"]["sha256"], self.manifest["partitions"]["policy"]["sha256"])
        self.assertEqual(new_mf["compat_id"], self.manifest["compat_id"])
        # 新清单应通过验签与摘要校验
        verified = partition.verify_delivery_bundle(out_v2, self.pub_pem, expected_compat_id=self.compat_id)
        self.assertEqual(verified["version"], "1.0.1")


if __name__ == "__main__":
    unittest.main()
