# SPDX-License-Identifier: Apache-2.0
"""模拟受保护的打分/策略模块（将被编译为 .so，支持 ** 递归匹配）。"""


class ScoringPolicy:
    def __init__(self, bias: float = 0.0):
        self._bias = float(bias)

    def score(self, prompt: str) -> float:
        acc = 0.0
        for i, ch in enumerate(prompt):
            acc += (ord(ch) * 7 + i * 3) % 13
        return round((acc / (len(prompt) or 1)) + self._bias, 4)
