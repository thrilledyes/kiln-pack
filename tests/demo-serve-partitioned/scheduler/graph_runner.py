# SPDX-License-Identifier: Apache-2.0
"""模拟受保护的图调度器模块（将被编译为 .so）。"""


class GraphRunner:
    def __init__(self, buckets=(1, 2, 4, 8)):
        self._buckets = tuple(sorted(buckets))

    def select_bucket(self, batch_size: int) -> int:
        for b in self._buckets:
            if batch_size <= b:
                return b
        return self._buckets[-1]
