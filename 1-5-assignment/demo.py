#!/usr/bin/env python3
"""作业五演示入口：一条命令启动本地轨迹查看器。

    uv run python 1-5-assignment/demo.py
    uv run python 1-5-assignment/demo.py --no-open --port 8765
    uv run python 1-5-assignment/demo.py --events path/to/events.jsonl
    uv run python 1-5-assignment/demo.py --list
    uv run python 1-5-assignment/demo.py --export /tmp/trace.json
"""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from traceview.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
