"""把检索结果交给真实模型，生成带来源引用的回答。

这一层只做三件事：编号证据、约束引用格式、核对引用是否落在证据范围内。
它不重新检索 —— 检索错了应该回去改检索，而不是靠提示词"让模型自己找对"。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import httpx

from .config import MAX_ANSWER_TOKENS, answer_model_config
from .retrieve import HitRow

RETRY_ATTEMPTS = 3
RETRY_BACKOFF_S = 2.0

SYSTEM_PROMPT = """你是项目知识问答助手。只能依据给定的编号证据回答，规则：
1. 每个结论后面必须紧跟方括号编号，例如 [1] 或 [2][3]，编号必须来自给定证据。
2. 证据里没有的事实不要猜，直接回答"资料中没有提到"。
3. 如果不同证据互相冲突，指出冲突并说明哪一条更可信（优先代码与最新文档）；
   不要默默选一个。
4. 回答保持简短：先给结论，再列依据。"""

CITATION_PATTERN = re.compile(r"\[(\d+)\]")


@dataclass
class AnswerResult:
    question: str
    text: str
    model: str
    elapsed_s: float
    evidence_count: int
    attempts: int = 1
    truncated: bool = False
    citations: list[int] = field(default_factory=list)
    invalid_citations: list[int] = field(default_factory=list)


def evidence_block(rows: list[HitRow], max_chars_per_item: int = 700) -> str:
    """编号证据：编号顺序与最终引用一一对应，行里必须带来源，方便人复核。"""
    lines: list[str] = []
    for row in rows:
        text = row.text.strip()
        if len(text) > max_chars_per_item:
            text = f"{text[:max_chars_per_item]}…"
        location = f" § {row.section}" if row.section else ""
        lines.append(f"[{row.rank}] 来源：{row.source}{location}\n{text}")
    return "\n\n".join(lines)


def build_messages(question: str, rows: list[HitRow]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"问题：{question}\n\n"
                f"证据：\n{evidence_block(rows)}\n\n"
                "请给出结论并逐句标注证据编号。"
            ),
        },
    ]


def _retryable(error: Exception) -> bool:
    """网关常见病：连不上、回包慢、上游没 worker（5xx）。这些重试有意义；400 这类参数错重试没用。"""
    if isinstance(error, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500 or error.response.status_code == 429
    return False


def ask(question: str, rows: list[HitRow], timeout: float = 180.0) -> AnswerResult:
    """真实模型调用。任何网络/配额失败都如实抛出，不做"假装回答"的降级。

    网关会偶发 ReadTimeout（实测同一个问题一次 28s 成功、下一次 180s 超时），
    所以重试同时把次数记进结果里——"重试过几次"也是这个回答的可信度信息。
    """
    base_url, api_key, model = answer_model_config()
    started = time.perf_counter()
    payload: dict = {}
    attempts = 0
    with httpx.Client(timeout=timeout) as client:
        while attempts < RETRY_ATTEMPTS:
            attempts += 1
            try:
                response = client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": build_messages(question, rows),
                        "temperature": 0.2,
                        "max_tokens": MAX_ANSWER_TOKENS,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                break
            except Exception as error:  # noqa: BLE001 - 要不要重试由 _retryable 判断
                if not _retryable(error) or attempts >= RETRY_ATTEMPTS:
                    raise
                time.sleep(RETRY_BACKOFF_S * attempts)
    elapsed = round(time.perf_counter() - started, 2)
    choice = payload["choices"][0]
    text = (choice["message"].get("content") or "").strip()
    citations = sorted({int(match) for match in CITATION_PATTERN.findall(text)})
    invalid = [number for number in citations if number < 1 or number > len(rows)]
    return AnswerResult(
        question=question,
        text=text,
        model=str(payload.get("model") or model),
        elapsed_s=elapsed,
        evidence_count=len(rows),
        attempts=attempts,
        truncated=choice.get("finish_reason") == "length",
        citations=citations,
        invalid_citations=invalid,
    )


def citation_report(result: AnswerResult, rows: list[HitRow]) -> str:
    """把"引用了哪几条证据"摊开：模型说引用了，和证据里真有这条，是两件事。"""
    if not result.citations:
        return "引用核对：回答里没有任何 [n] 编号，视为不合格回答"
    cited = [f"[{number}] {rows[number - 1].source}" for number in result.citations if 1 <= number <= len(rows)]
    lines = [f"引用核对：共 {len(result.citations)} 条，落在证据范围内 {len(cited)} 条"]
    lines.extend(f"  - {item}" for item in cited)
    if result.invalid_citations:
        lines.append(f"  ! 越界编号：{result.invalid_citations}")
    return "\n".join(lines)
