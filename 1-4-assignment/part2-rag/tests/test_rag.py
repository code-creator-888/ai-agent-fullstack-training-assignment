"""第二题的离线测试：不联网、不下载模型，用固定语料 + 哈希向量。

真实链路（BGE 向量 + 网关模型）由 runs/ 下的实测日志证明，这里只钉住逻辑：
分块怎么做、BM25 分数怎么算、RRF 怎么融合、增量更新有没有真的删掉旧分块。
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest
from llama_index.core.embeddings import BaseEmbedding

from rag import cli, config
from rag.answer import citation_report, evidence_block, _retryable
from rag.index import build, chunks_path, document_chunk_map, load, load_chunks, update_documents, vector_dir
from rag.ingest import (
    build_nodes,
    html_to_markdown,
    load_documents,
    split_document,
    split_frontmatter,
)
from rag.retrieve import bm25_hits, bm25_scores, build_bm25, jieba_tokenizer, rrf_fuse
from rag.answer import AnswerResult
from rag.retrieve import HitRow, to_rows


# --------------------------------------------------------------------------- 工具

DOC_MD = """---
service: login_demo
updated: 2026-10-01
---

# 登录会话有效期规则

## 有效期长度

- 管理后台的登录会话有效期为 30 分钟。

## 到期边界

