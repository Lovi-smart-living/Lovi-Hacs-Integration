"""SQLite store for home activity. Standard library only, no Home Assistant imports.

All methods are blocking. Call them from an executor thread, never from the
event loop.

Reliability rules:
  * WAL mode and synchronous=NORMAL: few writes to the SD card, safe on power loss
  * writes come in batches (see ``insert_many``)
  * a damaged database file is moved aside and a new one is made, so a bad file
    can never stop the feature from starting
  * the schema has a version (``PRAGMA user_version``) for later migrations
  * every query uses parameters, never string building with user values
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 4

DEFAULT_RETENTION_DAYS = 90
# Measured: about 300 bytes per row with indexes, so 100,000 rows is about
# 30 MB at most. A busy home makes a few hundred rows a day, so the 90 days
# limit is normally reached first (estimate: 20k to 45k rows, 6 to 14 MB).
DEFAULT_MAX_ROWS = 100_000
# Damaged database files moved aside. Only the newest is kept, for support.
KEEP_DAMAGED_FILES = 1
MAX_LIST_LIMIT = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    entity_id TEXT NOT NULL,
    area_id TEXT,
    from_state TEXT,
    to_state TEXT,
    cause TEXT NOT NULL,
    ref TEXT,
    user_id TEXT,
    actor_id TEXT,
    actor_name TEXT,
    source TEXT,
    self_reported INTEGER NOT NULL DEFAULT 0,
    context_id TEXT,
    matched_by TEXT,
    level INTEGER,
    color_temp INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_entity ON events (entity_id, id);
CREATE INDEX IF NOT EXISTS idx_events_actor ON events (actor_id, id);
"""

_COLUMNS = (
    "ts",
    "entity_id",
    "area_id",
    "from_state",
    "to_state",
    "cause",
    "ref",
    "user_id",
    "actor_id",
    "actor_name",
    "source",
    "self_reported",
    "context_id",
    "matched_by",
    "level",
    "color_temp",
)


def _migrate(conn: sqlite3.Connection, version: int) -> None:
    """Bring an older database up to SCHEMA_VERSION. Each step runs once."""
    if version < 2:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        if "matched_by" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN matched_by TEXT")
    if version < 3:
        # Room filters use entity ids, and the daily prune can scan. These two
        # indexes cost about 70 bytes a row for little gain.
        conn.execute("DROP INDEX IF EXISTS idx_events_area")
        conn.execute("DROP INDEX IF EXISTS idx_events_ts")
    if version < 4:
        # How much a light, fan or cover was on (0-100). Home Assistant stopped
        # recording light attributes in 2024.8, so this is the only record.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        if "level" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN level INTEGER")
        # A light's colour temperature in kelvin, for the same reason.
        if "color_temp" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN color_temp INTEGER")


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ts": row["ts"],
        "entity_id": row["entity_id"],
        "area_id": row["area_id"],
        "from": row["from_state"],
        "to": row["to_state"],
        "cause": row["cause"],
        "ref": row["ref"],
        "user_id": row["user_id"],
        "actor_id": row["actor_id"],
        "actor_name": row["actor_name"],
        "source": row["source"],
        "self_reported": bool(row["self_reported"]),
        "matched_by": row["matched_by"],
        "context_id": row["context_id"],
        "level": row["level"] if "level" in row.keys() else None,
        "color_temp": row["color_temp"] if "color_temp" in row.keys() else None,
    }


def _event_to_params(event: dict[str, Any]) -> tuple:
    return (
        float(event["ts"]),
        event["entity_id"],
        event.get("area_id"),
        event.get("from"),
        event.get("to"),
        event["cause"],
        event.get("ref"),
        event.get("user_id"),
        event.get("actor_id"),
        event.get("actor_name"),
        event.get("source"),
        1 if event.get("self_reported") else 0,
        event.get("context_id"),
        event.get("matched_by"),
        event.get("level"),
        event.get("color_temp"),
    )


