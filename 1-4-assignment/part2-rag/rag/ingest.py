"""读语料 + 分块。

分块这件事只在这里做一次：向量索引与 BM25 用的是**同一批节点**，
否则两路的检索单位都不一样，"混合检索"就变成了拿苹果比橘子。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from llama_index.core.schema import NodeRelationship, RelatedNodeInfo, TextNode

try:  # Markdown 按标题切，其它按句子切
    from llama_index.core.node_parser import MarkdownNodeParser, SentenceSplitter
except ImportError:  # pragma: no cover - llama-index-core 未安装时给出可读错误
    raise

from .config import CHUNK_OVERLAP, CHUNK_SIZE, CORPUS, SUPPORTED_SUFFIXES

CSV_ROWS_PER_CHUNK = 4


@dataclass(frozen=True)
class CorpusDoc:
    """一篇语料。doc_id 用相对路径，既是来源标识也是向量库里的 ref_doc_id。"""

    doc_id: str
    path: Path
    text: str
    # Markdown 的 YAML frontmatter 不进正文（否则第一块永远是元数据），但它的 updated 有用，单独留着
    frontmatter: tuple[tuple[str, str], ...] = ()

    def meta(self, key: str) -> str:
        for name, value in self.frontmatter:
            if name == key:
                return value
        return ""


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """拆出 YAML frontmatter 的扁平 key: value（这题只需 updated / owner 这类单行字段）。"""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    block = text[4:end]
    fields: dict[str, str] = {}
    for line in block.splitlines():
        if ":" not in line or line.startswith((" ", "\t", "#")):
            continue
        name, _, value = line.partition(":")
        fields[name.strip()] = value.strip()
    return fields, text[end + len("\n---\n") :].lstrip("\n")


def doc_id_of(path: Path, corpus: Path = CORPUS) -> str:
    return path.relative_to(corpus).as_posix()


def iter_doc_paths(corpus: Path = CORPUS) -> list[Path]:
    if not corpus.exists():
        raise FileNotFoundError(f"语料目录不存在：{corpus}")
    return sorted(
        path
        for path in corpus.rglob("*")
        if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
    )


def load_documents(corpus: Path = CORPUS) -> list[CorpusDoc]:
    docs: list[CorpusDoc] = []
    for path in iter_doc_paths(corpus):
        raw = path.read_text(encoding="utf-8")
        frontmatter: dict[str, str] = {}
        if path.suffix.lower() == ".md":
            frontmatter, raw = split_frontmatter(raw)
        docs.append(
            CorpusDoc(
                doc_id=doc_id_of(path, corpus),
                path=path,
                text=raw,
                frontmatter=tuple(sorted(frontmatter.items())),
            )
        )
    return docs


def _has_body(text: str) -> bool:
    """除标题行外还有正文才算一块；只有标题的块检索不到任何东西，只会挤占 top-k。"""
    return any(
        line.strip() and not line.lstrip().startswith("#") for line in text.splitlines()
    )


def _split_markdown(text: str) -> list[tuple[str, str]]:
    """按标题切，再把过长的节按句子切细；section 记录标题路径，出结果时能指到章节。"""
    parser = MarkdownNodeParser()
    splitter = SentenceSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
    from llama_index.core import Document

    section_nodes = parser.get_nodes_from_documents([Document(text=text)])
    pieces: list[tuple[str, str]] = []
    for node in section_nodes:
        header = str(node.metadata.get("header_path", "")).strip("/ ")
        for chunk in splitter.get_nodes_from_documents([Document(text=node.get_content())]):
            content = chunk.get_content().strip()
            if _has_body(content):
                pieces.append((content, header))
    return pieces


def _split_csv(text: str) -> list[tuple[str, str]]:
    """表格按行切，但每块都带上表头：丢了表头的一行数据没人能看懂。"""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    header, body = rows[0], rows[1:]
    if not body:
        return [("\n".join(",".join(row) for row in rows), "表格")]
    pieces: list[tuple[str, str]] = []
    for start in range(0, len(body), CSV_ROWS_PER_CHUNK):
        block = body[start : start + CSV_ROWS_PER_CHUNK]
        lines = [",".join(header), *(",".join(row) for row in block)]
        pieces.append(("\n".join(lines), f"表格 第 {start + 1}-{start + len(block)} 行"))
    return pieces


def _split_plain(text: str) -> list[tuple[str, str]]:
    splitter = SentenceSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
    from llama_index.core import Document

    return [
        (chunk.get_content().strip(), "")
        for chunk in splitter.get_nodes_from_documents([Document(text=text)])
        if chunk.get_content().strip()
    ]


_HTML_SKIP = frozenset({"script", "style", "head"})
_HTML_BLOCK = frozenset(
    {"p", "div", "section", "table", "tr", "ul", "ol", "br", "title", "body"}
)


class _HtmlToMarkdown(HTMLParser):
    """HTML 转成带 # 标题 / - 列表的纯文本：标签本身是噪声，会变成 BM25 的高频词。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self._buffer: list[str] = []
        self._prefix = ""
        self._skip = 0

    def _flush(self) -> None:
        text = " ".join("".join(self._buffer).split())
        self._buffer = []
        if text:
            self.lines.append(f"{self._prefix}{text}")

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001 - 基类签名如此
        if tag in _HTML_SKIP:
            self._skip += 1
            return
        if len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
            self._flush()
            self._prefix = "#" * int(tag[1]) + " "
        elif tag == "li":
            self._flush()
            self._prefix = "- "
        elif tag in _HTML_BLOCK:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if tag in _HTML_BLOCK or (len(tag) == 2 and tag[0] == "h" and tag[1].isdigit()):
            self._flush()
            self._prefix = ""

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self._buffer.append(data)


def html_to_markdown(text: str) -> str:
    parser = _HtmlToMarkdown()
    parser.feed(text)
    parser.close()
    parser._flush()
    return "\n\n".join(parser.lines)


def split_document(doc: CorpusDoc) -> list[TextNode]:
    """一篇语料 → 若干节点；节点 ID 由「文档 + 序号」决定，重复建索引不会漂。"""
    suffix = doc.path.suffix.lower()
    if suffix == ".md":
        pieces = _split_markdown(doc.text)
    elif suffix in {".html", ".htm"}:
        pieces = _split_markdown(html_to_markdown(doc.text))
    elif suffix == ".csv":
        pieces = _split_csv(doc.text)
    else:
        pieces = _split_plain(doc.text)

    nodes: list[TextNode] = []
    for index, (content, section) in enumerate(pieces):
        node = TextNode(
            id_=f"{doc.doc_id}#chunk-{index:02d}",
            text=content,
            metadata={
                "doc_id": doc.doc_id,
                "source": doc.doc_id,
                "section": section,
                "chunk_index": index,
                "suffix": suffix,
                "char_len": len(content),
                "updated": doc.meta("updated"),
            },
        )
        # ref_doc_id 在 0.14 里是只读属性，它由 SOURCE 关系推导；删除整篇文档靠的就是这条关系。
        node.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(node_id=doc.doc_id)
        nodes.append(node)
    return nodes


def build_nodes(docs: list[CorpusDoc] | None = None, corpus: Path = CORPUS) -> list[TextNode]:
    """同一批节点同时喂给向量索引和 BM25 —— 这是"两路可比"的前提。"""
    documents = docs if docs is not None else load_documents(corpus)
    nodes: list[TextNode] = []
    for doc in documents:
        nodes.extend(split_document(doc))
    return nodes