- `now == expires_at` 属于已过期。
"""

HTML = """<html><head><title>发布说明</title></head><body>
<h1>发布说明</h1>
<p>会话有效期维持 30 分钟不变。</p>
<ul><li>修复到期判定</li></ul>
</body></html>"""

CSV = "服务,会话类型,有效期\nlogin_demo,登录会话,30 分钟\npay_gateway,支付会话,5 分钟\n"


class HashEmbedding(BaseEmbedding):
    """确定性向量：把词哈希到固定维度。不需要网络，也能让"词重叠"变成"向量接近"。"""

    dim: int = 64

    def _vec(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for token in jieba_tokenizer(text):
            digest = hashlib.md5(token.encode("utf-8")).hexdigest()
            vector[int(digest, 16) % self.dim] += 1.0
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]

    def _get_query_embedding(self, query: str) -> list[float]:
        return self._vec(query)

    async def _aget_query_embedding(self, query: str) -> list[float]:
        return self._vec(query)

    def _get_text_embedding(self, text: str) -> list[float]:
        return self._vec(text)


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "corpus"
    (root / "docs").mkdir(parents=True)
    (root / "web").mkdir()
    (root / "tables").mkdir()
    (root / "docs" / "session-rules.md").write_text(DOC_MD, encoding="utf-8")
    (root / "web" / "release-notes.html").write_text(HTML, encoding="utf-8")
    (root / "tables" / "session-matrix.csv").write_text(CSV, encoding="utf-8")
    return root


@pytest.fixture()
def embed() -> HashEmbedding:
    return HashEmbedding()


# --------------------------------------------------------------------- 分块与解析


def test_frontmatter_is_not_part_of_chunk_text() -> None:
    fields, body = split_frontmatter(DOC_MD)
    assert fields["updated"] == "2026-10-01"
    assert not body.startswith("---")
    assert body.startswith("# 登录会话有效期规则")


def test_chunk_metadata_carries_source_and_updated(corpus: Path) -> None:
    doc = next(item for item in load_documents(corpus) if item.doc_id == "docs/session-rules.md")
    nodes = split_document(doc)
    assert nodes, "至少应切出一块"
    for node in nodes:
        assert "service: login_demo" not in node.get_content()
        assert node.metadata["source"] == "docs/session-rules.md"
        assert node.metadata["updated"] == "2026-10-01"
        assert node.node_id.startswith("docs/session-rules.md#chunk-")


def test_heading_only_section_is_dropped(tmp_path: Path) -> None:
    """只有标题没有正文的块检索不到任何东西，不该占 top-k。"""
    path = tmp_path / "empty.md"
    path.write_text("# 只有标题\n\n## 也是空的\n\n## 有正文\n\n- 这里才有内容。\n", encoding="utf-8")
    doc = load_documents(tmp_path)[0]
    nodes = split_document(doc)
    assert len(nodes) == 1
    assert "这里才有内容" in nodes[0].get_content()


def test_html_is_converted_to_plain_structure() -> None:
    text = html_to_markdown(HTML)
    assert "<li>" not in text and "<p>" not in text
    assert "# 发布说明" in text
    assert "- 修复到期判定" in text


def test_html_chunks_have_no_tags(corpus: Path) -> None:
    nodes = build_nodes(corpus=corpus)
    html_nodes = [node for node in nodes if str(node.metadata["source"]).endswith(".html")]
    assert html_nodes
    for node in html_nodes:
        assert "<" not in node.get_content()


def test_csv_chunks_keep_header(corpus: Path) -> None:
    nodes = [node for node in build_nodes(corpus=corpus) if node.metadata["suffix"] == ".csv"]
    assert nodes
    for node in nodes:
        assert node.get_content().splitlines()[0] == "服务,会话类型,有效期"


def test_node_ids_are_stable_across_rebuilds(corpus: Path) -> None:
    first = [node.node_id for node in build_nodes(corpus=corpus)]
    second = [node.node_id for node in build_nodes(corpus=corpus)]
    assert first == second
    assert len(first) == len(set(first))


# -------------------------------------------------------------------------- BM25


def test_jieba_tokenizer_splits_chinese() -> None:
    tokens = jieba_tokenizer("登录会话有效期")
    assert "登录" in tokens and "会话" in tokens


def test_bm25_scores_match_only_the_matching_doc() -> None:
    docs = [
        _node("a", "管理后台的登录会话有效期为 30 分钟。"),
        _node("b", "支付会话有效期为 5 分钟，与登录无关。"),
    ]
    index = build_bm25(docs)
    scores = bm25_scores(index, "登录会话有效期")
    assert scores[0] > scores[1] > 0


def test_bm25_hits_drop_zero_scores() -> None:
    docs = [_node("a", "登录会话 30 分钟。"), _node("b", "完全无关的一句话。")]
    hits = bm25_hits(build_bm25(docs), docs, "登录会话", top_k=5)
    assert [hit.node.node_id for hit in hits] == ["a"]


def test_bm25_prefers_exact_number_over_longer_number() -> None:
    """"20 分钟" 不该和 "120 分钟" 等分：多了个数字前缀就是另一个值。"""
    docs = [_node("120", "匿名浏览会话 120 分钟。"), _node("20", "登录会话 20 分钟。")]
    hits = bm25_hits(build_bm25(docs), docs, "20 分钟", top_k=5)
    assert hits[0].node.node_id == "20"


# --------------------------------------------------------------------------- RRF


def test_rrf_rewards_documents_found_by_both_paths() -> None:
    both = _node("both", "两路都命中")
    only_vector = _node("vec", "只有向量命中")
    from llama_index.core.schema import NodeWithScore

    fused = rrf_fuse(
        [NodeWithScore(node=only_vector, score=0.9), NodeWithScore(node=both, score=0.8)],
        [NodeWithScore(node=both, score=12.0)],
        top_k=2,
    )
    assert fused[0].node.node_id == "both"
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61)
    assert fused[1].score == pytest.approx(1 / 61)


# ------------------------------------------------------------------------- 索引


def test_build_persists_vector_store_and_chunk_manifest(corpus: Path, tmp_path: Path, embed) -> None:
    storage = tmp_path / "storage"
    report = build(corpus=corpus, storage=storage, embed_model=embed)
    assert vector_dir(storage).is_dir()
    assert chunks_path(storage).is_file()
    lines = [line for line in chunks_path(storage).read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == report.node_count
    assert report.sample["source"] and report.sample["text"]


def test_vector_and_bm25_paths_see_identical_metadata(corpus: Path, tmp_path: Path, embed) -> None:
    """两路必须吃同一批节点：chunks.jsonl 少存一个字段，BM25 那路的元数据就悄悄漂了。"""
    storage = tmp_path / "storage"
    build(corpus=corpus, storage=storage, embed_model=embed)
    loaded = load(storage=storage, embed_model=embed)
    from_chunks = load_chunks(storage)
    assert [node.node_id for node in loaded.nodes] == [node.node_id for node in from_chunks]
    for left, right in zip(loaded.nodes, from_chunks):
        assert left.metadata == right.metadata


def test_update_removes_old_chunks_from_the_index(corpus: Path, tmp_path: Path, embed) -> None:
    storage = tmp_path / "storage"
    build(corpus=corpus, storage=storage, embed_model=embed)
    (corpus / "docs" / "session-rules.md").write_text(
        DOC_MD.replace("30 分钟", "20 分钟"), encoding="utf-8"
    )
    report = update_documents(["docs/session-rules.md"], corpus=corpus, storage=storage, embed_model=embed)
    assert report.removed_nodes > 0
    dumped = chunks_path(storage).read_text(encoding="utf-8")
    rules_text = "\n".join(
        json.loads(line)["text"]
        for line in dumped.splitlines()
        if line and json.loads(line)["metadata"]["doc_id"] == "docs/session-rules.md"
    )
    # 只看被改的那篇：别的文档里还写着 30 分钟（表格、发布说明），那是它们的原文
    assert "20 分钟" in rules_text
    assert "30 分钟" not in rules_text
    assert "docs/session-rules.md" in document_chunk_map(storage)


def test_update_rejects_unknown_document(corpus: Path, tmp_path: Path, embed) -> None:
    storage = tmp_path / "storage"
    build(corpus=corpus, storage=storage, embed_model=embed)
    with pytest.raises(KeyError):
        update_documents(["docs/nope.md"], corpus=corpus, storage=storage, embed_model=embed)


# ------------------------------------------------------------ 改语料 + 带引用回答


def test_rewrite_corpus_keeps_numbers_that_merely_end_with_the_old_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """120 分钟不能因为包含 "20 分钟" 就被改掉——实测把 120 改成了 130。"""
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "t.csv").write_text("匿名浏览,120 分钟\n登录会话,30 分钟\n", encoding="utf-8")
    monkeypatch.setattr(cli, "CORPUS", root)

    changed = cli._rewrite_corpus(20, old_minutes=30)

    text = (root / "t.csv").read_text(encoding="utf-8")
    assert "120 分钟" in text
    assert "登录会话,20 分钟" in text
    assert changed == {"t.csv": 1}


def test_rewrite_corpus_counts_each_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "s.py").write_text("TTL = 30 * 60  # 30 分钟\n", encoding="utf-8")
    monkeypatch.setattr(cli, "CORPUS", root)

    assert cli._rewrite_corpus(20, old_minutes=30) == {"s.py": 2}
    assert (root / "s.py").read_text(encoding="utf-8") == "TTL = 20 * 60  # 20 分钟\n"


def test_rewrite_corpus_uses_the_explicit_corpus_over_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """传了 corpus 就不能再动默认语料——签名里有参数、值没生效是同一类 bug。"""
    default = tmp_path / "default"
    custom = tmp_path / "custom"
    for root in (default, custom):
        root.mkdir()
        (root / "s.md").write_text("登录会话,30 分钟\n", encoding="utf-8")
    monkeypatch.setattr(cli, "CORPUS", default)

    changed = cli._rewrite_corpus(20, old_minutes=30, corpus=custom)

    assert changed == {"s.md": 1}
    assert "20 分钟" in (custom / "s.md").read_text(encoding="utf-8")
    assert "30 分钟" in (default / "s.md").read_text(encoding="utf-8")


def test_set_expiry_and_update_pass_the_corpus_flag_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--corpus 要一路传到改写与增量更新，不能只对 build/query 生效。"""
    default = tmp_path / "default"
    custom = tmp_path / "custom"
    for root in (default, custom):
        root.mkdir()
        (root / "s.md").write_text("登录会话,30 分钟\n", encoding="utf-8")
    monkeypatch.setattr(cli, "CORPUS", default)
    monkeypatch.setattr(cli, "document_chunk_map", lambda storage: {"s.md": []})
    seen: dict[str, object] = {}

    class _Report:
        reingested = ["s.md"]
        removed_nodes = 1
        added_nodes = 1
        node_count = 1
        elapsed_s = 0.0

    def fake_update(doc_ids, corpus=None, storage=None):
        seen.update(doc_ids=list(doc_ids), corpus=corpus, storage=storage)
        return _Report()

    monkeypatch.setattr(cli, "update_documents", fake_update)

    assert cli.main(["--corpus", str(custom), "set-expiry", "20", "--from", "30"]) == 0
    assert seen["corpus"] == custom
    assert seen["doc_ids"] == ["s.md"]
    assert "20 分钟" in (custom / "s.md").read_text(encoding="utf-8")
    assert "30 分钟" in (default / "s.md").read_text(encoding="utf-8")

    seen.clear()
    assert cli.main(["--corpus", str(custom), "update", "--doc", "s.md"]) == 0
    assert seen["corpus"] == custom


