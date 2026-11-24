"""第二题的公共配置：语料、存储、分块与模型。

所有"可以调的数"集中在这里，别散落在各个脚本里——
调 chunk_size 或换 embedding 时只改一处，索引与查询两条路径才不会各用各的参数。
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
CORPUS = ROOT / "corpus" / "login"
STORAGE = ROOT / "storage"
RUNS = ROOT / "runs"

# PDF 不在这一题的范围内：它要单独做版式解析（表格里的条件与值容易错行），
# 与"向量 + BM25 + RRF 的检索链路"是两件事，硬塞进来只会让链路更难核对。
SUPPORTED_SUFFIXES = frozenset({".md", ".py", ".csv", ".html", ".txt"})

EMBED_MODEL = "BAAI/bge-small-zh-v1.5"  # 512 维；换模型时维度由向量库自己校验，这里不写死

CHUNK_SIZE = 220
CHUNK_OVERLAP = 44

TOP_K = 5
# RRF 的平滑常数：取 60 是检索文献里的常用值，作用是压住"某一路排名极高"的偶然性。
RRF_K = 60

# 网关后面是推理模型：它先写 reasoning 再写正文，max_tokens 太小会把正文截在半句（实测 300 全被 reasoning 吃光）。
MAX_ANSWER_TOKENS = 2000

DEFAULT_QUESTION = "登录会话的有效期是多少分钟？"


def load_gateway_env() -> None:
    """复用仓库根 1-1-assignment/.env 里的网关配置（不覆盖已存在的环境变量）。"""
    env_file = REPO_ROOT / "1-1-assignment" / ".env"
    if not env_file.exists():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - python-dotenv 是本仓库的依赖
        return
    load_dotenv(env_file, override=False)


def answer_model_config() -> tuple[str, str, str]:
    """返回 (base_url, api_key, model)。

    顺序是实测出来的：`DEEPSEEK_MODEL=fuyao-work` 这个路由当前持续 ReadTimeout（60s 无回包），
    而 `OPENAI_MODEL=fuyao-coding` 0.9s 就回。所以默认优先 RAG_*/FUYAO_*/OPENAI_*，DEEPSEEK_* 放最后。
    想换模型不必改代码，导出 RAG_MODEL 即可。
    """
    load_gateway_env()
    base = (
        os.getenv("RAG_BASE_URL")
        or os.getenv("FUYAO_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or os.getenv("DEEPSEEK_BASE_URL")
    )
    key = (
        os.getenv("RAG_API_KEY")
        or os.getenv("FUYAO_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
    )
    model = (
        os.getenv("RAG_MODEL")
        or os.getenv("FUYAO_MODEL")
        or os.getenv("OPENAI_MODEL")
        or os.getenv("DEEPSEEK_MODEL")
    )
    if not base or not key or not model:
        raise RuntimeError("缺少模型网关配置：需要 BASE_URL / API_KEY / MODEL（可在 1-1-assignment/.env 里配）")
    return base.rstrip("/"), key, model
