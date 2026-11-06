"""让 `pytest` 与 `python -m pytest` 都能导入作业模块 `tool_governance_demo`。

官方原件假定 `tests/` 与 `tool_governance_demo.py` 同级（项目根），本仓库把作业放在
`1-2-assignment/` 子目录，因此 `PROJECT_ROOT` 取 `tests/` 的上一级 = 作业目录。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
