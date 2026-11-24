"""真实 Embedding：本地 BGE 中文模型（fastembed / ONNX，512 维）。

为什么用本地模型而不是调接口：这一题要验证"换 embedding 之后检索排序确实变了"，
本地模型让对比可复现、不花额度；同时它是真模型（不是哈希、不是假向量），
查询侧与文档侧走的是模型自带的两种编码方式（BGE 要求查询加指令前缀，passage 不加）。
"""

from __future__ import annotations

import os
from typing import List

# 首次运行要下载模型：走国内镜像比直连 huggingface.co 稳定得多。
# 用官方源就自己 export HF_ENDPOINT=https://huggingface.co（setdefault 不会覆盖已设的值）。
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from llama_index.core.base.embeddings.base import BaseEmbedding

from .config import EMBED_MODEL

_MODEL = None


def _model():
    """模型只加载一次：ONNX 初始化本身就要几秒，每个 chunk 重新建一遍会拖垮建索引。"""
    global _MODEL
    if _MODEL is None:
        from fastembed import TextEmbedding

        _MODEL = TextEmbedding(EMBED_MODEL)
    return _MODEL


class BgeZhEmbedding(BaseEmbedding):
    """BGE-small-zh-v1.5：查询用 query_embed，文档用 passage_embed。"""

    def _get_query_embedding(self, query: str) -> List[float]:
        return [float(x) for x in list(_model().query_embed([query]))[0]]

    def _get_text_embedding(self, text: str) -> List[float]:
        return [float(x) for x in list(_model().passage_embed([text]))[0]]

    def _get_text_embeddings(self, texts: List[str]) -> List[List[float]]:
        # 批量编码：建索引时 chunk 多，逐条调用会慢一个数量级
        return [[float(x) for x in vec] for vec in _model().passage_embed(texts)]

    async def _aget_query_embedding(self, query: str) -> List[float]:
        return self._get_query_embedding(query)

    async def _aget_text_embedding(self, text: str) -> List[float]:
        return self._get_text_embedding(text)
