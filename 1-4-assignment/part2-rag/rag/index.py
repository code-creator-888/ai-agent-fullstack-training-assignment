"""索引的建立、加载与增量更新。

两路索引落盘方式不同，原因是它们的本质不同：
- 向量索引：存的是每个 chunk 的向量 + 文本 + 元数据（storage/vector）；
- BM25：本质是"当前这批节点的词频统计"，节点没变就不该重算语义，
  所以把它需要的节点原样存成 chunks.jsonl，加载时用同一份节点重建。
  这样"两路索引永远对应同一批 chunk"这件事是结构保证，而不是靠人记得同步。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from llama_index.core import StorageContext, VectorStoreIndex, load_index_from_storage
from llama_index.core.schema import NodeRelationship, RelatedNodeInfo, TextNode
from llama_index.core.storage.docstore import SimpleDocumentStore
from llama_index.core.vector_stores import SimpleVectorStore

from .config import CORPUS, STORAGE
from .embedding import BgeZhEmbedding
from .ingest import build_nodes, load_documents, split_document


@dataclass
class BuildReport:
    node_count: int
    doc_count: int
    per_doc: dict[str, int]
    elapsed_s: float
    storage: Path
    sample: dict[str, str] = field(default_factory=dict)


@dataclass
class LoadedIndex:
    index: VectorStoreIndex
    nodes: list[TextNode]
    storage: Path


@dataclass
class UpdateReport:
    reingested: list[str]
    removed_nodes: int
    added_nodes: int
    node_count: int
    elapsed_s: float


def chunks_path(storage: Path = STORAGE) -> Path:
    return storage / "chunks.jsonl"


def vector_dir(storage: Path = STORAGE) -> Path:
    return storage / "vector"


def _dump_chunks(nodes: list[TextNode], storage: Path) -> None:
    """chunks.jsonl 既是 BM25 的输入，也是"当前索引里到底有哪些分块"的清单。

    存整份 metadata（不只是 id/text），BM25 那一路的节点才和向量那一路完全等价；
    只挑几个字段存，两边迟早因为少一个字段而分叉。
    """
    storage.mkdir(parents=True, exist_ok=True)
    with chunks_path(storage).open("w", encoding="utf-8") as handle:
        for node in sorted(nodes, key=lambda item: str(item.node_id)):
            handle.write(
                json.dumps(
                    {
                        "id": node.node_id,
                        "text": node.get_content(),
                        "metadata": dict(node.metadata),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )


def load_chunks(storage: Path = STORAGE) -> list[TextNode]:
    """从 chunks.jsonl 还原节点（BM25 用它建索引）。"""
    path = chunks_path(storage)
    if not path.exists():
        raise FileNotFoundError(f"找不到分块清单：{path}；先运行 build")
    nodes: list[TextNode] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        metadata = dict(item.get("metadata") or {})
        node = TextNode(id_=item["id"], text=item["text"], metadata=metadata)
        node.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(
            node_id=str(metadata.get("doc_id"))
        )
        nodes.append(node)
    return nodes


def build(corpus: Path = CORPUS, storage: Path = STORAGE, embed_model=None) -> BuildReport:
    """从零建索引：先清掉旧存储，避免旧分块和新分块混在一起活着。"""
    started = time.perf_counter()
    embed = embed_model or BgeZhEmbedding()
    docs = load_documents(corpus)
    nodes = build_nodes(docs, corpus)
    if not nodes:
        raise RuntimeError(f"语料目录里没有可索引的文件：{corpus}")

    if storage.exists():
        for path in sorted(storage.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            else:
                path.rmdir()
    storage.mkdir(parents=True, exist_ok=True)

    storage_context = StorageContext.from_defaults(
        vector_store=SimpleVectorStore(),
        docstore=SimpleDocumentStore(),
    )
    index = VectorStoreIndex(nodes, storage_context=storage_context, embed_model=embed, show_progress=False)
    index.storage_context.persist(persist_dir=str(vector_dir(storage)))
    _dump_chunks(nodes, storage)

    per_doc: dict[str, int] = {}
    for node in nodes:
        doc_id = str(node.metadata.get("doc_id"))
        per_doc[doc_id] = per_doc.get(doc_id, 0) + 1
    sample_node = next((node for node in nodes if str(node.metadata.get("doc_id")).startswith("docs/")), nodes[0])
    sample = {
        "id": str(sample_node.node_id),
        "source": str(sample_node.metadata.get("source")),
        "section": str(sample_node.metadata.get("section")),
        "text": sample_node.get_content()[:200],
    }
    return BuildReport(
        node_count=len(nodes),
        doc_count=len(docs),
        per_doc=per_doc,
        elapsed_s=round(time.perf_counter() - started, 2),
        storage=storage,
        sample=sample,
    )


def load(storage: Path = STORAGE, embed_model=None) -> LoadedIndex:
    embed = embed_model or BgeZhEmbedding()
    persist_dir = vector_dir(storage)
    if not persist_dir.exists():
        raise FileNotFoundError(f"向量索引不存在：{persist_dir}；先运行 build")
    storage_context = StorageContext.from_defaults(persist_dir=str(persist_dir))
    index = load_index_from_storage(storage_context, embed_model=embed)
    return LoadedIndex(index=index, nodes=load_chunks(storage), storage=storage)


def update_documents(
    doc_ids: list[str], corpus: Path = CORPUS, storage: Path = STORAGE, embed_model=None
) -> UpdateReport:
    """只重建指定文档的分块：先按 ref_doc_id 删掉旧节点，再插入新节点。

    注意删的是"向量库里的旧分块"，不只是文件；否则旧分块会继续被检索到，
    这正是这一题要验证的点（改了资料，旧答案必须消失）。
    """
    started = time.perf_counter()
    loaded = load(storage=storage, embed_model=embed_model)
    index = loaded.index
    docs = {doc.doc_id: doc for doc in load_documents(corpus)}

    removed = 0
    added = 0
    for doc_id in doc_ids:
        if doc_id not in docs:
            raise KeyError(f"语料里没有这篇文档：{doc_id}")
        before = len([node for node in loaded.nodes if node.metadata.get("doc_id") == doc_id])
        index.delete_ref_doc(doc_id, delete_from_docstore=True)
        removed += before
        new_nodes = split_document(docs[doc_id])
        index.insert_nodes(new_nodes)
        added += len(new_nodes)

    index.storage_context.persist(persist_dir=str(vector_dir(storage)))
    remaining = list(index.docstore.docs.values())
    _dump_chunks(remaining, storage)
    return UpdateReport(
        reingested=list(doc_ids),
        removed_nodes=removed,
        added_nodes=added,
        node_count=len(remaining),
        elapsed_s=round(time.perf_counter() - started, 2),
    )


def document_chunk_map(storage: Path = STORAGE) -> dict[str, list[str]]:
    """当前索引里每篇文档还剩哪些 chunk（用来证明旧分块确实退出）。"""
    mapping: dict[str, list[str]] = {}
    for node in load_chunks(storage):
        mapping.setdefault(str(node.metadata.get("doc_id")), []).append(str(node.node_id))
    return mapping
