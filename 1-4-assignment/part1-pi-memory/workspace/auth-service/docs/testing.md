# 测试说明（auth-service）

## 会话测试

- 测试文件：`tests/auth/test_session.py`
- 运行命令：`uv run python -m pytest 1-4-assignment/part1-pi-memory/workspace/auth-service/tests/auth/test_session.py -q`
- 覆盖内容：会话有效期常量、15 分钟边界仍有效、超过 1 秒即过期

## 约定

- 只跑 pytest，不引入其它测试框架。
- 新增测试放在 `tests/` 下，文件名以 `test_` 开头。
