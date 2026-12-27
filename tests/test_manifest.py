# SPDX-License-Identifier: Apache-2.0
"""M01 / M02 / M03 回归测试：文件选择、递归 **、CONFIG_GLOBS ** 拒绝、路径安全、清单独立核对。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "engine"))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

import compile_protect
import manifest


def _touch(root, rel, content="x = 1\n"):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


class TestManifestSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_m01_recursive_globstar_and_dedup(self):
        """M01: app/**/logic.py 精确选中根层、一层、两层，重叠规则只记录一次。"""
        _touch(self.root, "app/logic.py")
        _touch(self.root, "app/one/logic.py")
        _touch(self.root, "app/one/two/logic.py")
        _touch(self.root, "app/other.py")
        exp = manifest.build_expected_manifest(
            src_abs=self.root,
            protect_globs=["app/**/logic.py", "app/one/logic.py"],
            delivery_mode="monolithic",
        )
        self.assertEqual(
            exp["protected"],
            ["app/logic.py", "app/one/logic.py", "app/one/two/logic.py"],
        )

    def test_m02_config_globstar_rejected_before_expansion(self):
        """M02: configs/**/*.yaml 必须在文件系统展开前被拒绝（即使只存在一层目录）。"""
        _touch(self.root, "app/a.py")
        _touch(self.root, "configs/sub/a.yaml")
        with self.assertRaises(manifest.ManifestError) as ctx:
            manifest.build_expected_manifest(
                src_abs=self.root,
                protect_globs=["app/a.py"],
                config_globs=["configs/**/*.yaml"],
                config_encrypt=True,
            )
        self.assertIn("不支持 **", str(ctx.exception))

    def test_m02_config_normal_zero_match_and_spaces(self):
        """M02: 正常匹配、带空格文件名、零匹配报错。"""
        _touch(self.root, "app/a.py")
        _touch(self.root, "configs/my policy.yaml", "k: 1\n")
        exp = manifest.build_expected_manifest(
            src_abs=self.root,
            protect_globs=["app/a.py"],
            config_globs=["configs/my policy.yaml"],
            config_encrypt=True,
        )
        self.assertEqual(exp["policy"], ["configs/my policy.yaml"])
        self.assertEqual(
            manifest.parse_pack_conf_globs("configs/my policy.yaml", self.root),
            ["configs/my policy.yaml"],
        )

        with self.assertRaises(manifest.ManifestError):
            manifest.build_expected_manifest(
                src_abs=self.root,
                protect_globs=["app/a.py"],
                config_globs=["configs/*.toml"],
                config_encrypt=True,
            )

    def test_m02_cross_partition_and_unclassified_rejected(self):
        """M02: 分区模式下重复归属、敏感文件入公开、未归属文件均阻断。"""
        _touch(self.root, "main.py")
        _touch(self.root, "app/secret.py")
        _touch(self.root, "extra.py")
        _touch(self.root, ".env", "KEY=1\n")
        with self.assertRaises(manifest.ManifestError):
            manifest.build_expected_manifest(
                src_abs=self.root,
                protect_globs=["app/secret.py"],
                public_globs=["main.py", "app/secret.py"],
                delivery_mode="partitioned",
            )
        with self.assertRaises(manifest.ManifestError):
            manifest.build_expected_manifest(
                src_abs=self.root,
                protect_globs=["app/secret.py"],
                public_globs=["main.py", ".env"],
                delivery_mode="partitioned",
            )
        with self.assertRaises(manifest.ManifestError):
            manifest.build_expected_manifest(
                src_abs=self.root,
                protect_globs=["app/secret.py"],
                public_globs=["main.py"],
                delivery_mode="partitioned",
            )

    def test_rebuild_ignores_existing_delivery_dir(self):
        """再次打包时，项目下已有的 delivery/ 四件套不能被当成未归属源文件。"""
        _touch(self.root, "main.py")
        _touch(self.root, "logic.py")
        _touch(self.root, "delivery/runtime.tar", "not-source")
        _touch(self.root, "delivery/manifest.json", "{}")
        exp = manifest.build_expected_manifest(
            src_abs=self.root,
            protect_globs=["logic.py"],
            public_globs=["main.py"],
            delivery_mode="partitioned",
            start_cmd="python main.py",
        )
        self.assertNotIn("delivery/runtime.tar", exp["src_snapshot"])
        self.assertEqual(exp["public"], ["main.py"])

    def test_m03_symlink_traversal_reserved_and_output_dir(self):
        """M03: 拒绝符号链接、越界、保留 .kiln 路径及危险 OUTPUT_DIR。"""
        _touch(self.root, "real.py")
        link_path = Path(self.root) / "link.py"
        os.symlink(str(Path(self.root) / "real.py"), str(link_path))
        with self.assertRaises(manifest.ManifestError):
            manifest.scan_source_tree(self.root)
        link_path.unlink()

        with self.assertRaises(manifest.ManifestError):
            manifest.normalize_rel_path("../escape.py")
        with self.assertRaises(manifest.ManifestError):
            manifest.normalize_rel_path(".kiln/launch.sh")
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_output_dir("/")
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_output_dir("/app")
        with self.assertRaises(manifest.ManifestError):
            manifest.validate_output_dir(os.path.dirname(self.root), src_abs=self.root)

    def test_m03_verify_compiler_and_inventory(self):
        """M03: 拦截少报文件、错误扩展名、源明文残留、未知文件。"""
        expected = {
            "protected": ["app/a.py", "app/b.py"],
            "policy": ["configs/p.yaml"],
            "public": ["main.py"],
            "pack_keep": [],
        }
        suffixes = (".cpython-311-x86_64-linux-gnu.so", ".so")
        soabi = "cpython-311-x86_64-linux-gnu"

        # 正常
        good_actual = {
            "sources": ["app/a.py", "app/b.py"],
            "mapping": {
                "app/a.py": "app/a.cpython-311-x86_64-linux-gnu.so",
                "app/b.py": "app/b.cpython-311-x86_64-linux-gnu.so",
            },
            "artifacts": {
                "app/a.cpython-311-x86_64-linux-gnu.so": {"source": "app/a.py", "size": 12, "sha256": "a" * 64},
                "app/b.cpython-311-x86_64-linux-gnu.so": {"source": "app/b.py", "size": 12, "sha256": "b" * 64},
            },
        }
        self.assertEqual(manifest.verify_compiler_output(expected, good_actual, suffixes, soabi), [])

        # 少报一个文件
        missing_actual = {
            "sources": ["app/a.py"],
            "mapping": {"app/a.py": "app/a.cpython-311-x86_64-linux-gnu.so"},
        }
        self.assertTrue(manifest.verify_compiler_output(expected, missing_actual, suffixes, soabi))

        # 错误扩展名（ABI 不符）
        bad_ext_actual = {
            "sources": ["app/a.py", "app/b.py"],
            "mapping": {
                "app/a.py": "app/a.cpython-310-x86_64-linux-gnu.so",
                "app/b.py": "app/b.cpython-311-x86_64-linux-gnu.so",
            },
        }
        self.assertTrue(manifest.verify_compiler_output(expected, bad_ext_actual, suffixes, soabi))

        # 交付物残留明文 + 未知文件
        bad_inv = [
            "main.py",
            "app/a.py",
            "app/a.cpython-311-x86_64-linux-gnu.so",
            "app/b.cpython-311-x86_64-linux-gnu.so",
            "configs/p.yaml.enc",
            "unexpected.bin",
        ]
        errs = manifest.verify_delivery_inventory(expected, bad_inv, require_no_unknown=True, extension_suffixes=suffixes, soabi=soabi)
        self.assertTrue(any("明文" in e for e in errs))
        self.assertTrue(any("未知文件" in e for e in errs))

    def test_m03_verify_import_origin_detects_shadowing(self):
        """M03: 导入模块来自非预期路径（误载底座同名包）必须报错。"""
        class FakeSpec:
            def __init__(self, origin):
                self.origin = origin
                self.loader = type("ExtensionFileLoader", (), {})()

        class FakeMod:
            def __init__(self, origin):
                self.__spec__ = FakeSpec(origin)
                self.__file__ = origin

        with self.assertRaises(RuntimeError) as ctx:
            compile_protect.verify_import_origin(
                "scheduler.policy",
                "/app/scheduler/policy.so",
                importer=lambda _m: FakeMod("/usr/lib/python3.11/site-packages/scheduler/policy.so"),
            )
        self.assertIn("加载来源不匹配", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
