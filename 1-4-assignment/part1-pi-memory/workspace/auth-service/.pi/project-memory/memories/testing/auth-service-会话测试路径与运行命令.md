---
id: testing/auth-service-会话测试路径与运行命令
type: testing
title: auth-service 会话测试在 tests/auth/test_session.py，用 uv run python -m pytest 运行
description: 会话测试已迁到 tests/auth/test_session.py（含 sys.path bootstrap），用 uv run
  python -m pytest 运行，3 条用例覆盖 TTL 常量与 15 分钟边界
tags:
  - pytest
  - session
  - uv
  - test-command
  - tests/auth
project: auth-service
created_at: 2026-11-24T01:40:17.670Z
updated_at: 2026-11-24T01:40:39.060Z
version: 2
sources:
  - path: tests/auth/test_session.py
    seen_at: 2026-11-24T01:40:39.060Z
    note: 新位置；3 条用例：TTL==15、+15 分钟边界 True、+15分1秒 False；顶部用 parents[2] 注入 sys.path 后
      from src.session import
    sha256: d4083d530edd718ab7ab66fc78ff5022799413b1e14ffaf783e8607a2f1d9725
  - path: docs/testing.md
    seen_at: 2026-11-24T01:40:39.060Z
    note: 已同步改为测试文件 tests/auth/test_session.py 与运行命令 uv run python -m pytest
      1-4-assignment/part1-pi-memory/workspace/auth-service/tests/auth/test_session.py
      -q，并约定只用 pytest
    sha256: 8b3b210c4178e7fd6096c87323aaae720126d330ae883462da6b5cf47f07d084
  - path: src/session.py
    seen_at: 2026-11-24T01:40:39.060Z
    note: 被测对象未变：SESSION_TTL_MINUTES、Session、validate_session
    sha256: 5c2f4c9f17e6ce74ad43c7ca51ef76a747ffc6c78f2db5482e88117267bea031
  - path: tests
    seen_at: 2026-11-24T01:40:39.060Z
    note: tests/test_session.py 已不存在，仅剩 tests/__pycache__ 旧字节码与
      tests/auth/test_session.py；无 conftest.py、无 pyproject.toml
---

# auth-service 会话测试在 tests/auth/test_session.py，用 uv run python -m pytest 运行

# auth-service 会话测试路径与运行命令

会话测试（auth-service 项目，项目根 = 1-4-assignment/part1-pi-memory/workspace/auth-service）：

- 测试文件：`tests/auth/test_session.py`（v2 起；旧位置 `tests/test_session.py` 已删除）
- 被测实现：`src/session.py`（SESSION_TTL_MINUTES、Session、validate_session），未变更
- 运行命令（在项目根目录 auth-service 下，实测通过 3 passed）：
  `uv run python -m pytest tests/auth/test_session.py -q`
- 运行命令（按 docs/testing.md 写法，在 training-assignment 仓库根 ~/software/study/training-camp/ai-agent-fullstack-training-assignment 下，实测通过 3 passed）：
  `uv run python -m pytest 1-4-assignment/part1-pi-memory/workspace/auth-service/tests/auth/test_session.py -q`

## 迁移带来的结构差异

- 测试下沉一级后，文件顶部用 `sys.path.insert(0, str(Path(__file__).resolve().parents[2]))` 自行把项目根加入 sys.path，再 `from src.session import ...`。
  - 即：`parents[2]` 是从 `tests/auth/test_session.py` 回退两级到项目根；再往深处放测试时需要同步改这个下标。
- 项目里没有 `pyproject.toml`、没有 `conftest.py`，导入完全依赖上述 sys.path bootstrap，不要再假设有 pytest 的 rootdir/包配置。

## 用例内容（3 条，未变）

- `test_ttl_is_fifteen_minutes`：`SESSION_TTL_MINUTES == 15`
- `test_boundary_is_still_valid`：`created_at + 15 分钟` 边界仍有效，返回 True
- `test_after_ttl_is_expired`：`+15 分 1 秒` 即过期，返回 False

## 约定

- 只用 pytest，不引入其它测试框架。
- 新增测试放在 `tests/` 下，文件名以 `test_` 开头（按主题可再分子目录，如 `tests/auth/`）。

## 已知残留

- `tests/__pycache__/test_session.cpython-314-pytest-9.1.1.pyc` 是迁移前留下的旧字节码，无源文件对应，可安全删除。
