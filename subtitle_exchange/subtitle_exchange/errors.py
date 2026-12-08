"""领域错误与 HTTP 状态映射。"""

from __future__ import annotations


class SubxError(Exception):
    """所有本项目可预期错误的基类。"""

    http_status = 400
    code = "subx_error"


class ParseError(SubxError):
    http_status = 422
    code = "parse_error"


class AuthError(SubxError):
    http_status = 401
    code = "unauthorized"


class ConflictLocked(SubxError):
    """审核锁定后的片段拒绝旧回放/非锁定修订。"""

    http_status = 409
    code = "segment_locked"


class ConflictOpen(SubxError):
    http_status = 409
    code = "conflict_open"


class NotFound(SubxError):
    http_status = 404
    code = "not_found"


class ValidationError(SubxError):
    http_status = 422
    code = "validation_error"


class IdempotentReplay(SubxError):
    """同一 batch_id 的重复投递：返回首次结果而不是报错。"""

    http_status = 200
    code = "idempotent_replay"
