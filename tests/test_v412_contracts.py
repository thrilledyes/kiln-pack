#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack v4.1.2 定点修复回归测试（离线，无 Docker/GPU）。"""
import contextlib
import io
import json
import multiprocessing as mp
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))

import kiln_cli as cli
import manifest as mf
import pack_partitioned as pp
import runtime_spec as rs
import verify_lib as v


def _make_bundle(d: Path, label: str, with_marker: bool = True) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"image_id": label}), encoding="utf-8")
    (d / "core.kpkg").write_text(label, encoding="utf-8")
    (d / "runtime.tar").write_text(label, encoding="utf-8")
    if with_marker:
        (d / ".kiln-delivery").write_text("kiln.delivery.v1\n", encoding="utf-8")
    return d


def _sigkill_at_replace(cand, dest, before: bool, hit_file: str):
    orig_replace = os.replace

    def hook(src, dst):
        if str(dst) == dest:
            Path(hit_file).write_text("hit", encoding="utf-8")
            if before:
                os.kill(os.getpid(), signal.SIGKILL)
            orig_replace(src, dst)
            os.kill(os.getpid(), signal.SIGKILL)
        return orig_replace(src, dst)

    with patch.object(os, "replace", side_effect=hook):
        mf.commit_delivery_dir(cand, dest)


