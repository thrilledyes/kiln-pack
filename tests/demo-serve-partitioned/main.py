# SPDX-License-Identifier: Apache-2.0
"""公开入口：仅在启动初始化阶段解析一次策略配置为普通对象，热路径无任何保护调用。"""
import os
import sys

# 启动前由 assemble.py 完成验签与一次性装配，此处标准 import 原相对路径模块。
from kiln_config import load_yaml
from scheduler.graph_runner import GraphRunner
from scheduler.batch.policy import ScoringPolicy

# ---------- 启动初始化（先于接流量，仅执行一次） ----------
_POLICY_DATA = load_yaml("configs/ascend910c.yaml", root=os.environ.get("KILN_POLICY_DIR"))
_RUNNER = GraphRunner(buckets=tuple(_POLICY_DATA["graph_buckets"]))
_POLICY = ScoringPolicy(bias=float(_POLICY_DATA["score_bias"]))


def handle_request(prompt: str, batch_size: int = 1):
    """稳态热路径：仅访问普通对象，零解密、零文件 I/O、零密钥检查、零锁、零包装。"""
    bucket = _RUNNER.select_bucket(batch_size)
    score = _POLICY.score(prompt)
    return {"bucket": bucket, "score": score}


if __name__ == "__main__":
    print(handle_request("hello", 1))
    sys.exit(0)