class ActivityStore:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # --- open and close -----------------------------------------------------

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            try:
                self._conn = self._connect()
            except sqlite3.DatabaseError as err:
                self._move_damaged_file(err)
                self._conn = self._connect()

    def _connect(self) -> sqlite3.Connection:
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        conn = sqlite3.connect(self._path, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                # A newer version of the integration made this file. Do not touch it.
                raise sqlite3.DatabaseError(f"database schema {version} is newer than {SCHEMA_VERSION}")
            if version == 0:
                conn.executescript(_SCHEMA)
            else:
                _migrate(conn, version)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
            conn.execute("SELECT count(*) FROM events").fetchone()
        except Exception:
            conn.close()
            raise
        return conn

    def _move_damaged_file(self, err: Exception) -> None:
        target = f"{self._path}.damaged-{int(time.time())}"
        _LOGGER.error("[ACTIVITY] Database could not be opened (%s). Moving it to %s", err, target)
        for suffix in ("", "-wal", "-shm"):
            try:
                os.replace(self._path + suffix, target + suffix)
            except FileNotFoundError:
                pass
        self._remove_old_damaged_files()

    def _remove_old_damaged_files(self) -> None:
        directory = os.path.dirname(self._path) or "."
        prefix = os.path.basename(self._path) + ".damaged-"
        stamps = sorted(
            {
                name[len(prefix):].split("-")[0]
                for name in os.listdir(directory)
                if name.startswith(prefix) and name[len(prefix):].split("-")[0].isdigit()
            },
            key=int,
            reverse=True,
        )
        for stamp in stamps[KEEP_DAMAGED_FILES:]:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(os.path.join(directory, prefix + stamp + suffix))
                except FileNotFoundError:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("store is not open")
        return self._conn

    # --- write --------------------------------------------------------------

    def insert_many(self, events: Iterable[dict[str, Any]]) -> int:
        rows = [_event_to_params(e) for e in events]
        if not rows:
            return 0
        placeholders = ",".join("?" for _ in _COLUMNS)
        sql = f"INSERT INTO events ({','.join(_COLUMNS)}) VALUES ({placeholders})"
        with self._lock:
            db = self._db()
            with db:  # one transaction for the whole batch
                db.executemany(sql, rows)
        return len(rows)

    def prune(
        self,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_rows: int = DEFAULT_MAX_ROWS,
        now: float | None = None,
    ) -> int:
        """Delete events older than the retention, then the oldest above the size cap."""
        cutoff = (time.time() if now is None else now) - retention_days * 86400
        with self._lock:
            db = self._db()
            with db:
                deleted = db.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
                over = db.execute(
                    "DELETE FROM events WHERE id <= (SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?)",
                    (max_rows,),
                ).rowcount
        return deleted + over

    def clear(self) -> int:
        with self._lock:
            db = self._db()
            with db:
                return db.execute("DELETE FROM events").rowcount

    def clear_actor(self, actor_id: str) -> int:
        with self._lock:
            db = self._db()
            with db:
                return db.execute("DELETE FROM events WHERE actor_id = ?", (actor_id,)).rowcount

    # --- read ---------------------------------------------------------------

    def list(
        self,
        *,
        entity_id: str | None = None,
        entity_ids: list[str] | None = None,
        area_id: str | None = None,
        actor_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Newest first. Use the `id` of the last event as `before_id` for the next page."""
        limit = max(1, min(int(limit), MAX_LIST_LIMIT))
        where: list[str] = []
        params: list[Any] = []
        if entity_id is not None:
            where.append("entity_id = ?")
            params.append(entity_id)
        if entity_ids is not None:
            if not entity_ids:
                return []
            where.append(f"entity_id IN ({','.join('?' for _ in entity_ids)})")
            params.extend(entity_ids)
        if area_id is not None:
            where.append("area_id = ?")
            params.append(area_id)
        if actor_id is not None:
            where.append("actor_id = ?")
            params.append(actor_id)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if until is not None:
            where.append("ts <= ?")
            params.append(until)
        if before_id is not None:
            where.append("id < ?")
            params.append(before_id)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        sql = f"SELECT * FROM events{clause} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._db().execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        """Size and age of the history, for support and the app."""
        with self._lock:
            db = self._db()
            rows, oldest, newest = db.execute("SELECT count(*), min(ts), max(ts) FROM events").fetchone()
        size = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                size += os.path.getsize(self._path + suffix)
            except OSError:
                pass
        return {
            "rows": rows,
            "oldest_ts": oldest,
            "newest_ts": newest,
            "file_bytes": size,
            "max_rows": DEFAULT_MAX_ROWS,
            "retention_days": DEFAULT_RETENTION_DAYS,
        }

    def count(self) -> int:
        with self._lock:
            return self._db().execute("SELECT count(*) FROM events").fetchone()[0]
