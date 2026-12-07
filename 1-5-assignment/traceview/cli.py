"""命令行入口：启动查看器、导出归一化轨迹、列出样本。"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path

from . import __version__
from .loader import TraceError, TraceRegistry, load_trace_file
from .server import create_server, serve_forever

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_SAMPLES = BASE_DIR / "samples"
DEFAULT_WEB = BASE_DIR / "web"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-trace",
        description="Agent 对话轨迹可视化：读取 pi events.jsonl 或 trace/v1 JSON，本地浏览器查看。",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765，0 表示自动分配）")
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    parser.add_argument(
        "--events",
        action="append",
        default=[],
        metavar="PATH",
        help="额外的轨迹文件或目录，可重复指定（.events.jsonl / .trace.json）",
    )
    parser.add_argument("--export", metavar="PATH", help="把指定轨迹导出为归一化 trace/v1 JSON 后退出")
    parser.add_argument("--trace-id", help="配合 --export：选择样本 id")
    parser.add_argument("--list", action="store_true", help="列出样本后退出")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _register_extra(registry: TraceRegistry, paths: list[str]) -> list[str]:
    registered: list[str] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            candidates = sorted(path.glob("*.events.jsonl")) + sorted(path.glob("*.trace.json"))
        else:
            candidates = [path]
        for candidate in candidates:
            try:
                registered.append(registry.add_file(candidate))
            except (OSError, TraceError) as exc:
                print(f"[跳过] {candidate}: {exc}", file=sys.stderr)
    return registered


def _print_samples(registry: TraceRegistry) -> None:
    items = registry.list()
    if not items:
        print("样本目录为空：", DEFAULT_SAMPLES)
        return
    print(f"{'ID':34} {'轮次':>4} {'调用':>4} {'时长':>9}  标题")
    for item in items:
        stats = item.get("stats") or {}
        print(
            f"{item['id'][:34]:34} {stats.get('rounds', 0):>4} {stats.get('span_count', 0):>4} "
            f"{item['duration_ms'] / 1000:>8.2f}s  {item['title']}"
        )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    samples = DEFAULT_SAMPLES
    if not samples.is_dir():
        print(f"样本目录不存在：{samples}", file=sys.stderr)
        return 2
    registry = TraceRegistry(samples)
    _register_extra(registry, args.events)

    if args.list:
        _print_samples(registry)
        return 0

    if args.export:
        sources = registry._sources()  # noqa: SLF001 - CLI 需要判断“没有输入”这一情况
        if args.trace_id:
            try:
                trace = registry.get(args.trace_id)
            except TraceError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        elif args.events:
            source = args.events[0]
            files = sorted(Path(source).glob("*.events.jsonl")) if Path(source).is_dir() else [Path(source)]
            if not files:
                print("没有找到可导出的轨迹", file=sys.stderr)
                return 2
            trace = load_trace_file(files[0])
        elif sources:
            trace = registry.get(next(iter(sources)))
        else:
            print("没有可导出的轨迹", file=sys.stderr)
            return 2
        output = Path(args.export)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(trace.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已导出：{output}（{trace.stats.get('span_count', 0)} 次调用）")
        return 0

    try:
        server = create_server(args.host, args.port, samples_dir=samples, web_root=DEFAULT_WEB)
    except OSError as exc:
        print(f"无法监听 {args.host}:{args.port}：{exc}", file=sys.stderr)
        print("换个端口：--port 8766", file=sys.stderr)
        return 2

    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"Agent Trace Viewer {__version__}")
    print(f"样本：{len(registry.list())} 个，地址：{url}")
    print("按 Ctrl+C 停止。")
    if not args.no_open:
        webbrowser.open(url)
    try:
        serve_forever(server)
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
