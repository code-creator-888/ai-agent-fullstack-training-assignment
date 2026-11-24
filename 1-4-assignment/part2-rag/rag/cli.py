"""第二题的命令行入口。

    python -m rag.cli build                        建两路索引并保存
    python -m rag.cli query "登录会话的有效期是多少分钟？"   三路对比 + 真实模型带引用回答
    python -m rag.cli chunks --doc docs/session-rules.md   看当前索引里这篇文档剩哪些分块
    python -m rag.cli set-expiry 20                改资料里的登录有效期，并增量更新两路索引
    python -m rag.cli set-expiry 30 --from 20      改回去（恢复原始语料）
    python -m rag.cli update --doc docs/session-rules.md   只对指定文档重跑分块与入库
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

from .config import CORPUS, DEFAULT_QUESTION, STORAGE, TOP_K
from .index import build, document_chunk_map, load, update_documents
from .ingest import doc_id_of, iter_doc_paths
from .retrieve import bm25_hits, build_bm25, format_rows, rrf_fuse, to_rows, vector_hits

OLD_MINUTES = 30


def _rule(title: str) -> None:
    print(f"\n{'=' * 8} {title} {'=' * 8}")


def cmd_build(args: argparse.Namespace) -> int:
    _rule("建索引")
    report = build(corpus=args.corpus, storage=args.storage)
    print(f"语料目录：{args.corpus}")
    print(f"文档数：{report.doc_count}　分块数：{report.node_count}　耗时：{report.elapsed_s}s")
    print("每篇文档的分块数：")
    for doc_id, count in sorted(report.per_doc.items()):
        print(f"  - {doc_id}: {count}")
    print(f"\n索引已保存：{report.storage}")
    print("  向量索引：storage/vector/（向量 + 文本 + 元数据）")
    print("  分块清单：storage/chunks.jsonl（BM25 用同一份节点重建）")
    print("\n一条带来源的分块样例：")
    print(f"  id：{report.sample['id']}")
    print(f"  来源：{report.sample['source']} § {report.sample['section']}")
    print(f"  正文：{report.sample['text']}")
    return 0


def cmd_chunks(args: argparse.Namespace) -> int:
    mapping = document_chunk_map(args.storage)
    _rule("当前索引里的分块")
    for doc_id, ids in sorted(mapping.items()):
        if args.doc and doc_id != args.doc:
            continue
        print(f"{doc_id}：{len(ids)} 块")
        for node_id in ids:
            print(f"  - {node_id}")
    return 0


def cmd_query(args: argparse.Namespace) -> int:
    loaded = load(storage=args.storage)
    question = args.question
    _rule(f"查询：{question}")
    # 每一路只算一次：同一份检索结果既用于展示，也用于融合
    vec_hits = vector_hits(loaded.index, question, args.top_k)
    kw_hits = bm25_hits(build_bm25(loaded.nodes), loaded.nodes, question, args.top_k)
    vector_rows = to_rows(vec_hits)
    bm25_rows = to_rows(kw_hits)
    fused_rows = to_rows(rrf_fuse(vec_hits, kw_hits, top_k=args.top_k))

    print(f"索引里的分块总数：{len(loaded.nodes)}")
    print("\n【向量检索 top-k】")
    print(format_rows(vector_rows))
    print("\n【BM25 检索 top-k】")
    print(format_rows(bm25_rows))
    print("\n【RRF 混合检索 top-k】")
    print(format_rows(fused_rows))

    if args.no_answer:
        return 0
    from .answer import ask, citation_report

    _rule("交给真实模型生成带引用的回答")
    started = time.perf_counter()
    try:
        result = ask(question, fused_rows)
    except Exception as error:  # 网关失败要如实报出来，不能伪造一个答案
        print(f"模型调用失败：{type(error).__name__}: {error}")
        return 1
    print(
        f"模型：{result.model}　耗时：{result.elapsed_s}s（含网络）　"
        f"尝试：{result.attempts} 次　证据条数：{result.evidence_count}"
    )
    print("\n" + result.text)
    if result.truncated:
        print("\n！finish_reason=length：回答被 max_tokens 截断，不能当成完整答案")
    print("\n" + citation_report(result, fused_rows))
    print(f"\n查询总耗时：{round(time.perf_counter() - started, 2)}s")
    return 0


def _rewrite_corpus(minutes: int, old_minutes: int = OLD_MINUTES, corpus: Path | None = None) -> dict[str, int]:
    """把语料里的登录有效期从 old 改成 minutes；返回每篇文档改了几处。

    同时改文案（"30 分钟"）和代码常量（"30 * 60"）——只改其中一处，
    文档与代码就会互相矛盾，而这一题要验证的正是"资料改了、索引跟着改"。

    不能用 `str.replace`：表里还有"120 分钟"（匿名浏览会话），
    裸替换会把数字里的"30 分钟"也一并改掉（实测把 120 改成了 130）。这里用负向前目排除前面是数字的情况。

    corpus 必须由调用方传：传了 --corpus 却仍去改默认语料目录，就是"签名有参数、值没生效"。
    """
    base = corpus or CORPUS
    patterns = [
        (re.compile(rf"(?<!\d){old_minutes} 分钟"), f"{minutes} 分钟"),
        (re.compile(rf"(?<![\d.]){old_minutes} \* 60"), f"{minutes} * 60"),
    ]
    changed: dict[str, int] = {}
    for path in iter_doc_paths(base):
        text = path.read_text(encoding="utf-8")
        original = text
        hits = 0
        for pattern, replacement in patterns:
            original, count = pattern.subn(replacement, original)
            hits += count
        if original != text:
            path.write_text(original, encoding="utf-8")
            changed[doc_id_of(path, base)] = hits
    return changed


def cmd_set_expiry(args: argparse.Namespace) -> int:
    _rule(f"改资料：登录会话有效期 {args.old} → {args.minutes} 分钟")
    changed = _rewrite_corpus(args.minutes, args.old, args.corpus)
    if not changed:
        print(f"语料 {args.corpus} 里已经没有 {args.old} 分钟的写法，什么都没改")
        return 1
    for doc_id, count in sorted(changed.items()):
        print(f"  改动 {doc_id}：{count} 处")
    report = update_documents(list(changed), corpus=args.corpus, storage=args.storage)
    _rule("增量更新结果")
    print(f"重建文档：{', '.join(report.reingested)}")
    print(f"删除旧分块：{report.removed_nodes}　写入新分块：{report.added_nodes}　当前总块数：{report.node_count}")
    print(f"耗时：{report.elapsed_s}s")
    mapping = document_chunk_map(args.storage)
    for doc_id in report.reingested:
        print(f"{doc_id} 现在的分块：{mapping.get(doc_id, [])}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    report = update_documents(args.doc, corpus=args.corpus, storage=args.storage)
    _rule("增量更新结果")
    print(f"重建文档：{', '.join(report.reingested)}")
    print(f"删除旧分块：{report.removed_nodes}　写入新分块：{report.added_nodes}　当前总块数：{report.node_count}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="登录资料混合检索 RAG")
    parser.add_argument("--storage", default=str(STORAGE), help="索引存储目录")
    parser.add_argument("--corpus", default=str(CORPUS), help="语料目录")
    sub = parser.add_subparsers(dest="command", required=True)

    build_parser = sub.add_parser("build", help="建向量与 BM25 两路索引")
    build_parser.set_defaults(func=cmd_build)

    query_parser = sub.add_parser("query", help="三路检索对比 + 真实模型回答")
    query_parser.add_argument("question", nargs="?", default=DEFAULT_QUESTION)
    query_parser.add_argument("--top-k", type=int, default=TOP_K)
    query_parser.add_argument("--no-answer", action="store_true", help="只做检索对比，不调模型")
    query_parser.set_defaults(func=cmd_query)

    chunks_parser = sub.add_parser("chunks", help="查看当前索引里的分块")
    chunks_parser.add_argument("--doc", default=None)
    chunks_parser.set_defaults(func=cmd_chunks)

    expiry_parser = sub.add_parser("set-expiry", help="改资料里的登录有效期并增量更新索引")
    expiry_parser.add_argument("minutes", type=int)
    expiry_parser.add_argument("--from", dest="old", type=int, default=OLD_MINUTES, help="改之前的分钟数")
    expiry_parser.set_defaults(func=cmd_set_expiry)

    update_parser = sub.add_parser("update", help="对指定文档重跑分块与入库")
    update_parser.add_argument("--doc", action="append", required=True)
    update_parser.set_defaults(func=cmd_update)

    args = parser.parse_args(argv)
    # Path 化，保证 --storage/--corpus 相对路径也能用
    args.storage = Path(args.storage)
    args.corpus = Path(args.corpus)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
