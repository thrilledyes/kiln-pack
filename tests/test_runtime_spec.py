# SPDX-License-Identifier: Apache-2.0
"""runtime_spec.py 单元测试（纯标准库，无硬件/Docker 依赖）。"""
import json
import os
import sys
import tempfile
import unittest

ENGINE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "engine"))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

from runtime_spec import (  # noqa: E402
    BACKEND_DEFS,
    MountSpec,
    RuntimeSpec,
    RuntimeSpecError,
    diff_runtime_specs,
    load_runtime_spec_json,
    parse_device_ids,
    parse_legacy_docker_args,
    to_docker_run_argv,
    validate_runtime_spec,
)


class TestRuntimeSpec(unittest.TestCase):
    def test_supported_backends_present(self):
        expected = {"cpu", "nvidia", "ascend", "kunlun", "mthreads", "metax", "generic"}
        self.assertTrue(expected.issubset(set(BACKEND_DEFS.keys())))

    def test_parse_device_ids_preserves_order_and_rejects_bad_input(self):
        self.assertEqual(parse_device_ids("2,3"), ("2", "3"))
        self.assertEqual(parse_device_ids(["3", "0", "2"]), ("3", "0", "2"))
        self.assertEqual(parse_device_ids(""), ())
        with self.assertRaises(RuntimeSpecError):
            parse_device_ids("0,0")
        with self.assertRaises(RuntimeSpecError):
            parse_device_ids("0;rm -rf /")

    def test_nvidia_csv_single_argv_and_env_redaction(self):
        spec = RuntimeSpec(
            backend="nvidia",
            device_ids=("2", "3"),
            env=(("KILN_CORE_KEY", "supersecret"),),
        )
        validate_runtime_spec(spec)
        argv = to_docker_run_argv(spec, redact_env=True)
        # NVIDIA --gpus 必须是单个参数 'device=2,3'，不能被拆开
        self.assertIn("--gpus", argv)
        idx = argv.index("--gpus")
        self.assertEqual(argv[idx + 1], "device=2,3")
        joined = " ".join(argv)
        self.assertNotIn("supersecret", joined)
        self.assertIn("KILN_CORE_KEY=<REDACTED>", argv)

    def test_cpu_rejects_device_ids(self):
        spec = RuntimeSpec(backend="cpu", device_ids=("0",))
        with self.assertRaises(RuntimeSpecError):
            validate_runtime_spec(spec)

    def test_non_nvidia_backends_emit_visible_devices_or_custom_args(self):
        for backend in ("ascend", "kunlun", "mthreads", "metax"):
            spec = RuntimeSpec(backend=backend, device_ids=("1", "0"))
            validate_runtime_spec(spec)
            argv = to_docker_run_argv(spec, redact_env=True)
            self.assertTrue(len(argv) > 0)

    def test_legacy_docker_args_parsing(self):
        spec = parse_legacy_docker_args("--gpus device=1,2 --shm-size=8g")
        self.assertEqual(spec.backend, "nvidia")
        self.assertEqual(spec.device_ids, ("1", "2"))
        self.assertEqual(spec.shm_size, "8g")
        # 危险参数与未授权 --ipc=host 应拒绝
        with self.assertRaises(RuntimeSpecError):
            parse_legacy_docker_args("--privileged")
        with self.assertRaises(RuntimeSpecError):
            parse_legacy_docker_args("--ipc=host")

    def test_load_json_and_diff(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "spec.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"backend": "nvidia", "device_ids": ["0", "1"]}, f)
            s1 = load_runtime_spec_json(p)
            s2 = RuntimeSpec(backend="nvidia", device_ids=("0", "2"))
            diff = diff_runtime_specs(s1, s2)
            self.assertTrue(diff)

    def test_mount_spec_format(self):
        self.assertEqual(MountSpec("/data", "/mnt/data", True).to_docker_arg(), "/data:/mnt/data:ro")


if __name__ == "__main__":
    unittest.main()
