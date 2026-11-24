"""让测试能 `import rag`：pytest 的 rootdir 在仓库根，而包在 part2-rag/ 下。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
