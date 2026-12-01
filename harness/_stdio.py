"""让中文输出在非 UTF-8 的 stdout/stderr 下不崩溃。

交互式 Windows 控制台本身就是 UTF-8，但输出一旦被重定向、走管道或被 agy
捕获，Python 会改用系统代码页（cp1252、GBK 等），打印中文就可能抛
UnicodeEncodeError。这里统一切到 UTF-8；用户显式设置了 PYTHONIOENCODING 时不动。
"""

from __future__ import annotations

import os
import sys


def force_utf8_stdio() -> None:
    if os.environ.get("PYTHONIOENCODING"):
        return
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding == "utf8":
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
