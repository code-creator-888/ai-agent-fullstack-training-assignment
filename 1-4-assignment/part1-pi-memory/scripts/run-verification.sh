#!/usr/bin/env bash
# 运行题一的三个验证步骤（每一步都是一个独立的 pi 进程 = 一次全新会话）。
#
#   ./scripts/run-verification.sh            完整跑一遍（重置 → 步骤1 → 步骤2 → 项目变化 → 步骤3）
#   ./scripts/run-verification.sh reset      只把演示项目恢复成初始状态（清空记忆与迁移结果）
#   ./scripts/run-verification.sh step1      步骤1：写入
#   ./scripts/run-verification.sh step2      步骤2：全新会话读取并核对
#   ./scripts/run-verification.sh change     制造项目变化：迁移测试 + 改说明 + 跑新命令
#   ./scripts/run-verification.sh step3      步骤3：按实际结果更新旧记忆
#   ./scripts/run-verification.sh forget     删除动作的真实会话（第四条动作）
#
# 依赖真实模型（网关），密钥从仓库根 1-1-assignment/.env 读取，不写入任何文件。
set -euo pipefail

JOB="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="$(cd "$JOB/../.." && pwd)"
PROJECT="$JOB/workspace/auth-service"
TEMPLATE="$JOB/scripts/templates/auth-service"
RUNS="$JOB/runs"
PI_BIN="$JOB/node_modules/.bin/pi"
EXTENSION="$JOB/extension/project-memory.ts"

mkdir -p "$RUNS"

load_env() {
  if [[ ! -f "$REPO/1-1-assignment/.env" ]]; then
    echo "缺少 $REPO/1-1-assignment/.env：题一需要真实模型，先按 README 配好密钥" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  . "$REPO/1-1-assignment/.env"
  set +a
  # pi 读的是它自己的 provider 配置：把网关地址与密钥映射到 .pi-agent/models.json 用的变量名。
  export FUYAO_API_KEY="${FUYAO_API_KEY:-$DEEPSEEK_API_KEY}"
  export PI_CODING_AGENT_DIR="$JOB/.pi-agent"
  export PI_OFFLINE=1
}

reset_project() {
  rm -rf "$PROJECT"
  mkdir -p "$PROJECT"
  cp -R "$TEMPLATE/"* "$PROJECT/"
  echo "已重置演示项目：${PROJECT}（记忆目录 .pi/project-memory 已清空）"
}

run_pi() {
  local log="$1"
  shift
  local attempt out status
  for attempt in 1 2 3 4 5; do
    set +e
    out="$( cd "$PROJECT" && "$PI_BIN" \
        --extension "$EXTENSION" \
        --provider fuyao --model fuyao-coding \
        --no-context-files --no-session \
        --print "$*" 2>&1 )"
    status=$?
    set -e
    if [[ $status -eq 0 ]]; then
      printf '%s\n' "$out" | tee -a "$log"
      return 0
    fi
    printf '%s\n' "$out" | tee -a "$log"
    # 网关偶发 503（no_available_workers / circuit breaker）：这不是代码问题，重试即可
    if [[ $attempt -lt 5 ]] && printf '%s' "$out" | grep -qi 'no_available_workers\|circuit breaker\|timed out\|timeout\|socket hang up\|ECONNRESET'; then
      echo "[网关抽风（超时/503），第 ${attempt} 次失败，10 秒后重试]" | tee -a "$log"
      sleep 10
      continue
    fi
    return "$status"
  done
}

step1() {
  load_env
  : > "$RUNS/1-remember.log"
  echo "── 步骤1：写入（会话 A）──────────────────────────────"
  run_pi "$RUNS/1-remember.log" \
    "读取当前项目的会话测试文件和测试说明，将测试路径和运行命令保存到项目长期记忆，附上来源。返回实际保存路径。"
  echo
  node --experimental-strip-types "$JOB/scripts/memory-cli.ts" list --root "$PROJECT"
}

