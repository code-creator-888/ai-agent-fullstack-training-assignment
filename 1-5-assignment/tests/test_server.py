"""HTTP 接口与静态服务的对外契约（真实端口，不走内部函数）。"""

from __future__ import annotations

import json
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

from traceview.server import MAX_BODY, create_server, start_in_thread

ASSIGNMENT_DIR = Path(__file__).resolve().parents[1]
SAMPLES = ASSIGNMENT_DIR / "samples"
WEB = ASSIGNMENT_DIR / "web"
PI_SAMPLE = SAMPLES / "login-orders-session.events.jsonl"


@pytest.fixture(scope="module")
def server():
    instance = create_server("127.0.0.1", 0, samples_dir=SAMPLES, web_root=WEB)
    thread = start_in_thread(instance)
    try:
        yield instance
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


@pytest.fixture()
def http(server):
    def _request(
        method: str,
        path: str,
        *,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        payload = body.encode("utf-8") if isinstance(body, str) else body
        try:
            connection.request(method, path, body=payload, headers=headers or {})
            response = connection.getresponse()
            return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    return _request


def _json(body: bytes) -> dict[str, Any]:
    return json.loads(body.decode("utf-8"))


# ---------------------------------------------------------------- 只读 API
def test_health(http) -> None:
    status, headers, body = http("GET", "/api/health")
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    data = _json(body)["data"]
    assert data["samples"] == 2
    assert data["readonly"] is True


def test_trace_list(http) -> None:
    status, _, body = http("GET", "/api/traces")
    assert status == 200
    items = _json(body)["data"]
    assert {item["id"] for item in items} == {"login-orders-session", "multi-agent-review"}
    for item in items:
        assert item["title"]
        assert item["stats"]["span_count"] > 0
        assert item["duration_ms"] > 0


def test_trace_detail_pi(http) -> None:
    status, _, body = http("GET", "/api/traces/login-orders-session")
    assert status == 200
    trace = _json(body)["data"]
    assert trace["schema"] == "trace/v1"
    assert trace["status"] == "completed_with_errors"
    assert trace["stats"]["rounds"] == 8
    assert len(trace["spans"]) == 16

    llm = next(span for span in trace["spans"] if span["kind"] == "llm")
    assert llm["start_ms"] == 159.0
    assert llm["duration_ms"] == 5872.0
    assert llm["summary"]
    assert llm["model"] == "deepseek/deepseek-chat"


def test_trace_detail_generic(http) -> None:
    status, _, body = http("GET", "/api/traces/multi-agent-review")
    assert status == 200
    trace = _json(body)["data"]
    subagent = next(span for span in trace["spans"] if span["kind"] == "subagent")
    assert subagent["parent_id"] == "sup-plan"


def test_unknown_trace_is_json_404(http) -> None:
    status, headers, body = http("GET", "/api/traces/does-not-exist")
    assert status == 404
    assert headers["content-type"].startswith("application/json")
    payload = _json(body)
    assert payload["ok"] is False
    assert payload["error"]["status"] == 404


def test_nested_trace_id_rejected(http) -> None:
    status, _, body = http("GET", "/api/traces/a/b")
    assert status == 404
    assert _json(body)["ok"] is False


def test_unknown_api_is_json_404(http) -> None:
    status, headers, body = http("GET", "/api/whatever")
    assert status == 404
    assert headers["content-type"].startswith("application/json")
    assert _json(body)["ok"] is False


# ---------------------------------------------------------------- 静态资源
def test_index_page_ships_required_copy(http) -> None:
    status, headers, body = http("GET", "/")
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    assert headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in headers["content-security-policy"]
    text = body.decode("utf-8")
    # 必填文案由页面脚本渲染，所以把 HTML 与 app.js 当作同一个交付物校验。
    _, _, script = http("GET", "/app.js")
    bundle = text + script.decode("utf-8")
    for required in ("总运行时长", "轮次", "开始时间", "持续时长", "内容摘要", "时间轴"):
        assert required in bundle
    # 不能引用外部 CDN，离线也要能打开。
    assert "http://" not in bundle
    assert "https://" not in bundle


def test_assets_are_served(http) -> None:
    for path, content_type in (("/app.js", "text/javascript"), ("/styles.css", "text/css")):
        status, headers, body = http("GET", path)
        assert status == 200
        assert headers["content-type"].startswith(content_type)
        assert len(body) > 1000


def test_path_traversal_blocked(http) -> None:
    for path in ("/../traceview/server.py", "/%2e%2e/traceview/server.py", "/..%2ftraceview%2fserver.py"):
        status, _, body = http("GET", path)
        assert status == 404
        assert b"TraceRegistry" not in body


def test_hidden_files_blocked(http) -> None:
    status, _, _ = http("GET", "/.git/config")
    assert status == 404


def test_favicon_is_no_content(http) -> None:
    status, _, body = http("GET", "/favicon.ico")
    assert status == 204
    assert body == b""


# ---------------------------------------------------------------- 上传解析
def test_upload_trace_v1(http, trace_payload: dict[str, Any]) -> None:
    status, _, body = http(
        "POST",
        "/api/parse",
        body=json.dumps(trace_payload, ensure_ascii=False),
        headers={"Content-Type": "application/json", "X-Filename": "demo.trace.json"},
    )
    assert status == 200
    data = _json(body)["data"]
    assert data["schema"] == "trace/v1"
    assert data["stats"]["span_count"] == 3
    assert data["trace_id"].startswith("demo-")


def test_upload_pi_events(http) -> None:
    payload = PI_SAMPLE.read_bytes()
    status, _, body = http(
        "POST",
        "/api/parse",
        body=payload,
        headers={"X-Filename": "upload.events.jsonl"},
    )
    assert status == 200
    trace = _json(body)["data"]
    assert trace["stats"]["rounds"] == 8
    assert trace["stats"]["tool_calls"] == 7


def test_upload_events_array(http, trace_payload: dict[str, Any]) -> None:
    events = {
        "type": "session",
        "timestamp": "2026-11-20T09:30:00.000Z",
        "cwd": "/workspace/demo",
    }
    message = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "你好"}],
            "timestamp": 1795167000100,
            "durationMs": 100,
        },
    }
    status, _, body = http(
        "POST",
        "/api/parse",
        body=json.dumps([events, message], ensure_ascii=False),
        headers={"X-Filename": "array.json"},
    )
    assert status == 200
    assert _json(body)["data"]["stats"]["llm_calls"] == 1


def test_upload_invalid_json(http) -> None:
    status, headers, body = http("POST", "/api/parse", body="{oops", headers={"X-Filename": "bad.json"})
    assert status == 400
    assert headers["content-type"].startswith("application/json")
    assert _json(body)["ok"] is False


def test_upload_empty_body(http) -> None:
    status, _, body = http("POST", "/api/parse", body=b"")
    assert status == 400
    assert _json(body)["ok"] is False


def test_upload_unknown_schema(http) -> None:
    status, _, body = http("POST", "/api/parse", body=json.dumps({"spans": "nope"}))
    assert status == 400
    assert _json(body)["ok"] is False


def test_upload_oversized_is_rejected(server) -> None:
    connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        connection.putrequest("POST", "/api/parse")
        connection.putheader("Content-Length", str(MAX_BODY + 1))
        connection.putheader("Connection", "close")
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 413
        payload = _json(response.read())
        assert payload["ok"] is False
    finally:
        connection.close()


def test_post_unknown_path(http) -> None:
    status, _, body = http("POST", "/api/nope", body=b"{}")
    assert status == 404
    assert _json(body)["ok"] is False
