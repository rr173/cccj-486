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

-- ======================= 直播房间（会堂交接 + 校对确认） =======================

-- 直播房间：以已有作品开设；同一作品可开多个房间，各自独立交接与确认。
-- 节目轴从 0 毫秒开始；confirmed_to 为已确认到的节目时刻（观众可读进度）。
CREATE TABLE IF NOT EXISTS live_rooms (
    room_id      TEXT PRIMARY KEY,
    work_id      TEXT NOT NULL,
    initial_hall TEXT NOT NULL,          -- 初始主会堂（负责 [0, 第一个切点) ）
    confirmed_to INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL
);

-- 参与会堂（房间成员，必须是已注册站点）
CREATE TABLE IF NOT EXISTS live_room_halls (
    room_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    PRIMARY KEY (room_id, site_id)
);

-- 导播切点：at_ms 起由 site_id 接管（可改派未确认时刻；已确认区间不可改派）
CREATE TABLE IF NOT EXISTS live_switches (
    room_id    TEXT NOT NULL,
    at_ms      INTEGER NOT NULL,
    site_id    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (room_id, at_ms)
);

-- 平台接收的直播操作：每房间、每站点独立连续序号。
-- status: queued(乱序缓冲中) | applied | rejected(违规但序号已消耗，后续可继续)
CREATE TABLE IF NOT EXISTS live_ops (
    room_id      TEXT NOT NULL,
    site_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    op_hash      TEXT NOT NULL,        -- 操作内容规范化哈希（幂等/冲突判定）
    kind         TEXT NOT NULL,        -- upsert | delete | proofread
    payload      TEXT NOT NULL,        -- 规范化 JSON（不含 seq）
    status       TEXT NOT NULL,
    reason       TEXT,
    received_at  TEXT NOT NULL,
    processed_at TEXT,
    PRIMARY KEY (room_id, site_id, seq)
);

-- 同一序号提交不同内容的拒绝记录（可查询）
CREATE TABLE IF NOT EXISTS live_seq_conflicts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id        TEXT NOT NULL,
    site_id        TEXT NOT NULL,
    seq            INTEGER NOT NULL,
    first_hash     TEXT NOT NULL,
    offending_hash TEXT NOT NULL,
    detail         TEXT,
    created_at     TEXT NOT NULL
);

-- 平台侧当前字幕草稿（每房间每站点；确认时取快照）
CREATE TABLE IF NOT EXISTS live_cues (
    room_id     TEXT NOT NULL,
    site_id     TEXT NOT NULL,
    cue_id      TEXT NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    text        TEXT NOT NULL,
    updated_seq INTEGER NOT NULL,
    PRIMARY KEY (room_id, site_id, cue_id)
);

-- 校对水位：每房间每站点单调不减
CREATE TABLE IF NOT EXISTS live_proofread (
    room_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    upto_ms INTEGER NOT NULL,
    PRIMARY KEY (room_id, site_id)
);

-- 确认批次（confirm_id 幂等；to_ms 每房间严格递增）
CREATE TABLE IF NOT EXISTS live_confirmations (
    room_id    TEXT NOT NULL,
    confirm_id TEXT NOT NULL,
    from_ms    INTEGER NOT NULL,
    to_ms      INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (room_id, confirm_id),
    UNIQUE (room_id, to_ms)
);

-- 确认时段：[from_ms,to_ms) 按切点分段，每段记录负责会堂
CREATE TABLE IF NOT EXISTS live_confirmed_segments (
    room_id    TEXT NOT NULL,
    confirm_id TEXT NOT NULL,
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL,
    site_id    TEXT NOT NULL,
    PRIMARY KEY (room_id, start_ms)
);

-- 确认字幕快照：观众可见内容，跨交接点/批次边界的字幕已按有效区间截取。
-- 快照不可变：站点补传、导播改派、平台重启后按原游标读到的仍是这批内容。
CREATE TABLE IF NOT EXISTS live_confirmed_cues (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id      TEXT NOT NULL,
    confirm_id   TEXT NOT NULL,
    seg_start_ms INTEGER NOT NULL,
    site_id      TEXT NOT NULL,
    cue_id       TEXT NOT NULL,
    start_ms     INTEGER NOT NULL,
    end_ms       INTEGER NOT NULL,
    text         TEXT NOT NULL,
    ord          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lcc_room ON live_confirmed_cues(room_id, confirm_id, ord);

-- 站端直播发件箱（断网可录，重启后续发；每房间序号连续）
CREATE TABLE IF NOT EXISTS live_outbox (
    room_id     TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | acked | error
    result_json TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created_at  TEXT NOT NULL,
    sent_at     TEXT,
    PRIMARY KEY (room_id, seq)
);

-- 站端本地草稿镜像（离线时的本站视图）
CREATE TABLE IF NOT EXISTS live_cues_local (
    room_id  TEXT NOT NULL,
    cue_id   TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms   INTEGER NOT NULL,
    text     TEXT NOT NULL,
    PRIMARY KEY (room_id, cue_id)
);

CREATE TABLE IF NOT EXISTS live_proof_local (
    room_id TEXT PRIMARY KEY,
    upto_ms INTEGER NOT NULL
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
