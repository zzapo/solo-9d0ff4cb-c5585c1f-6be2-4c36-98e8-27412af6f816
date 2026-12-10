#!/usr/bin/env python3
"""诊断 API 启动入口 (把 src/ 加入 sys.path 后调用 fwdiag.server.main)。"""
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from fwdiag.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
