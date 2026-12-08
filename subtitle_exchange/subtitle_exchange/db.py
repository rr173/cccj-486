"""SQLite 持久层：schema、连接与初始化。

站点库与平台库使用同一套 schema（站点额外使用 ``outbox``，
平台额外使用 ``sync_batches/conflicts/...``），二者是**相互独立的 SQLite 文件**，
可分别启动、重启而互不影响。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from . import SCHEMA_VERSION


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 已注册站点（平台侧持有各自独立的同步令牌）
CREATE TABLE IF NOT EXISTS sites (
    site_id    TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    token      TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 节目/活动
CREATE TABLE IF NOT EXISTS works (
    work_id              TEXT PRIMARY KEY,
    title                TEXT NOT NULL,
    source_lang          TEXT NOT NULL DEFAULT 'zh',
    translation_lang     TEXT NOT NULL DEFAULT 'en',
    current_release_id   TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

-- 同步批次（batch_id 幂等）
CREATE TABLE IF NOT EXISTS sync_batches (
    batch_id     TEXT PRIMARY KEY,
    site_id      TEXT NOT NULL,
    received_at  TEXT NOT NULL,
    status       TEXT NOT NULL,           -- applied | duplicate | rejected_partial
    request_json TEXT NOT NULL,
    response_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_rejections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT,
    site_id     TEXT,
    op_id       TEXT,
    segment_key TEXT,
    reason      TEXT NOT NULL,
    detail      TEXT,
    created_at  TEXT NOT NULL
);

-- 字幕片段（跨站点以 segment_key 标识“同一原文片段”）
CREATE TABLE IF NOT EXISTS segments (
    segment_key             TEXT PRIMARY KEY,
    work_id                 TEXT NOT NULL,
    seq                     INTEGER,
    time_basis              TEXT NOT NULL DEFAULT 'ms',   -- ms | frame
    fps                     TEXT,
    start_frame             INTEGER,
    end_frame               INTEGER,
    start_ms_exact          TEXT NOT NULL,               -- Fraction 字符串
    end_ms_exact            TEXT NOT NULL,
    pub_start_ms            INTEGER NOT NULL,            -- 声明舍入后的发布毫秒
    pub_end_ms              INTEGER NOT NULL,
    rounding                TEXT NOT NULL DEFAULT 'half_up',
    overlap_reason          TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    current_source_rev      TEXT,
    current_translation_rev TEXT,
    locked_source_rev       TEXT,                        -- 审核锁定的原文修订
    conflict_id             TEXT
);

CREATE INDEX IF NOT EXISTS idx_segments_work ON segments(work_id, seq);

-- 每一条修订不可变保留（两套冲突修改都在这里）
CREATE TABLE IF NOT EXISTS track_revisions (
    revision_id        TEXT PRIMARY KEY,
    segment_key        TEXT NOT NULL,
    track_role         TEXT NOT NULL,    -- source | translation
    site_id            TEXT,
    translator_id      TEXT,
    parent_revision_id TEXT,
    text               TEXT NOT NULL,
    speaker            TEXT,
    content_hash       TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'stored',
    -- stored | current | duplicate | conflict | locked | loser | rejected
    batch_id           TEXT,
    client_created_at  TEXT,
    received_at        TEXT NOT NULL,
    payload_json       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rev_segment ON track_revisions(segment_key, track_role);
CREATE INDEX IF NOT EXISTS idx_rev_site ON track_revisions(site_id);

-- 冲突与审核锁定
CREATE TABLE IF NOT EXISTS conflicts (
    conflict_id           TEXT PRIMARY KEY,
    segment_key          TEXT NOT NULL,
    track_role           TEXT NOT NULL DEFAULT 'source',
    revision_a           TEXT NOT NULL,
    revision_b           TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'open',  -- open | resolved_locked
    resolved_revision_id TEXT,
    reviewer             TEXT,
    resolution_note      TEXT,
    lock_epoch           INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    resolved_at          TEXT
);

CREATE INDEX IF NOT EXISTS idx_conflicts_status ON conflicts(status);

CREATE TABLE IF NOT EXISTS review_audit (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    conflict_id         TEXT NOT NULL,
    action              TEXT NOT NULL,
    reviewer            TEXT,
    chosen_revision_id  TEXT,
    detail              TEXT,
    created_at          TEXT NOT NULL
);

-- 译者授权（显式版本优先级 priority 越大越优先；version 为授权版本号）
CREATE TABLE IF NOT EXISTS authorizations (
    auth_id      TEXT PRIMARY KEY,
    work_id      TEXT NOT NULL,
    translator_id TEXT NOT NULL,
    priority     INTEGER NOT NULL DEFAULT 0,
    version      INTEGER NOT NULL DEFAULT 1,
    scope_type   TEXT NOT NULL,          -- work | time_range | segments
    scope_ref    TEXT NOT NULL,          -- JSON
    granted_at   TEXT NOT NULL,
    valid_from   TEXT,
    valid_to     TEXT,
    note         TEXT,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_lookup ON authorizations(work_id, translator_id);

-- 撤回记录：作用范围由 scope_type/scope_ref 声明
-- grant: 仅撤回 auth_id 指定授权；work: 撤回该译者在该作品的全部授权；
-- time_range: 按时间窗局部撤回（从相关授权覆盖中扣除）；
-- segments: 按片段键局部撤回。
CREATE TABLE IF NOT EXISTS revocations (
    revocation_id TEXT PRIMARY KEY,
    auth_id        TEXT,
    translator_id  TEXT NOT NULL,
    work_id        TEXT NOT NULL,
    scope_type     TEXT NOT NULL,
    scope_ref      TEXT NOT NULL,        -- JSON
    reason         TEXT,
    created_by     TEXT,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_revocation_lookup ON revocations(work_id, translator_id);

-- 发布批次（每次导出一个不可变 release 目录）
CREATE TABLE IF NOT EXISTS releases (
    release_id      TEXT PRIMARY KEY,
    work_id         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    note            TEXT,
    rounding        TEXT NOT NULL,
    dir_path        TEXT NOT NULL,
    manifest_path   TEXT,
    counts_json     TEXT NOT NULL,
    decisions_json  TEXT NOT NULL,
    is_current      INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_releases_work ON releases(work_id, created_at);

-- 发布的 cue 行（写文件与建索引共用同一份行数据，保证可见范围一致）
CREATE TABLE IF NOT EXISTS release_cues (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    release_id    TEXT NOT NULL,
    work_id       TEXT NOT NULL,
    segment_key   TEXT NOT NULL,
    kind          TEXT NOT NULL,         -- source | translation | bilingual
    lang          TEXT NOT NULL,
    ord           INTEGER NOT NULL,
    start_ms      INTEGER NOT NULL,
    end_ms        INTEGER NOT NULL,
    speaker       TEXT,
    translator_id TEXT,
    decisive_auth TEXT,
    text          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rc_release_kind ON release_cues(release_id, kind, ord);
CREATE INDEX IF NOT EXISTS idx_rc_work ON release_cues(work_id);

-- 自研倒排检索索引：拉丁词按小写分词，中文按二元组（兼含单字）
CREATE TABLE IF NOT EXISTS search_terms (
    term       TEXT NOT NULL,
    cue_row_id INTEGER NOT NULL,
    PRIMARY KEY (term, cue_row_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_search_terms_cue ON search_terms(cue_row_id);

-- 站点端发件箱（离线修改 -> 排队 -> 上线后同步）
CREATE TABLE IF NOT EXISTS outbox (
    event_id    TEXT PRIMARY KEY,
    batch_id    TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | sent | acked | error
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status);

-- 通用审计
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT,
    action TEXT,
    target TEXT,
    detail TEXT,
    created_at TEXT NOT NULL
);
"""


class Database:
    """轻量连接工厂。每个请求/操作开一个短连接，便于多线程 HTTP 与进程重启。"""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            # WAL 模式在 executescript 中已设置；再确保一次
            conn.execute("PRAGMA journal_mode=WAL")


def init_db(path: str) -> Database:
    db = Database(path)
    db.init_schema()
    return db
