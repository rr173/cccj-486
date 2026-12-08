"""HTTP 基础设施：JSON handler 基类、文件响应、线程化服务器工厂。

仅使用标准库 ``http.server``，两个后端（站点/平台）各自独立进程、
各自持有独立 SQLite 文件，可分别重启。
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

from .errors import SubxError

MAX_BODY_BYTES = 128 * 1024 * 1024


class JsonHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SubxExchange/1.0"
    handler_name = "json"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        sys.stderr.write(
            f"[{self.log_date_time_string()}] {self.handler_name} {self.address_string()} "
            f"{fmt % args}\n"
        )

    # ---- 响应工具 ----
    def send_json(self, obj: Any, status: int = 200,
                  headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_file_bytes(self, data: bytes, content_type: str, status: int = 200,
                        filename: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if filename:
            self.send_header("Content-Disposition",
                             f'inline; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_file_path(self, path: str, content_type: str, filename: str) -> None:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as exc:
            self.send_json({"ok": False, "error_code": "file_missing", "error": str(exc)}, 404)
            return
        self.send_file_bytes(data, content_type, 200, filename)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            from .errors import ValidationError
            raise ValidationError(f"请求体超过 {MAX_BODY_BYTES} 字节")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            from .errors import ValidationError
            raise ValidationError(f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            from .errors import ValidationError
            raise ValidationError("请求体顶层必须是 JSON 对象")
        return data

    def query(self) -> dict[str, str]:
        from urllib.parse import parse_qs
        parts = urlsplit(self.path)
        qs = parse_qs(parts.query, keep_blank_values=True)
        return {k: v[0] for k, v in qs.items()}

    @property
    def path_only(self) -> str:
        return urlsplit(self.path).path

    def bearer_or_header(self, name: str) -> str | None:
        val = self.headers.get(name)
        if val:
            return val.strip()
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return None

    def handle_error(self, exc: Exception) -> None:
        if isinstance(exc, SubxError):
            self.send_json(
                {"ok": False, "error_code": exc.code, "error": str(exc)},
                status=getattr(exc, "http_status", 400),
            )
            return
        traceback.print_exc()
        self.send_json(
            {"ok": False, "error_code": "internal_error", "error": str(exc)},
            status=500,
        )


def run_server(server: ThreadingHTTPServer) -> None:
    host, port = server.server_address[:2]
    sys.stderr.write(f"[subx] HTTP 后端监听 http://{host}:{port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def make_server(host: str, port: int, handler_factory: Callable[[], type[JsonHandler]]) -> ThreadingHTTPServer:
    handler_cls = handler_factory()
    return ThreadingHTTPServer((host, port), handler_cls)


def safe_join_within(base_dir: str, *parts: str) -> str | None:
    """把相对片段拼到 base_dir 下并防止目录穿越；返回绝对路径或 None。"""
    base_real = os.path.realpath(base_dir)
    target = os.path.realpath(os.path.join(base_real, *parts))
    if target == base_real or target.startswith(base_real + os.sep):
        return target
    return None
