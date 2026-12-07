"""把 pi 的一次真实运行整理成可提交的示例轨迹。

- 去掉系统提示正文（体积大、与轨迹无关）；
- 把绝对路径替换为虚构工作区路径；
- 运行敏感信息正则脱敏。

用法（仓库根目录）：
    uv run python 1-5-assignment/scripts/prepare_sample.py \
        --run <pi run 目录> --output 1-5-assignment/samples/login-orders-session
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parents[1]
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from traceview.redact import redact_value  # noqa: E402

_PATH_REPLACEMENTS = (
    # 本机课程仓库的实际布局（2026-10 那次运行）
    (re.compile(r"/Users/[^\s\"']*?/course_code/week05/5-2/demo/_smoke/"), "/workspace/project/"),
    (re.compile(r"/Users/[^/\s\"']+/Desktop/AI Agent 全栈工程师训练营/正式课内容/code/week05/5-2/demo/_smoke/"), "/workspace/"),
    (re.compile(r"/Users/[^/\s\"']+/Desktop/AI Agent 全栈工程师训练营/正式课内容/code/week05/5-1/demo/"), "/workspace/"),
    (re.compile(r"/Users/[^/\s\"']+/Desktop/AI Agent 全栈工程师训练营/正式课内容/code/week05/5-5/EvalLab/"), "/workspace/evallab/"),
    (re.compile(r"/Users/[^/\s\"']+/.pi/"), "/home/agent/.pi/"),
    # 兜底：任何遗留的本机用户目录
    (re.compile(r"/Users/[^/\s\"']+"), "/home/agent"),
)


def scrub(value):
    if isinstance(value, str):
        for pattern, replacement in _PATH_REPLACEMENTS:
            value = pattern.sub(replacement, value)
        return redact_value(value)
    if isinstance(value, list):
        return [scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True, help="包含 events.jsonl / run.json 的目录")
    parser.add_argument("--output", required=True, help="输出前缀，不含后缀")
    parser.add_argument("--title", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--description", default="")
    args = parser.parse_args()

    run_dir = Path(args.run).resolve(strict=True)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    events_path = run_dir / "events.jsonl"
    events: list[dict] = []
    kept = 0
    for line in events_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("type") == "message_update":
            # 流式增量只影响 token 级回放，时间轴与调用信息不依赖它。
            continue
        if event.get("type") == "agent_end":
            # agent_end 里的 messages 是所有消息的重复副本，体积大且不参与展示。
            event.pop("messages", None)
        message = event.get("message")
        if isinstance(message, dict) and message.get("role") == "system":
            # 系统提示占了大半文件，且与时间轴无关。
            message["content"] = ""
            message["sections"] = {}
        events.append(scrub(event))
        kept += 1

    events_out = output.with_name(output.name + ".events.jsonl")
    with events_out.open("w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")

    run_path = run_dir / "run.json"
    if run_path.is_file():
        run = json.loads(run_path.read_text(encoding="utf-8"))
        sanitized = {
            "run_id": run.get("run_id"),
            "status": run.get("status"),
            "exit_code": run.get("exit_code"),
            "error": run.get("error"),
            "config": run.get("config"),
            "latency_seconds": run.get("latency_seconds"),
            "snapshot_unchanged": run.get("snapshot_unchanged"),
            "task_success": run.get("task_success"),
            "cost": run.get("cost"),
        }
        output.with_name(output.name + ".run.json").write_text(
            json.dumps(scrub(sanitized), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    meta = {
        "title": args.title,
        "workspace": args.workspace,
        "description": args.description,
        "sample": {
            "origin": "pi 1.2.0 + deepseek/deepseek-chat 真实运行记录",
            "sanitized": "已移除系统提示正文、替换本机绝对路径并执行密钥正则脱敏",
            "events": kept,
        },
    }
    output.with_name(output.name + ".meta.json").write_text(
        json.dumps(scrub(meta), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(events_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
