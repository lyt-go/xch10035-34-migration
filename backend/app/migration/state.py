"""迁移子系统的持久化状态（与工作台同一个 SQLite 文件内的独立表组）。

关键不变量由数据库约束兜底：

* ``om_measurement`` 上的部分唯一索引 ``ux_om_active_one`` 保证每个化验编号
  至多有一个 ``active=1`` 的结果版本 —— 原值与更正版不可能同时成为活跃结果；
* ``om_checkpoint`` 按 ``assay_no`` 记录每行迁移产物，恢复时据此跳过已转换行，
  杜绝把已转换的 16 g/kg 再当百分比解析一次。
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Any, Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS om_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS om_legacy_snapshot (
    assay_no       TEXT PRIMARY KEY,
    source_kind    TEXT NOT NULL DEFAULT 'legacy_lab',
    tree_code      TEXT NOT NULL,
    organic_text   TEXT NOT NULL,
    unit_hint      TEXT,
    caliber        TEXT,
    inspector      TEXT,
    tested_at      TEXT,
    row_order      INTEGER NOT NULL DEFAULT 0,
    raw_fingerprint TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS om_checkpoint (
    assay_no          TEXT PRIMARY KEY,
    row_order         INTEGER NOT NULL,
    state             TEXT NOT NULL,           -- converted | review | failed
    measurement_id    TEXT,
    input_fingerprint TEXT NOT NULL,
    converted_value   REAL,
    converted_unit    TEXT,
    canonical_gkg     REAL,
    run_id            TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    processed_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS om_measurement (
    version_id     TEXT PRIMARY KEY,
    assay_no       TEXT NOT NULL,
    tree_code      TEXT NOT NULL,
    version_no     INTEGER NOT NULL,
    origin         TEXT NOT NULL,              -- legacy_migration | correction | review_resolution
    raw            TEXT NOT NULL,
    value          REAL,
    unit           TEXT,
    canonical_gkg  REAL,
    parse_status   TEXT NOT NULL,             -- converted | review
    review_reason  TEXT,
    unit_source    TEXT,
    inspector      TEXT,
    note           TEXT,
    fingerprint    TEXT NOT NULL,
    active         INTEGER NOT NULL DEFAULT 0,
    review_state   TEXT NOT NULL DEFAULT 'auto', -- auto | pending | confirmed
    created_run_id TEXT,
    created_at     TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_om_active_one
    ON om_measurement(assay_no) WHERE active = 1;

CREATE INDEX IF NOT EXISTS ix_om_measurement_assay
    ON om_measurement(assay_no, version_no);

CREATE TABLE IF NOT EXISTS om_review (
    review_id        TEXT PRIMARY KEY,
    assay_no         TEXT NOT NULL,
    kind             TEXT NOT NULL,           -- missing_unit | range_unclear | unparseable | correction | final_check
    measurement_id   TEXT,
    raw              TEXT NOT NULL,
    reason           TEXT,
    status           TEXT NOT NULL DEFAULT 'open', -- open | resolved | dismissed
    decision         TEXT,
    resolution_value REAL,
    resolution_unit  TEXT,
    resolution_gkg   REAL,
    reviewer         TEXT,
    finding          TEXT,
    created_at       TEXT NOT NULL,
    resolved_at      TEXT
);

CREATE TABLE IF NOT EXISTS om_receipt (
    receipt_no      TEXT PRIMARY KEY,
    tree_code       TEXT NOT NULL,
    plan_ref        TEXT,
    assay_no        TEXT NOT NULL,
    version_id      TEXT NOT NULL,
    basis_raw       TEXT NOT NULL,
    basis_value     REAL,
    basis_unit      TEXT,
    canonical_gkg   REAL,
    conversion_brief TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,
    issued_by       TEXT NOT NULL,
    issued_at       TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'valid'
);

CREATE TABLE IF NOT EXISTS om_pickup_order (
    order_no             TEXT PRIMARY KEY,
    channel              TEXT NOT NULL,       -- old_terminal | new_scale
    terminal_id          TEXT,
    tree_code            TEXT NOT NULL,
    plan_ref             TEXT,
    assay_no             TEXT NOT NULL,
    receipt_no           TEXT,
    pinned_version_id    TEXT NOT NULL,
    basis_raw            TEXT,
    basis_value          REAL,
    basis_unit           TEXT,
    canonical_gkg        REAL,
    scale_reading_value  REAL,
    scale_reading_unit   TEXT,
    material_qty         REAL,
    material_unit        TEXT,
    status               TEXT NOT NULL,      -- 已确认 | 已完成 | 冻结完成 | 已交回 | 已签领
    conflict_code        TEXT,
    conflict_detail      TEXT,
    conflict_acknowledged INTEGER NOT NULL DEFAULT 0,
    operator             TEXT,
    created_at           TEXT NOT NULL,
    confirmed_at         TEXT,
    updated_at           TEXT,
    completed_at         TEXT,
    returned_at          TEXT,
    signed_at            TEXT
);

CREATE INDEX IF NOT EXISTS ix_om_order_assay ON om_pickup_order(assay_no);

CREATE TABLE IF NOT EXISTS om_conflict_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no  TEXT,
    assay_no  TEXT,
    event     TEXT NOT NULL,
    detail    TEXT,
    at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS om_run (
    run_id          TEXT PRIMARY KEY,
    status          TEXT NOT NULL,           -- 运行中 | 已暂停 | 已完成 | 失败
    cursor_assay    TEXT,
    pause_after     TEXT,
    processed       INTEGER NOT NULL DEFAULT 0,
    converted       INTEGER NOT NULL DEFAULT 0,
    review_count    INTEGER NOT NULL DEFAULT 0,
    started_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    finished_at     TEXT,
    error           TEXT
);
"""


class OmStateStore:
    """封装迁移状态表的连接与基础读写。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA_SQL)
            db.commit()

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """立即加写锁的事务上下文；异常回滚。"""
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        db = self.connect()
        try:
            yield db
        finally:
            db.close()

    @staticmethod
    def rows(db: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in db.execute(sql, params).fetchall()]

    @staticmethod
    def one(db: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = db.execute(sql, params).fetchone()
        return dict(row) if row else None