step2() {
  load_env
  : > "$RUNS/2-new-session-recall.log"
  echo "── 步骤2：关闭会话后，全新会话（会话 B）读取并核对 ──────"
  run_pi "$RUNS/2-new-session-recall.log" \
    "从当前项目长期记忆中查找会话测试入口，再核对当前文件是否存在。"
  echo
  node --experimental-strip-types "$JOB/scripts/memory-cli.ts" verify --root "$PROJECT"
}

change() {
  echo "── 制造项目变化：会话测试迁到 tests/auth/test_session.py ──" | tee "$RUNS/project-change.log"
  mkdir -p "$PROJECT/tests/auth"
  cp "$PROJECT/tests/test_session.py" "$PROJECT/tests/auth/test_session.py"
  rm "$PROJECT/tests/test_session.py"
  # 迁移后相对层级多了一层，sys.path 要跟着改一层：parents[1] → parents[2]
  python3 - "$PROJECT/tests/auth/test_session.py" <<'PY'
import pathlib, sys
path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
text = text.replace("parents[1]", "parents[2]")
path.write_text(text, encoding="utf-8")
PY
  cat > "$PROJECT/docs/testing.md" <<'MD'
# 测试说明（auth-service）

## 会话测试

- 测试文件：`tests/auth/test_session.py`
- 运行命令：`uv run python -m pytest 1-4-assignment/part1-pi-memory/workspace/auth-service/tests/auth/test_session.py -q`
- 覆盖内容：会话有效期常量、15 分钟边界仍有效、超过 1 秒即过期

## 约定

- 只跑 pytest，不引入其它测试框架。
- 新增测试放在 `tests/` 下，文件名以 `test_` 开头。
MD
  {
    echo "迁移后目录结构："
    ( cd "$PROJECT" && find tests docs -type f | sort )
    echo
    echo "跑新测试命令："
    ( cd "$REPO" && uv run python -m pytest 1-4-assignment/part1-pi-memory/workspace/auth-service/tests/auth/test_session.py -q )
  } 2>&1 | tee -a "$RUNS/project-change.log"
}

step3() {
  load_env
  : > "$RUNS/3-update.log"
  echo "── 步骤3：按实际结果更新旧记忆（会话 C）────────────────"
  run_pi "$RUNS/3-update.log" \
    "会话测试已经从 tests/test_session.py 迁移到 tests/auth/test_session.py，测试说明 docs/testing.md 也同步改了，新的测试命令已经跑通。先核对项目长期记忆里的旧记录与现状是否一致，再根据实际结果更新原来的长期记忆，并说明新旧版本的差异。"
  echo
  # ID 由模型写入时生成，不写死：从目录里取第一条真实 ID 再读全文
  local id
  id="$(node --experimental-strip-types "$JOB/scripts/memory-cli.ts" list --root "$PROJECT" | awk '/^- /{print $2; exit}')"
  node --experimental-strip-types "$JOB/scripts/memory-cli.ts" read "$id" --root "$PROJECT"
}

forget() {
  load_env
  : > "$RUNS/4-forget.log"
  echo "── 删除动作：先写一条临时记录（会话 D），再删掉它（会话 E）──"
  run_pi "$RUNS/4-forget.log" \
    "在项目长期记忆里写一条临时记录：类型 verification，标题「临时记录：验证删除动作」，正文写明这是本次验证留下的临时痕迹、没有长期价值，来源写 docs/testing.md。写完告诉我它的记忆 ID。"
  echo
  run_pi "$RUNS/4-forget.log" \
    "把刚才那条「临时记录：验证删除动作」从项目长期记忆里删掉，原因写「验证删除动作，已确认无保留价值」。删完再列一次目录，确认它已经不在。"
  echo
  node --experimental-strip-types "$JOB/scripts/memory-cli.ts" list --root "$PROJECT"
}

case "${1:-all}" in
  reset) reset_project ;;
  step1) step1 ;;
  step2) step2 ;;
  change) change ;;
  step3) step3 ;;
  forget) forget ;;
  all)
    reset_project
    step1
    step2
    change
    step3
    forget
    echo
    echo "全部完成：日志在 $RUNS/"
    ;;
  *)
    echo "未知子命令：$1" >&2
    exit 2
    ;;
esac
