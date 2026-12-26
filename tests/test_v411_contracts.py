#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""kiln-pack v4.1.1 离线契约与发布并发回归测试（纯离线，无 Docker/GPU）。"""
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine"))
import manifest as mf
import pack_partitioned as pp
import runtime_spec as rs
import verify_lib as v


def _make_bundle(d: Path, label: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({"image_id": label}), encoding="utf-8")
    (d / "core.kpkg").write_text(label, encoding="utf-8")
    (d / "runtime.tar").write_text(label, encoding="utf-8")
    (d / ".kiln-delivery").write_text("kiln.delivery.v1\n", encoding="utf-8")
    return d


class TestCommitDeliveryContracts(unittest.TestCase):
    def test_C07_single_publisher_commits_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cand = _make_bundle(root / "cand-a", "a")
            dest = root / "delivery"
            mf.commit_delivery_dir(str(cand), str(dest), src_abs=str(root), project_root=str(root))
            self.assertEqual((dest / "core.kpkg").read_text(encoding="utf-8"), "a")
            self.assertTrue((dest / "manifest.json").is_file())
            self.assertTrue((dest / ".kiln-delivery").is_file())

    def test_P07_interrupt_keeps_live_delivery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cand_a = _make_bundle(root / "cand-a", "a")
            cand_b = _make_bundle(root / "cand-b", "b")
            dest = root / "delivery"
            mf.commit_delivery_dir(str(cand_a), str(dest), src_abs=str(root), project_root=str(root))

            orig_rename = os.rename
            calls = {"n": 0}

            def fail_second_rename(src, dst):
                calls["n"] += 1
                if str(dst) == str(dest) and calls["n"] == 2:
                    raise OSError("simulated interrupt during swap")
                return orig_rename(src, dst)

            with patch.object(os, "rename", side_effect=fail_second_rename):
                with self.assertRaises(OSError):
                    mf.commit_delivery_dir(str(cand_b), str(dest), src_abs=str(root), project_root=str(root))
            self.assertTrue((dest / "manifest.json").is_file())
            self.assertEqual((dest / "core.kpkg").read_text(encoding="utf-8"), "a")

    def test_P08_overlapping_commits_cannot_nest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cand_a = _make_bundle(root / "cand-a", "a")
            cand_b = _make_bundle(root / "cand-b", "b")
            dest = root / "delivery"
            mf.commit_delivery_dir(str(cand_a), str(dest), src_abs=str(root), project_root=str(root))

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(mf.commit_delivery_dir, str(cand_a), str(dest), str(root), str(root))
                f2 = pool.submit(mf.commit_delivery_dir, str(cand_b), str(dest), str(root), str(root))
                f1.result()
                f2.result()

            nested = list(dest.glob("*commit-*"))
            self.assertEqual(nested, [])
            self.assertIn((dest / "core.kpkg").read_text(encoding="utf-8"), ("a", "b"))
            self.assertTrue((dest / "manifest.json").is_file())


class TestV411DataAndProbeContracts(unittest.TestCase):
    def test_D02_exclude_policy_conflict_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("app.py", "core.py", "tune.yaml"):
                (Path(td) / name).write_text("pass", encoding="utf-8")
            with self.assertRaises(mf.ManifestError):
                mf.build_expected_manifest(
                    td,
                    public_globs=["app.py"],
                    protect_globs=["core.py"],
                    exclude_globs=["tune.yaml"],
                    config_globs=["tune.yaml"],
                    config_encrypt=True,
                    delivery_mode="partitioned",
                )

    def test_D04_D05_P06_runtime_spec(self):
        with self.assertRaises(rs.RuntimeSpecError):
            rs.to_docker_run_argv(rs.RuntimeSpec(
                backend="generic", mapping_mode="device",
                devices=("/dev/example0",), expected_device_count=2,
            ))
        with self.assertRaises(rs.RuntimeSpecError):
            rs.to_docker_run_argv(rs.RuntimeSpec(
                backend="nvidia", mapping_mode="device",
                device_ids=("2",), devices=("/dev/example0",),
            ))
        with self.assertRaises(rs.RuntimeSpecError):
            rs.to_docker_run_argv(rs.RuntimeSpec(
                backend="generic", device_ids=("1", "0"),
            ))

    def test_D06_D07_D08_verify_lib(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "step-1" / "previous" / "model.pt"
            p.parent.mkdir(parents=True)
            p.write_text("old", encoding="utf-8")
            self.assertNotEqual(v.validate_checkpoints(td, "step-*/model.pt").status, "PASS")

        with patch.object(v, "_run", return_value=subprocess.CompletedProcess(
            [], 0, "RUN echo https://github.com/example/wheels\nLABEL kiln.runtime.begin=1\n", ""
        )):
            self.assertEqual(v._check_origin_metadata("demo", "").status, "FAIL")

        def fake_hist(cmd, **kw):
            history = "RUN echo clean\nLABEL kiln.runtime.begin=1\nRUN echo base-owner\n"
            return subprocess.CompletedProcess(cmd, 0, history if cmd[1] == "history" else "[]", "")

        with patch.object(v, "_run", side_effect=fake_hist):
            self.assertEqual(v._check_origin_metadata("demo", "base-owner").status, "PASS")

    def test_D09_pack_sh_uses_equals_for_pip_install_args(self):
        text = (ROOT / "engine" / "pack.sh").read_text(encoding="utf-8")
        self.assertIn('--pip-install-args="$PIP_INSTALL_ARGS"', text)

    def test_D09_pack_partitioned_single_flag(self):
        pairs = [
            "expected", "src-abs", "compile-ctx", "profile-dir", "delivery-tmp",
            "evidence-out", "app-name", "version", "build-id", "built-at",
            "builder-base", "runtime-base", "cand-tag", "signing-key", "trusted-pubkey",
        ]
        argv = ["--profile", "serve", "--pip-install-args", "--no-index"]
        for key in pairs:
            argv += ["--"+key, "fixture"]
        with patch.object(pp, "build_partitioned", return_value=0) as build:
            rc = pp.main(argv)
            self.assertEqual(rc, 0)
            self.assertEqual(build.call_args.args[0].pip_install_args, "--no-index")


if __name__ == "__main__":
    unittest.main()
