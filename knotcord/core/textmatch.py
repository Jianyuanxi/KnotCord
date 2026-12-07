"""轻量文本比对（只用标准库）：hook 进程和检索都用。"""

from __future__ import annotations

import re

_HAN3 = re.compile("[㐀-䶿一-鿿豈-﫿]{3,}")
_WORD = re.compile(r"[a-z0-9][a-z0-9._-]{2,}")


def overlap(a: str, b: str) -> bool:
    """两个标题是不是在说同一件事：有一个 3 字以上的公共汉字串，或一个 3 字符以上的公共英文/数字词。"""
    a, b = (a or "").lower(), (b or "").lower()
    if set(_WORD.findall(a)) & set(_WORD.findall(b)):
        return True
    for run in _HAN3.findall(a):
        for i in range(len(run) - 2):
            if run[i:i + 3] in b:
                return True
    return False
