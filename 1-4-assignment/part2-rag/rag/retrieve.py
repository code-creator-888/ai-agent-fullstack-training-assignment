"""三路检索：向量、BM25、RRF 混合。

为什么不是"向量 + 关键词取并集"就完事：并集只决定"谁进来"，不决定"谁排前面"。
RRF 用排名而不是分数做融合（每路分数量纲本来就不可比），
score = Σ 1/(k + rank)，k 取 60 压住单路的极端排名。

为什么关键词这一路没用 llama-index 的 BM25Retriever：0.9.0 的 `from_defaults(tokenizer=...)`
收下参数后**只打一行 deprecation warning 就丢掉**（真正建索引时用的是 `token_pattern`），
中文会被当成整句一个 token，实测 5 条分数全是 0.0000、排序等同于随机。
这里自己实现 Okapi BM25，切词明确用 jieba，分数可解释也可测。
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass

from llama_index.core.schema import NodeWithScore, TextNode

from .config import RRF_K, TOP_K

BM25_K1 = 1.5  # 词频饱和参数
BM25_B = 0.75  # 文档长度归一化强度


def jieba_tokenizer(text: str) -> list[str]:
    """中文按词切：空格切词的话，中文整句会变成一个 token，等于退化成精确匹配。"""
    import jieba

    return [token for token in jieba.cut_for_search(text) if token.strip()]


def vector_hits(index, question: str, top_k: int = TOP_K) -> list[NodeWithScore]:
    return index.as_retriever(similarity_top_k=top_k).retrieve(question)


@dataclass(frozen=True)
class Bm25Index:
    """一篇一篇数出来的词频统计；节点换了就要重建，所以它只活在当前这批节点上。"""

    node_ids: list[str]
    term_freqs: list[Counter]
    lengths: list[int]
    doc_freq: Counter
    avg_length: float


def build_bm25(nodes: list[TextNode]) -> Bm25Index:
    term_freqs = [Counter(jieba_tokenizer(node.get_content())) for node in nodes]
    doc_freq: Counter = Counter()
    for freqs in term_freqs:
        doc_freq.update(freqs.keys())
    lengths = [sum(freqs.values()) for freqs in term_freqs]
    avg_length = sum(lengths) / len(lengths) if lengths else 0.0
    return Bm25Index(
        node_ids=[str(node.node_id) for node in nodes],
        term_freqs=term_freqs,
        lengths=lengths,
        doc_freq=doc_freq,
        avg_length=avg_length,
    )


def bm25_scores(index: Bm25Index, question: str) -> list[float]:
    """Okapi BM25：idf 用 log(1 + (N-df+0.5)/(df+0.5))，恒为正，不会把常见词算成负分。"""
    total = len(index.node_ids)
    scores = [0.0] * total
    for term in jieba_tokenizer(question):
        df = index.doc_freq.get(term, 0)
        if df == 0:
            continue
        idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
        for i, freqs in enumerate(index.term_freqs):
            freq = freqs.get(term, 0)
            if freq == 0:
                continue
            norm = 1 - BM25_B + BM25_B * index.lengths[i] / index.avg_length
            scores[i] += idf * freq * (BM25_K1 + 1) / (freq + BM25_K1 * norm)
    return scores


def bm25_hits(index: Bm25Index, nodes: list[TextNode], question: str, top_k: int = TOP_K) -> list[NodeWithScore]:
    """只返回分数 > 0 的：一个词都没匹配上的分块不该占 top-k 的位置冒充分结果。"""
    scores = bm25_scores(index, question)
    order = sorted(range(len(nodes)), key=lambda i: (-scores[i], index.node_ids[i]))
    return [
        NodeWithScore(node=nodes[i], score=round(scores[i], 4))
        for i in order[:top_k]
        if scores[i] > 0
    ]


def rrf_fuse(*result_lists: list[NodeWithScore], k: int = RRF_K, top_k: int = TOP_K) -> list[NodeWithScore]:
    """按 node_id 累加 1/(k+rank)，同一分块被多路同时命中的会自然上浮。"""
    scores: dict[str, float] = {}
    kept: dict[str, NodeWithScore] = {}
    for results in result_lists:
        for rank, item in enumerate(results, start=1):
            node_id = item.node.node_id
            scores[node_id] = scores.get(node_id, 0.0) + 1.0 / (k + rank)
            # 保留第一次见到的节点（同一分块内容相同，来源元数据也相同）
            kept.setdefault(node_id, item)
    ordered = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
    fused: list[NodeWithScore] = []
    for node_id, score in ordered[:top_k]:
        item = kept[node_id]
        fused.append(NodeWithScore(node=item.node, score=score))
    return fused


@dataclass
class HitRow:
    rank: int
    score: float
    node_id: str
    source: str
    section: str
    text: str

    def brief(self, max_chars: int = 90) -> str:
        text = " ".join(self.text.split())
        if len(text) > max_chars:
            text = f"{text[:max_chars]}…"
        location = f" § {self.section}" if self.section else ""
        return f"{self.rank}. [{self.score:.4f}] {self.source}{location} — {text}"


def to_rows(hits: list[NodeWithScore]) -> list[HitRow]:
    rows: list[HitRow] = []
    for rank, item in enumerate(hits, start=1):
        metadata = item.node.metadata
        rows.append(
            HitRow(
                rank=rank,
                score=float(item.score or 0.0),
                node_id=str(item.node.node_id),
                source=str(metadata.get("source") or metadata.get("doc_id") or "?"),
                section=str(metadata.get("section") or ""),
                text=item.node.get_content(),
            )
        )
    return rows


def format_rows(rows: list[HitRow]) -> str:
    if not rows:
        return "  （无命中）"
    return "\n".join(f"  {row.brief()}" for row in rows)


__all__ = [
    "Bm25Index",
    "HitRow",
    "bm25_hits",
    "bm25_scores",
    "build_bm25",
    "format_rows",
    "jieba_tokenizer",
    "rrf_fuse",
    "to_rows",
    "vector_hits",
]
