"""极简 JSON HTTP 客户端（标准库 urllib），供站点同步与验收脚本复用。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class HttpError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status = status
        self.body = body


def request_json(method: str, url: str, payload: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None, timeout: float = 30.0
                 ) -> tuple[int, dict[str, Any]]:
    data = None
    hdrs = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except urllib.error.URLError as exc:
        raise ConnectionError(f"无法连接 {url}: {exc.reason}") from exc
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except json.JSONDecodeError:
        body = {"raw": raw.decode("utf-8", errors="replace")}
    if status >= 400:
        raise HttpError(status, body)
    return status, body


def get_json(url: str, headers: dict[str, str] | None = None, timeout: float = 10.0
             ) -> tuple[int, dict[str, Any]]:
    return request_json("GET", url, None, headers, timeout)
