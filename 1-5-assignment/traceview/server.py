"""零依赖本地 Web 服务：静态页面 + 只读轨迹 API。

安全边界：
- 默认只监听 127.0.0.1；
- 静态文件只能落在 `web/` 内（resolve 后校验，阻断 `..` 与符号链接逃逸）；
- API 只按 id 读取注册表，不接受任意文件路径；
- 上传体限制 8 MiB，响应统一带 `nosniff` 与 CSP。
"""

from __future__ import annotations

import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from . import __version__
from .loader import TraceError, TraceRegistry

MAX_BODY = 8 * 1024 * 1024
_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class _Handler(BaseHTTPRequestHandler):
    server_version = "AgentTraceViewer/" + __version__

    # -- 基础响应 ---------------------------------------------------------
    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; script-src 'self'; connect-src 'self'",
        )

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": {"message": message, "status": status}})

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if os.environ.get("TRACEVIEW_LOG") == "1":
            super().log_message(fmt, *args)

    @property
    def registry(self) -> TraceRegistry:
        return self.server.registry  # type: ignore[attr-defined]

    @property
    def web_root(self) -> Path:
        return self.server.web_root  # type: ignore[attr-defined]

    # -- 路由 -------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path.startswith("/api/"):
            self._api_get(path)
            return
        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        if path != "/api/parse":
            self._error(HTTPStatus.NOT_FOUND, f"未知接口：{path}")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Content-Length 不合法")
            return
        if length <= 0:
            self._error(HTTPStatus.BAD_REQUEST, "请求体为空")
            return
        if length > MAX_BODY:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "轨迹文件超过 8 MiB 上限")
            return
        body = self.rfile.read(length)
        filename = (self.headers.get("X-Filename") or "uploaded-trace").strip()[:120]
        try:
            trace = self.registry.parse_payload(body, filename)
        except TraceError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, f"轨迹格式错误：{exc}")
            return
        except Exception:  # noqa: BLE001 - 不把内部堆栈返回给浏览器
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "解析失败，请检查文件格式")
            return
        self._json(HTTPStatus.OK, {"ok": True, "data": trace.to_dict()})

    def _api_get(self, path: str) -> None:
        if path in ("/api/health", "/api/healthz"):
            self._json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "data": {
                        "version": __version__,
                        "samples": len(self.registry.list()),
                        "readonly": True,
                    },
                },
            )
            return
        if path == "/api/traces":
            self._json(HTTPStatus.OK, {"ok": True, "data": self.registry.list()})
            return
        if path.startswith("/api/traces/"):
            trace_id = path[len("/api/traces/") :].strip("/")
            if not trace_id or "/" in trace_id:
                self._error(HTTPStatus.NOT_FOUND, "未找到轨迹")
                return
            try:
                trace = self.registry.get(trace_id)
            except TraceError as exc:
                self._error(HTTPStatus.NOT_FOUND, str(exc))
                return
            except Exception:  # noqa: BLE001
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "轨迹解析失败")
                return
            self._json(HTTPStatus.OK, {"ok": True, "data": trace.to_dict()})
            return
        self._error(HTTPStatus.NOT_FOUND, f"未知接口：{path}")

    def _serve_static(self, path: str) -> None:
        relative = path.lstrip("/") or "index.html"
        if any(part.startswith(".") for part in Path(relative).parts):
            self._error(HTTPStatus.NOT_FOUND, "未找到资源")
            return
        candidate = (self.web_root / relative).resolve()
        root = self.web_root.resolve()
        if candidate != root and root not in candidate.parents:
            self._error(HTTPStatus.NOT_FOUND, "未找到资源")
            return
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file():
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return
            self._error(HTTPStatus.NOT_FOUND, "未找到资源")
            return
        body = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", _MIME.get(candidate.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)


class TraceServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], registry: TraceRegistry, web_root: Path):
        self.registry = registry
        self.web_root = web_root
        super().__init__(address, _Handler)


def create_server(
    host: str,
    port: int,
    *,
    samples_dir: str | Path,
    web_root: str | Path,
) -> TraceServer:
    registry = TraceRegistry(samples_dir)
    return TraceServer((host, port), registry, Path(web_root).resolve())


def serve_forever(server: TraceServer) -> None:
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()


def start_in_thread(server: TraceServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return thread