def test_evidence_block_numbers_from_one_and_keeps_source() -> None:
    rows = to_rows([_scored("a#chunk-00", "来源A", "正文A"), _scored("b#chunk-00", "来源B", "正文B")])
    block = evidence_block(rows)
    assert block.startswith("[1] 来源：来源A")
    assert "[2] 来源：来源B" in block


def test_citation_report_flags_out_of_range_numbers() -> None:
    rows = to_rows([_scored("a#chunk-00", "来源A", "正文A")])
    result = AnswerResult(
        question="q", text="结论 [1][9]", model="m", elapsed_s=0.0, evidence_count=1, citations=[1, 9], invalid_citations=[9]
    )
    report = citation_report(result, rows)
    assert "越界编号：[9]" in report


def test_citation_report_rejects_answer_without_citation() -> None:
    result = AnswerResult(question="q", text="没有编号", model="m", elapsed_s=0.0, evidence_count=1)
    assert "没有任何 [n] 编号" in citation_report(result, [])


def test_retryable_only_for_transient_errors() -> None:
    import httpx

    assert _retryable(httpx.ReadTimeout("timeout"))
    assert _retryable(httpx.ConnectError("boom"))
    request = httpx.Request("POST", "http://example.invalid/v1/chat/completions")
    assert _retryable(httpx.HTTPStatusError("500", request=request, response=httpx.Response(503, request=request)))
    assert not _retryable(httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request)))
    assert not _retryable(ValueError("not a network error"))


