# SPDX-License-Identifier: Apache-2.0
"""公开入口：仅在启动初始化阶段解析一次策略配置为普通对象，热路径无任何保护调用。"""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

# 启动前由装配步骤完成验签与一次性装配，此处标准 import 原相对路径模块。
from kiln_config import load_yaml
from scheduler.graph_runner import GraphRunner
from scheduler.batch.policy import ScoringPolicy

# ---------- 启动初始化（先于接流量，仅执行一次） ----------
_POLICY_DATA = load_yaml("configs/ascend910c.yaml")
_RUNNER = GraphRunner(buckets=tuple(_POLICY_DATA["graph_buckets"]))
_POLICY = ScoringPolicy(bias=float(_POLICY_DATA["score_bias"]))


def handle_request(prompt: str, batch_size: int = 1):
    """稳态热路径：仅访问普通对象，零解密、零文件 I/O、零密钥检查、零锁、零包装。"""
    bucket = _RUNNER.select_bucket(batch_size)
    score = _POLICY.score(prompt)
    return {"bucket": bucket, "score": score}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send(self, code, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, {"ok": True})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/infer":
            self._send(404, {"error": "not found"})
            return
        length = int(self.headers.get("content-length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send(400, {"error": "invalid json"})
            return
        prompt = str(payload.get("prompt", ""))
        batch_size = int(payload.get("batch_size", 1) or 1)
        self._send(200, handle_request(prompt, batch_size))


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
