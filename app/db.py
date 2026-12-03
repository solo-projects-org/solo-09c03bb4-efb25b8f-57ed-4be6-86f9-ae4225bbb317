"""SQLite access layer.

The database is the single source of truth for "the effective readings":
CSV imports are validated fully in Python and then applied in one transaction
as upserts keyed by (meter_id, hour_start).  A rejected batch never touches
the readings table.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from flask import current_app, g

from .config import default_db_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    meter_id    TEXT    NOT NULL,
    hour_start  TEXT    NOT NULL,          -- Beijing wall time 'YYYY-MM-DD HH:MM:SS'
    month       TEXT    NOT NULL,          -- 'YYYY-MM' (Beijing month)
    wh          INTEGER NOT NULL CHECK (wh >= 0),
    updated_at  TEXT    NOT NULL,
    PRIMARY KEY (meter_id, hour_start)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_readings_month ON readings (month, meter_id);

CREATE TABLE IF NOT EXISTS import_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    filename      TEXT    NOT NULL,
    month         TEXT,                     -- inferred / selected month (may be null on format failure)
    status        TEXT    NOT NULL,         -- 'success' | 'rejected'
    row_count     INTEGER NOT NULL DEFAULT 0,
    inserted      INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    unchanged     INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS schemes (
    role          TEXT PRIMARY KEY CHECK (role IN ('old', 'new')),
    prices_json   TEXT NOT NULL,            -- 24 decimal strings, index = hour of day
    threshold_kwh TEXT NOT NULL,
    surcharge     TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- Frozen two-month reconciliation statements (对账单).  A header row is
-- written together with all paired hourly rows in one transaction; the
-- statement never recomputes from the live readings table afterwards.
CREATE TABLE IF NOT EXISTS reconciliations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    month_early         TEXT    NOT NULL,   -- earlier natural month 'YYYY-MM'
    month_late          TEXT    NOT NULL,   -- later natural month 'YYYY-MM'
    created_at          TEXT    NOT NULL,   -- Beijing wall time
    status              TEXT    NOT NULL DEFAULT 'ready',
    row_count           INTEGER NOT NULL DEFAULT 0,
    meter_count         INTEGER NOT NULL DEFAULT 0,
    total_early_wh      INTEGER NOT NULL DEFAULT 0,  -- sum of all early readings
    total_late_wh       INTEGER NOT NULL DEFAULT 0,  -- sum of all late readings
    total_diff_wh       INTEGER NOT NULL DEFAULT 0,  -- late - early
    comparable_sum_wh   INTEGER NOT NULL DEFAULT 0,  -- category sum of row diffs
    missing_sum_wh      INTEGER NOT NULL DEFAULT 0,
    calendar_sum_wh     INTEGER NOT NULL DEFAULT 0,
    comparable_rows     INTEGER NOT NULL DEFAULT 0,
    missing_rows        INTEGER NOT NULL DEFAULT 0,
    calendar_rows       INTEGER NOT NULL DEFAULT 0,
    source_reading_rows INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS recon_rows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    recon_id    INTEGER NOT NULL REFERENCES reconciliations(id) ON DELETE CASCADE,
    meter_id    TEXT    NOT NULL,
    weekday     INTEGER NOT NULL,           -- 0=Monday .. 6=Sunday
    occurrence  INTEGER NOT NULL,           -- nth occurrence of that weekday in month (1..5)
    hour        INTEGER NOT NULL,           -- hour start 0..23
    category    TEXT    NOT NULL CHECK (category IN ('comparable', 'missing', 'calendar')),
    early_time  TEXT,                       -- paired calendar hour in early month (NULL for calendar-only late key)
    late_time   TEXT,                       -- paired calendar hour in late month  (NULL for calendar-only early key)
    early_wh    INTEGER,                    -- NULL = not reported; 0 = reported zero
    late_wh     INTEGER,
    diff_wh     INTEGER NOT NULL,           -- (late_wh or 0) - (early_wh or 0)
    sort_order  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_recon_rows_recon_sort
    ON recon_rows (recon_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_recon_rows_recon_meter_cat
    ON recon_rows (recon_id, meter_id, category);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_db() -> sqlite3.Connection:
    """Connection scoped to the current Flask request/app context."""
    if "db" not in g:
        db_path = current_app.config.get("DB_PATH")
        conn = connect(db_path)
        init_db(conn)
        g.db = conn
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app: Any) -> None:
    app.teardown_appcontext(close_db)
    # Ensure the schema exists even for short-lived scripts / test clients.
    db_path = app.config.get("DB_PATH")
    conn = connect(db_path)
    try:
        init_db(conn)
    finally:
        conn.close()
