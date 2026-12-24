"""Persistent state: the tracked rows and settings, in SQLite (/data/state/manager.sqlite3).

This is the single source of truth. aria2 keeps no state of its own: on start-up the
manager hands every unfinished download back to aria2 (see Manager.restore).
"""

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .upstream import Edition, ZimFile

# Stored statuses. "Queued" vs "Downloading" and "Update available" are not stored:
# they are derived for display from aria2 and from the upstream catalog.
DOWNLOADING = "downloading"  # handed to aria2 (active or waiting in aria2's queue)
PAUSED = "paused"
ERROR = "error"
INSTALLING = "installing"  # complete; being moved to zim/ and added to the library
SERVED = "served"
READY_TO_DELETE = "ready_to_delete"

STATUSES = (DOWNLOADING, PAUSED, ERROR, INSTALLING, SERVED, READY_TO_DELETE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project     TEXT NOT NULL,
    lang        TEXT NOT NULL,
    selection   TEXT NOT NULL,
    flavour     TEXT NOT NULL,
    version     TEXT NOT NULL,
    filename    TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL,
    gid         TEXT,
    total_bytes INTEGER,
    done_bytes  INTEGER,
    error       TEXT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL  -- JSON
);
"""


@dataclass(frozen=True)
class Row:
    id: int
    project: str
    lang: str
    selection: str
    flavour: str
    version: str
    filename: str
    status: str
    gid: str | None
    total_bytes: int | None
    error: str | None
    created_at: float
    updated_at: float
    done_bytes: int | None = None  # last known progress (aria2 forgets it while paused)

    @property
    def edition(self) -> Edition:
        return Edition(self.project, self.lang, self.selection, self.flavour)

    @property
    def book(self) -> str:
        """Dated book name used by kiwix-serve URLs: the file name without .zim."""
        return self.filename.removesuffix(".zim")


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(_SCHEMA)

    def add(self, zim: ZimFile, status: str, gid: str | None = None) -> Row:
        now = time.time()
        e = zim.edition
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO rows (project, lang, selection, flavour, version, filename,"
                " status, gid, total_bytes, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (e.project, e.lang, e.selection, e.flavour, zim.version, zim.filename,
                 status, gid, zim.approx_size, now, now),
            )
        return self.get(cursor.lastrowid)

    def get(self, row_id: int) -> Row | None:
        with self._lock:
            record = self._db.execute("SELECT * FROM rows WHERE id = ?", (row_id,)).fetchone()
        return Row(**dict(record)) if record else None

    def get_by_filename(self, filename: str) -> Row | None:
        with self._lock:
            record = self._db.execute(
                "SELECT * FROM rows WHERE filename = ?", (filename,)).fetchone()
        return Row(**dict(record)) if record else None

    def all(self) -> list[Row]:
        with self._lock:
            records = self._db.execute(
                "SELECT * FROM rows ORDER BY project, lang, selection, flavour, version"
            ).fetchall()
        return [Row(**dict(r)) for r in records]

    def with_status(self, *statuses: str) -> list[Row]:
        return [r for r in self.all() if r.status in statuses]

    def update(self, row_id: int, **fields) -> Row:
        allowed = {"status", "gid", "total_bytes", "done_bytes", "error"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"cannot update {unknown}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"unknown status {fields['status']}")
        fields["updated_at"] = time.time()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._lock:
            self._db.execute(f"UPDATE rows SET {assignments} WHERE id = ?",
                             (*fields.values(), row_id))
        return self.get(row_id)

    def delete(self, row_id: int) -> None:
        """Forget a row (the files on disk are not touched)."""
        with self._lock:
            self._db.execute("DELETE FROM rows WHERE id = ?", (row_id,))

    # --- server settings (see settings.py) ---------------------------------

    def settings(self) -> dict:
        with self._lock:
            records = self._db.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in records}

    def save_settings(self, values: dict) -> None:
        with self._lock:
            self._db.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [(key, json.dumps(value)) for key, value in values.items()])
