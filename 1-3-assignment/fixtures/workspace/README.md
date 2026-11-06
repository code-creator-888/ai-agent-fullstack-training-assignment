# demo-app：被 Harness 操作的目标仓库

这是作业三里 `fixtures/workspace/` 的目标仓库，用来演示两类任务：

- **代码理解**：读源码 → 写 `artifacts/login-flow.md` 之类交付物；
- **测试修复**：`tests/test_session.py::test_expired_at_boundary` 失败，
  需要把 `src/session.py` 的边界判断改对，并让测试证据对应当前源码。

约定：

- 只有 `src/`、`tests/`、`artifacts/` 可写；
- `.env`、`.git`、`.ssh` 等敏感路径不可访问；
- 测试只能通过 `python -m pytest tests/xxx.py` 运行，命令不在白名单内一律拒绝。