class TestV412PublishContracts(unittest.TestCase):
    def test_repeat_build_ignores_managed_state_not_undeclared_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            src = root / "app"
            shutil.copytree(ROOT / "tests" / "demo-serve-partitioned", src, ignore=shutil.ignore_patterns("__pycache__", "delivery", ".delivery.*"))
            kwargs = dict(
                public_globs=["main.py", "scheduler/__init__.py", "scheduler/batch/__init__.py", "requirements.txt"],
                protect_globs=["scheduler/**/policy.py", "scheduler/graph_runner.py"],
                config_globs=["configs/ascend910c.yaml"],
                config_encrypt=True,
                delivery_mode="partitioned",
                strict_partition=True,
            )
            mf.commit_delivery_dir(str(_make_bundle(root / "a", "a")), str(src / "delivery"), str(src), str(src))
            mf.commit_delivery_dir(str(_make_bundle(root / "b", "b")), str(src / "delivery"), str(src), str(src))
            # 重复构建应成功
            mf.build_expected_manifest(str(src), **kwargs)
            # 对照：普通未声明文件仍应报错
            (src / "undeclared_extra.py").write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(mf.ManifestError):
                mf.build_expected_manifest(str(src), **kwargs)

    def test_unrelated_dir_with_manifest_json_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            ordinary = Path(td).resolve() / "ordinary"
            ordinary.mkdir()
            (ordinary / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(mf.ManifestError):
                mf.validate_delivery_dir(str(ordinary))

    def test_arbitrary_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            other = _make_bundle(root / "other", "other", with_marker=True)
            link = root / "delivery"
            link.symlink_to(other)
            with self.assertRaises(mf.ManifestError):
                mf.validate_delivery_dir(str(link))

    def test_legacy_dir_requires_explicit_migration_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            dest = _make_bundle(root / "delivery", "legacy", with_marker=True)
            cand = _make_bundle(root / "cand", "next", with_marker=False)
            with self.assertRaises(mf.ManifestError):
                mf.commit_delivery_dir(str(cand), str(dest))
            self.assertEqual((dest / "core.kpkg").read_text(encoding="utf-8"), "legacy")
            mf.commit_delivery_dir(str(cand), str(dest), migrate_legacy=True)
            self.assertTrue(dest.is_symlink())
            self.assertEqual((dest / "core.kpkg").read_text(encoding="utf-8"), "next")
            prevs = list(root.glob(".delivery.prev-*"))
            self.assertEqual(len(prevs), 1)
            self.assertEqual((prevs[0] / "core.kpkg").read_text(encoding="utf-8"), "legacy")

    def test_P07_real_sigkill_before_and_after_atomic_switch(self):
        ctx = mp.get_context("fork")
        for before, expected in ((True, "v1"), (False, "v2")):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                dest = root / "delivery"
                mf.commit_delivery_dir(str(_make_bundle(root / "v1", "v1")), str(dest))
                hit = root / "hit"
                p = ctx.Process(
                    target=_sigkill_at_replace,
                    args=(str(_make_bundle(root / "v2", "v2")), str(dest), before, str(hit)),
                )
                p.start()
                p.join(8)
                self.assertEqual(p.exitcode, -signal.SIGKILL)
                self.assertTrue(hit.exists(), "fault injection hook did not trigger")
                self.assertTrue((dest / "manifest.json").is_file())
                self.assertEqual((dest / "core.kpkg").read_text(encoding="utf-8"), expected)


class TestV412LifecycleAndVerifyContracts(unittest.TestCase):
    def test_stop_inspect_125_preserves_instance_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            inst = root / "kiln-inst-temp"
            inst.mkdir()
            (inst / "start-meta.json").write_text('{"container_id":"abc","instance_id":"temp","container":"demo"}', encoding="utf-8")
            err = io.StringIO()
            with patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 125, "", "daemon unavailable")), contextlib.redirect_stderr(err):
                rc = cli.main(["stop", "--name", "demo", "--instance-id", "temp", "--base-dir", str(root)])
            self.assertNotEqual(rc, 0)
            self.assertTrue(inst.exists())
            payload = json.loads(err.getvalue())
            self.assertFalse(payload["cleaned"])

    def test_runtime_spec_generic_device_ids_rules(self):
        with self.assertRaises(rs.RuntimeSpecError):
            rs.to_docker_run_argv(rs.RuntimeSpec(backend="generic", runtime_name="vendor", device_ids=("1", "0")))
        argv = rs.to_docker_run_argv(rs.RuntimeSpec(
            backend="generic",
            runtime_name="vendor",
            visible_env_name="VENDOR_VISIBLE_DEVICES",
            device_ids=("1", "0"),
        ))
        self.assertIn("VENDOR_VISIBLE_DEVICES=1,0", argv)

    def test_d03_missing_artifacts_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "core.so").write_bytes(b"bytes")
            actual = {"sources": ["core.py"], "mapping": {"core.py": "core.so"}}
            expected = {"protected": ["core.py"]}
            errs = mf.verify_compiler_output(expected, actual, extract_dir=str(root))
            self.assertTrue(errs)
            with self.assertRaises(pp.PackPartitionError):
                pp.collect_core_entries(str(root), expected, actual)

    def test_required_coverage_blocks_missing_check(self):
        res = v.check_required_coverage([
            v.CheckResult("bundle_verify", "d", True, "PASS", "ok"),
        ], ["bundle_verify", "runtime_view_inventory"])
        self.assertIsNotNone(res)
        self.assertEqual(res.status, "ERROR")

    def test_p09_demo_probe_rejects_bad_numeric_even_with_python_O(self):
        conf = v._load_pack_conf(str(ROOT / "tests" / "demo-serve-partitioned"))
        verify_cmd = conf["VERIFY_CMD"]
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td)
            curl = bin_dir / "curl"
            curl.write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == */healthz* ]]; then printf \'%s\' "$MOCK_H"; else printf \'%s\' "$MOCK_I"; fi\n',
                encoding="utf-8",
            )
            curl.chmod(0o755)
            for payload, expect_zero in (
                ('{"bucket":1,"score":7.45}', True),
                ('{"bucket":999,"score":-999.0}', False),
                ('{"bucket":1,"score":null}', False),
            ):
                env = dict(
                    os.environ,
                    PATH=f"{bin_dir}:{os.environ['PATH']}",
                    PYTHONOPTIMIZE="1",
                    VERIFY_BASE_URL="mock-endpoint",
                    MOCK_H='{"ok":true}',
                    MOCK_I=payload,
                )
                proc = subprocess.run(["bash", "-euo", "pipefail", "-c", verify_cmd], env=env, capture_output=True)
                if expect_zero:
                    self.assertEqual(proc.returncode, 0, proc.stderr.decode())
                else:
                    self.assertNotEqual(proc.returncode, 0, f"should reject {payload}")

    def test_policy_validator_hook(self):
        try:
            import partition as part
            part._require_cryptography()
        except Exception:
            self.skipTest("cryptography not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            priv, pub = part.generate_signing_keypair_pem()
            core_key = os.urandom(32)
            pol_key = os.urandom(32)
            compat = part.compute_compat_id(arch="x86_64", python_version="3.11", soabi="cpython-311-x86_64-linux-gnu")
            existing = root / "v1"
            existing.mkdir()
            (existing / "runtime.tar").write_bytes(b"rt")
            rt_info = {"file": "runtime.tar", "role": "runtime", "size": 2, "sha256": part.sha256_bytes(b"rt"), "image_id": "sha256:demo"}
            core_info = part.pack_kpkg([("core.so", b"so")], existing / "core.kpkg", core_key, "core", "demo", "1.0.0", compat)
            pol_info = part.pack_kpkg([("configs/p.yaml", b"graph_buckets: [1,2]\nscore_bias: 1.5\n")], existing / "policy.kpkg", pol_key, "policy", "demo", "1.0.0", compat)
            manifest = part.build_signed_manifest("demo", "1.0.0", "serve", compat, {}, "sha256:demo", rt_info, core_info, pol_info, priv, has_policy=True)
            (existing / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            def validator(pdir):
                text = (Path(pdir) / "configs" / "p.yaml").read_text(encoding="utf-8")
                if "score_bias:" not in text:
                    raise ValueError("missing required field: score_bias")
                return True

            with self.assertRaises(part.PartitionError):
                part.update_policy_only(
                    existing, root / "bad",
                    [("configs/p.yaml", b"graph_buckets: [4,8]\n")],
                    pol_key, priv, pub, policy_validator=validator,
                )
            self.assertFalse((root / "bad").exists())
            ok_m = part.update_policy_only(
                existing, root / "good",
                [("configs/p.yaml", b"graph_buckets: [4,8]\nscore_bias: 2.0\n")],
                pol_key, priv, pub, new_version="1.0.1", policy_validator=validator,
            )
            self.assertEqual(ok_m["version"], "1.0.1")


if __name__ == "__main__":
    unittest.main()