def test_answer_model_config_prefers_openai_over_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RAG_BASE_URL", "RAG_API_KEY", "RAG_MODEL", "FUYAO_BASE_URL", "FUYAO_API_KEY", "FUYAO_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://gw/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "k-openai")
    monkeypatch.setenv("OPENAI_MODEL", "model-openai")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://gw/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k-deepseek")
    monkeypatch.setenv("DEEPSEEK_MODEL", "model-deepseek")

    assert config.answer_model_config() == ("http://gw/v1", "k-openai", "model-openai")


def test_retrieval_finds_the_updated_fact_end_to_end(corpus: Path, tmp_path: Path, embed) -> None:
    """改资料 → 更新两路索引 → 再检索：命中的是新值，不是旧值。"""
    storage = tmp_path / "storage"
    build(corpus=corpus, storage=storage, embed_model=embed)
    (corpus / "docs" / "session-rules.md").write_text(
        DOC_MD.replace("30 分钟", "20 分钟"), encoding="utf-8"
    )
    update_documents(["docs/session-rules.md"], corpus=corpus, storage=storage, embed_model=embed)

    loaded = load(storage=storage, embed_model=embed)
    rows = to_rows(bm25_hits(build_bm25(loaded.nodes), loaded.nodes, "登录会话有效期", top_k=5))
    rules_rows = [row for row in rows if row.source == "docs/session-rules.md"]
    assert rules_rows and "20 分钟" in rules_rows[0].text
    assert "30 分钟" not in "".join(row.text for row in rules_rows)


# ------------------------------------------------------------------------ 小助手

def _node(node_id: str, text: str):
    from llama_index.core.schema import TextNode

    return TextNode(id_=node_id, text=text, metadata={"source": node_id})


def _scored(node_id: str, source: str, text: str):
    from llama_index.core.schema import NodeWithScore, TextNode

    node = TextNode(id_=node_id, text=text, metadata={"source": source, "section": ""})
    return NodeWithScore(node=node, score=1.0)
