# SPDX-License-Identifier: Apache-2.0
"""v4.1 P0 修复与零热路径审计加固回归测试（无需 Docker/GPU/cryptography）。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ENGINE_DIR = os.path.join(ROOT_DIR, "engine")
TESTS_DIR = os.path.join(ROOT_DIR, "tests")
for p in (ENGINE_DIR, TESTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import bench_hotpath  # noqa: E402
import manifest as mf  # noqa: E402
import verify_lib as vl  # noqa: E402


class TestV41StopAndVerify(unittest.TestCase):
    def test_running_with_exit_zero_fails(self):
        res = vl.evaluate_stop_result(
            stop_rc=0, inspect_rc=0, exit_code_raw="0", running=True, profile="train"
        )
        self.assertEqual(res.status, "FAIL")

    def test_timed_out_with_exit_zero_fails(self):
        res = vl.evaluate_stop_result(
            stop_rc=0, inspect_rc=0, exit_code_raw="0", timed_out=True, profile="train"
        )
        self.assertEqual(res.status, "FAIL")

    def test_143_only_allowed_for_active_sigterm(self):
        ok_serve = vl.evaluate_stop_result(
            stop_rc=0, inspect_rc=0, exit_code_raw="143", profile="serve", active_sigterm=True
        )
        self.assertEqual(ok_serve.status, "PASS")
        ok_train = vl.evaluate_stop_result(
            stop_rc=0, inspect_rc=0, exit_code_raw="143", profile="train", active_sigterm=True
        )
        self.assertEqual(ok_train.status, "PASS")
        bad_passive_serve = vl.evaluate_stop_result(
            stop_rc=0, inspect_rc=0, exit_code_raw="143", profile="serve", active_sigterm=False
        )
        self.assertEqual(bad_passive_serve.status, "FAIL")
        bad_passive_train = vl.evaluate_stop_result(
            stop_rc=0, inspect_rc=0, exit_code_raw="143", profile="train", active_sigterm=False
        )
        self.assertEqual(bad_passive_train.status, "FAIL")

    def test_log_and_checkpoint_leak_scan_redacts_secret(self):
        secret = "TOP_SECRET_POLICY_TOKEN_XYZ"
        with tempfile.TemporaryDirectory() as td:
            ckpt = Path(td) / "model.pt"
            ckpt.write_bytes(b"header-" + secret.encode("utf-8") + b"-tail")
            res = vl.scan_logs_and_checkpoints_for_leaks(
                f"normal log line\nleaked={secret}\n",
                td,
                [("CONFIG_MARKER", secret)],
            )
            self.assertEqual(res.status, "FAIL")
            self.assertNotIn(secret, res.reason)
            self.assertIn("log:CONFIG_MARKER", res.reason)
            self.assertIn("ckpt:CONFIG_MARKER", res.reason)

    def test_nested_checkpoint_and_symlink_parent_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            nested = Path(td) / "step-10"
            nested.mkdir()
            (nested / "model.pt").write_bytes(b"weights")
            ok = vl.validate_checkpoints(td, "step-*/model.pt")
            self.assertEqual(ok.status, "PASS")

            # 父目录符号链接应被拒绝或跳过不计为有效
            outside = tempfile.mkdtemp()
            try:
                (Path(outside) / "model.pt").write_bytes(b"evil")
                link_dir = Path(td) / "step-99"
                os.symlink(outside, link_dir)
                # 删掉合法文件后仅剩符号链接父目录 -> 绝不能 PASS
                (nested / "model.pt").unlink()
                res = vl.validate_checkpoints(td, "step-*/model.pt")
                self.assertNotEqual(res.status, "PASS")
            finally:
                import shutil
                shutil.rmtree(outside, ignore_errors=True)

    def test_required_coverage_catches_missing(self):
        checks = [vl.CheckResult("a", "t", True, "PASS", "ok")]
        miss = vl.check_required_coverage(checks, ["a", "b"])
        self.assertIsNotNone(miss)
        self.assertEqual(miss.status, "ERROR")


class TestV41ManifestAndDeliveryDir(unittest.TestCase):
    def test_public_glob_star_conflicts_with_exclude_and_build_only(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("print(1)\n", encoding="utf-8")
            (Path(td) / "secret_mod.py").write_text("def f(): return 1\n", encoding="utf-8")
            (Path(td) / "notes.txt").write_text("drop\n", encoding="utf-8")
            with self.assertRaises(mf.ManifestError):
                mf.build_expected_manifest(
                    src_abs=td,
                    protect_globs=["secret_mod.py"],
                    public_globs=["*"],
                    exclude_globs=["notes.txt"],
                    delivery_mode="partitioned",
                )

    def test_verify_view_inventory_three_way(self):
        exp = {
            "public": ["app.py"],
            "protected": ["core/algo.py"],
            "policy": ["cfg.yaml"],
            "pack_keep": [],
        }
        self.assertEqual(mf.verify_view_inventory(exp, "runtime", ["app.py"]), [])
        self.assertTrue(mf.verify_view_inventory(exp, "runtime", ["app.py", "cfg.yaml"]))
        self.assertTrue(mf.verify_view_inventory(exp, "runtime", ["app.py", "core/algo.so"]))
        self.assertEqual(mf.verify_view_inventory(exp, "core", ["core/algo.so"]), [])
        self.assertTrue(mf.verify_view_inventory(exp, "core", ["core/algo.py"]))
        self.assertEqual(mf.verify_view_inventory(exp, "policy", ["cfg.yaml"]), [])
        self.assertTrue(mf.verify_view_inventory(exp, "policy", ["cfg.yaml", "extra.yaml"]))

    def test_validate_delivery_dir_rejects_unsafe_targets(self):
        with self.assertRaises(mf.ManifestError):
            mf.validate_delivery_dir("/")
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "proj"
            proj.mkdir()
            with self.assertRaises(mf.ManifestError):
                mf.validate_delivery_dir(str(proj), project_root=str(proj))
            with self.assertRaises(mf.ManifestError):
                mf.validate_delivery_dir(td, project_root=str(proj))
            unmanaged = Path(td) / "unmanaged"
            unmanaged.mkdir()
            (unmanaged / "important.txt").write_text("do not delete", encoding="utf-8")
            with self.assertRaises(mf.ManifestError):
                mf.validate_delivery_dir(str(unmanaged), project_root=str(proj))
            only_manifest = Path(td) / "only_manifest"
            only_manifest.mkdir()
            (only_manifest / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(mf.ManifestError):
                mf.validate_delivery_dir(str(only_manifest), project_root=str(proj))
            managed = Path(td) / "managed"
            managed.mkdir()
            (managed / ".kiln-delivery").write_text("kiln.delivery.v1\n", encoding="utf-8")
            (managed / "manifest.json").write_text("{}", encoding="utf-8")
            self.assertEqual(
                mf.validate_delivery_dir(str(managed), project_root=str(proj)),
                os.path.normpath(str(managed)),
            )


class TestV41HotpathAudit(unittest.TestCase):
    def test_missing_duplicate_syntax_error_never_pass(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "svc.py"
            f.write_text("def serve():\n    return 1\n", encoding="utf-8")
            miss = bench_hotpath.audit_hotpath_function(f, "nonexistent")
            self.assertEqual(miss["status"], "FAIL")

            dup = Path(td) / "dup.py"
            dup.write_text("def serve():\n    return 1\ndef serve():\n    return 2\n", encoding="utf-8")
            self.assertEqual(bench_hotpath.audit_hotpath_function(dup, "serve")["status"], "ERROR")

            bad = Path(td) / "bad.py"
            bad.write_text("def serve(:\n", encoding="utf-8")
            self.assertEqual(bench_hotpath.audit_hotpath_function(bad, "serve")["status"], "ERROR")

            empty = bench_hotpath.audit_hotpath_function(f, "")
            self.assertEqual(empty["status"], "ERROR")

    def test_alias_import_and_class_method_and_async_def(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "app.py"
            f.write_text(
                "from kiln_config import load_yaml as ly\n"
                "class Handler:\n"
                "    async def handle(self):\n"
                "        return ly('cfg.yaml')\n",
                encoding="utf-8",
            )
            res = bench_hotpath.audit_hotpath_function(f, "Handler.handle")
            self.assertEqual(res["status"], "FAIL")
            self.assertGreaterEqual(res["added_protection_ops"], 1)


class TestV41ReviewFixes(unittest.TestCase):
    def test_log_contains_check(self):
        self.assertEqual(vl.check_log_contains("hello", "").status, "SKIP")
        self.assertEqual(vl.check_log_contains("world_size=2 ready", "world_size=2").status, "PASS")
        self.assertEqual(vl.check_log_contains("single process only", "world_size=2").status, "FAIL")

    def test_listing_rules_catch_git_and_sensitive_files(self):
        listing = [
            "/app/app.py",
            "/app/core.cpython-311-x86_64-linux-gnu.so",
            "/app/.git/config",
            "/app/.env",
            "/app/id_rsa",
        ]
        res = vl._check_listing_rules(listing, ["core.py"], [], "", is_runtime_only=False)
        by_name = {r.name: r for r in res}
        self.assertEqual(by_name["no_git_dir"].status, "FAIL")
        self.assertEqual(by_name["no_sensitive_files"].status, "FAIL")
        self.assertIn(".env", by_name["no_sensitive_files"].reason)

        # PACK_KEEP 允许保留指定文件
        res_keep = vl._check_listing_rules(
            ["/app/app.py", "/app/core.cpython-311-x86_64-linux-gnu.so", "/app/.env"],
            ["core.py"], [], ".env", is_runtime_only=False,
        )
        by_name_keep = {r.name: r for r in res_keep}
        self.assertEqual(by_name_keep["no_git_dir"].status, "PASS")
        self.assertEqual(by_name_keep["no_sensitive_files"].status, "PASS")

    def test_origin_metadata_checks_docker_history(self):
        from unittest import mock

        class _Proc:
            def __init__(self, rc, out=""):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        def _fake_run(cmd, **_kw):
            if cmd[:3] == ["docker", "image", "inspect"]:
                return _Proc(0, "clean inspect output")
            if cmd[:2] == ["docker", "history"]:
                return _Proc(0, "ADD /home/alice/secret-repo /app")
            return _Proc(1, "")

        with mock.patch.object(vl, "_run", side_effect=_fake_run):
            hit = vl._check_origin_metadata("sha256:abc", "alice/secret-repo")
            self.assertEqual(hit.status, "FAIL")
            miss = vl._check_origin_metadata("sha256:abc", "unrelated-marker")
            self.assertEqual(miss.status, "PASS")

    def test_assemble_permission_strategy(self):
        from unittest import mock
        import assemble as asm

        with mock.patch("sys.platform", "darwin"), \
             mock.patch("os.geteuid", return_value=501), \
             mock.patch("os.getegid", return_value=20), \
             mock.patch("os.getgroups", return_value=[20]):
            self.assertEqual(asm._resolve_permission_strategy(10001, 10001), "match")

        with mock.patch("sys.platform", "linux"):
            with mock.patch("os.geteuid", return_value=10001):
                self.assertEqual(asm._resolve_permission_strategy(10001, 10001), "match")
            with mock.patch("os.geteuid", return_value=0):
                self.assertEqual(asm._resolve_permission_strategy(10001, 10001), "chown_all")
            with mock.patch("os.geteuid", return_value=1000), \
                 mock.patch("os.getegid", return_value=1000), \
                 mock.patch("os.getgroups", return_value=[10001]):
                self.assertEqual(asm._resolve_permission_strategy(10001, 10001), "group_read")
            with mock.patch("os.geteuid", return_value=1000), \
                 mock.patch("os.getegid", return_value=1000), \
                 mock.patch("os.getgroups", return_value=[1000]):
                with self.assertRaises(asm.PartitionError):
                    asm._resolve_permission_strategy(10001, 10001)

    def test_wrong_key_is_valid_32_bytes_b64(self):
        import base64
        real = base64.b64encode(b"\x11" * 32).decode("ascii")
        wrong = vl._generate_wrong_key_b64(real)
        self.assertNotEqual(wrong, real)
        self.assertEqual(len(base64.b64decode(wrong)), 32)

    def test_legacy_docker_args_asdict_roundtrip(self):
        import json
        from dataclasses import asdict
        import runtime_spec as rs

        parsed = rs.parse_legacy_docker_args("--gpus device=1,0 --shm-size 2g -e FOO=bar")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(asdict(parsed), tf)
            tmp_path = tf.name
        try:
            loaded = rs.load_runtime_spec_json(tmp_path)
            self.assertEqual(loaded.backend, "nvidia")
            self.assertEqual(loaded.device_ids, ("1", "0"))
            self.assertEqual(loaded.shm_size, "2g")
            self.assertEqual(loaded.env, (("FOO", "bar"),))
        finally:
            os.unlink(tmp_path)

    def test_update_policy_rejects_bare_subdir_path(self):
        import kiln_cli as kc

        self.assertEqual(kc._parse_policy_file_spec("cfg.yaml"), ("cfg.yaml", "cfg.yaml"))
        self.assertEqual(
            kc._parse_policy_file_spec("configs/x.yaml=/tmp/x.yaml"),
            ("configs/x.yaml", "/tmp/x.yaml"),
        )
        with self.assertRaises(kc.PartitionError):
            kc._parse_policy_file_spec("configs/x.yaml")
        with self.assertRaises(kc.PartitionError):
            kc._parse_policy_file_spec("/tmp/configs/x.yaml")


if __name__ == "__main__":
    unittest.main()
