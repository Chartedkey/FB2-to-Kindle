"""Постоянный SQLite-индекс физических записей каталога комиксов."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from uuid import uuid4

from .comics_catalog import ROOT, Catalog, Entry, sort_key

SCHEMA_VERSION = 1
APPLICATION_ID = 0x46424349  # FBCI
_INITIALIZE_LOCK = Lock()


class UnsupportedIndex(ValueError):
    """Файл индекса существует, но его формат не поддерживается."""


@dataclass(frozen=True)
class Source:
    id: str
    root: str
    scan_result: str


@dataclass(frozen=True)
class Snapshot:
    source: Source | None
    catalog: Catalog


class ComicsIndex:
    def __init__(self, path: Path):
        self.path = path.absolute()

    @contextmanager
    def _connection(self, *, write=False, create=False):
        # sqlite3 can expose the new, empty file before its first commit.
        # Serialize first opens in this process without treating old empty files as new.
        with _INITIALIZE_LOCK if create else nullcontext():
            existed = self.path.exists()
            db = sqlite3.connect(self.path.as_uri() + ("?mode=rwc" if create else "?mode=rw"), uri=True)
            try:
                db.row_factory = sqlite3.Row
                with db:
                    db.execute("PRAGMA foreign_keys = ON")
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    application = db.execute("PRAGMA application_id").fetchone()[0]
                    if not existed and create and version == application == 0:
                        self._create(db)
                        # A cancelled source selection must not roll back the schema.
                        db.commit()
                        db.execute("BEGIN IMMEDIATE")
                    elif version != SCHEMA_VERSION or application != APPLICATION_ID:
                        raise UnsupportedIndex("Неизвестный формат или версия базы comics.sqlite3.")
                    if create and db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("Повреждена база comics.sqlite3.")
                    yield db
            finally:
                db.close()

    @staticmethod
    def _create(db):
        db.execute("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY NOT NULL,
                root TEXT NOT NULL,
                root_key TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1)),
                generation INTEGER NOT NULL DEFAULT 0,
                scan_result TEXT NOT NULL DEFAULT 'never'
                    CHECK (scan_result IN ('never', 'complete', 'partial', 'unavailable')),
                scanned_at_ns INTEGER,
                scan_errors TEXT NOT NULL DEFAULT '[]'
            )
        """)
        db.execute("CREATE UNIQUE INDEX one_active_source ON sources(active) WHERE active = 1")
        db.execute("""
            CREATE TABLE entries (
                id TEXT PRIMARY KEY NOT NULL,
                source_id TEXT NOT NULL REFERENCES sources(id),
                relative_path TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('folder', 'cbz')),
                title TEXT NOT NULL,
                size_bytes INTEGER,
                modified_ns INTEGER,
                present INTEGER NOT NULL CHECK (present IN (0, 1)),
                seen_generation INTEGER NOT NULL,
                UNIQUE (source_id, relative_path, kind)
            )
        """)
        db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def select(self, legacy_root: str, folder: str | None, cancelled: Event) -> Snapshot:
        """Мигрирует старую настройку только при отсутствии активного источника."""
        with self._connection(write=True, create=True) as db:
            if folder or (legacy_root and not db.execute("SELECT 1 FROM sources WHERE active=1").fetchone()):
                root = os.path.abspath(folder or legacy_root)
                key = os.path.normcase(root)
                if not cancelled.is_set():
                    db.execute("UPDATE sources SET active=0, generation=generation+1 WHERE active=1 AND root_key<>?",
                               (key,))
                    db.execute("""
                        INSERT INTO sources (id, root, root_key, active) VALUES (?, ?, ?, 1)
                        ON CONFLICT(root_key) DO UPDATE SET active=1, generation=generation+1
                    """, (uuid4().hex, root, key))
                if cancelled.is_set():
                    db.rollback()
                    return Snapshot(None, Catalog())
        return self.read()

    def read(self) -> Snapshot:
        with self._connection() as db:
            row = db.execute("SELECT * FROM sources WHERE active=1").fetchone()
            if not row:
                return Snapshot(None, Catalog())
            source = Source(row["id"], row["root"], row["scan_result"])
            errors = {Path(path) for path in json.loads(row["scan_errors"])}
            catalog = Catalog(folders={ROOT: []}, inaccessible=errors)
            for record in db.execute("SELECT * FROM entries WHERE source_id=?", (source.id,)):
                path = Path(record["relative_path"])
                is_folder = record["kind"] == "folder"
                available = bool(record["present"]) and path not in errors and errors.isdisjoint(path.parents)
                entry = Entry(path, is_folder, record["size_bytes"], record["modified_ns"], record["id"], available)
                catalog.folders.setdefault(path.parent, []).append(entry)
                if is_folder:
                    catalog.folders.setdefault(path, [])
            for entries in catalog.folders.values():
                entries.sort(key=sort_key)
            return Snapshot(source, catalog)

    def start_scan(self, source: Source, cancelled: Event) -> int | None:
        with self._connection(write=True) as db:
            if cancelled.is_set():
                return None
            row = db.execute("""
                UPDATE sources SET generation=generation+1 WHERE id=? AND active=1 RETURNING generation
            """, (source.id,)).fetchone()
            return row[0] if row else None

    def finish_scan(self, source: Source, generation: int, catalog: Catalog, cancelled: Event) -> bool:
        with self._connection(write=True) as db:
            current = db.execute("SELECT generation FROM sources WHERE id=? AND active=1", (source.id,)).fetchone()
            if cancelled.is_set() or not current or current[0] != generation:
                return False
            errors = catalog.inaccessible
            result = "unavailable" if ROOT in errors else "partial" if errors else "complete"
            if result != "unavailable":
                entries = (
                    (uuid4().hex, source.id, entry.path.as_posix(), "folder" if entry.is_folder else "cbz",
                     entry.title, entry.size, entry.modified_ns, generation)
                    for children in catalog.folders.values() for entry in children
                )
                db.executemany("""
                    INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(source_id, relative_path, kind) DO UPDATE SET
                        title=excluded.title, size_bytes=excluded.size_bytes, modified_ns=excluded.modified_ns,
                        present=1, seen_generation=excluded.seen_generation
                """, entries)
                if result == "complete":
                    db.execute("UPDATE entries SET present=0 WHERE source_id=? AND present=1 AND seen_generation<>?",
                               (source.id, generation))
            db.execute("UPDATE sources SET scan_result=?, scanned_at_ns=?, scan_errors=? WHERE id=?",
                       (result, time.time_ns(), json.dumps(sorted(path.as_posix() for path in errors)), source.id))
            if cancelled.is_set():
                db.rollback()
                return False
            return True
