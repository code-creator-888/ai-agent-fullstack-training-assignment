"""`fixtures/workspace` 是**被测素材**，不是本作业的测试用例。

里面的 `tests/test_session.py` 是一个"跑不过的测试"（修复前的目标仓库），
被 pytest 直接收集时会在 import 阶段就失败（它依赖仓库根的 `src`）。
真正的用例都在 `tests/` 下，用 `make_workspace()` 把 fixtures 复制到临时目录再跑。
"""

collect_ignore_glob = ["fixtures/*"]
