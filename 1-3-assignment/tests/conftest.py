"""让 `pytest` 与 `python -m pytest` 都能导入作业模块（gate / sandbox / harness ...）。

作业要求把 `tests/` 与各模块放在同一层（项目根），本仓库把作业放在
`1-3-assignment/` 子目录，因此 `PROJECT_ROOT` 取 `tests/` 的上一级 = 作业目录。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
