"""Постоянный SQLite-индекс физических записей каталога комиксов."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event, Lock
from uuid import uuid4

from . import comics_catalog, comics_locations
from .comics_catalog import ROOT, Availability, Catalog, Entry, sort_key
from .comics_locations import Location

SCHEMA_VERSION = 5
METADATA_PARSER_VERSION = 1
SOURCE_TYPES = {"comics": "Комиксы", "manga": "Манга", "mixed": "Смешанная коллекция"}
APPLICATION_ID = 0x46424349  # FBCI
_INITIALIZE_LOCK = Lock()


class UnsupportedIndex(ValueError):
    """Файл индекса существует, но его формат не поддерживается."""


class SourceError(ValueError):
    """Источник не может быть безопасно подключён или обновлён."""


@dataclass(frozen=True)
class Source:
    id: str
    root: str
    scan_result: str
    name: str
    kind: str
    active: bool
    scanned_at_ns: int | None
    file_count: int
    resolved_key: str
    volume_path: str
    identity_key: str
    verification: str


@dataclass(frozen=True)
class Snapshot:
    source: Source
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
                    elif application != APPLICATION_ID or version not in (1, 2, 3, 4, SCHEMA_VERSION):
                        raise UnsupportedIndex("Неизвестный формат или версия базы comics.sqlite3.")
                    if create and db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("Повреждена база comics.sqlite3.")
                    if version in (1, 2, 3, 4):
                        if not create:
                            raise UnsupportedIndex("Откройте вкладку для обновления версии базы comics.sqlite3.")
                        self._backup()
                        self._migrate(db, version)
                        db.commit()
                        db.execute("BEGIN IMMEDIATE")
                    yield db
            finally:
                db.close()

    def _backup(self):
        # A separate reader copies the committed snapshot while this writer
        # holds a reserved lock, before any schema change is made.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as original:
            version, = original.execute("PRAGMA user_version").fetchone()
            next_schema = max(3, version + 1)
            with tempfile.NamedTemporaryFile(dir=self.path.parent,
                                             prefix=f"{self.path.stem}.before-v{next_schema}-",
                                             suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
            try:
                with closing(sqlite3.connect(temporary)) as backup:
                    original.backup(backup)
                temporary.replace(temporary.with_suffix(".sqlite3"))
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _migrate(db, version):
        if version < 3:
            ComicsIndex._migrate_sources(db, version)
        if version < 4:
            ComicsIndex._create_metadata(db)
        db.execute("ALTER TABLE entries ADD COLUMN format TEXT NOT NULL DEFAULT 'cbz'")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _migrate_sources(db, version):
        if version == 1:
            db.execute("ALTER TABLE sources ADD COLUMN applied_generation INTEGER")
        db.execute("DROP INDEX one_active_source")
        for column in (
            "name TEXT NOT NULL DEFAULT ''",
            "kind TEXT NOT NULL DEFAULT 'mixed' CHECK (kind IN ('comics', 'manga', 'mixed'))",
            "resolved_key TEXT NOT NULL DEFAULT ''",
            "volume_path TEXT NOT NULL DEFAULT ''",
            "identity_key TEXT NOT NULL DEFAULT ''",
            "verification TEXT NOT NULL DEFAULT 'unverified'",
        ):
            db.execute(f"ALTER TABLE sources ADD COLUMN {column}")
        db.executemany("UPDATE sources SET name=? WHERE id=?",
                       ((Path(row["root"]).name or row["root"], row["id"])
                        for row in db.execute("SELECT id, root FROM sources").fetchall()))
        # No probe can prove that a newly mounted volume produced a legacy snapshot.
        db.execute("""
            UPDATE sources SET verification='confirmation'
            WHERE scan_result<>'never' OR EXISTS(SELECT 1 FROM entries WHERE source_id=sources.id)
        """)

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
                scan_errors TEXT NOT NULL DEFAULT '[]',
                applied_generation INTEGER,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'mixed' CHECK (kind IN ('comics', 'manga', 'mixed')),
                resolved_key TEXT NOT NULL DEFAULT '',
                volume_path TEXT NOT NULL DEFAULT '',
                identity_key TEXT NOT NULL DEFAULT '',
                verification TEXT NOT NULL DEFAULT 'unverified'
            )
        """)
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
                format TEXT NOT NULL DEFAULT 'cbz',
                UNIQUE (source_id, relative_path, kind)
            )
        """)
        db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        ComicsIndex._create_metadata(db)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _create_metadata(db):
        db.execute("""
            CREATE TABLE comicinfo (
                entry_id TEXT PRIMARY KEY NOT NULL REFERENCES entries(id),
                attempt_id TEXT NOT NULL,
                attempted_size INTEGER NOT NULL,
                attempted_mtime_ns INTEGER NOT NULL,
                parser_version INTEGER NOT NULL,
                attempted_ns INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('ok','missing','invalid','temporary')),
                title TEXT,
                fields TEXT,
                xml_member TEXT,
                result_size INTEGER,
                result_mtime_ns INTEGER,
                result_parser INTEGER
            )
        """)

    def initialize(self, legacy_root: str, cancelled: Event) -> list[Snapshot]:
        """Import comics_root only into an empty index, including disabled rows."""
        with self._connection(write=True, create=True) as db:
            if legacy_root and not cancelled.is_set() and not db.execute("SELECT 1 FROM sources LIMIT 1").fetchone():
                self._insert_source(db, os.path.abspath(legacy_root))
                if cancelled.is_set():
                    db.rollback()
        return self.read_all()

    @staticmethod
    def _insert_source(db, root: str, location: Location | None = None) -> str:
        source_id = uuid4().hex
        db.execute("INSERT INTO sources (id,root,root_key,active,name) VALUES (?,?,?,1,?)",
                   (source_id, root, comics_locations.path_key(root), Path(root).name or root))
        if location:
            ComicsIndex._save_identity(db, source_id, location)
        return source_id

    @staticmethod
    def _save_identity(db, source_id: str, location: Location):
        db.execute("""
            UPDATE sources SET resolved_key=?, volume_path=?, identity_key=?, verification='verified' WHERE id=?
        """, (location.resolved, location.volume_path, location.identity, source_id))

    @staticmethod
    def _probe(root: str) -> tuple[Location | None, str]:
        try:
            location = comics_locations.locate(root)
        except (OSError, ValueError, RuntimeError):
            return None, "offline"
        return location, "verified" if location.identity else "unverified"

    @staticmethod
    def _matches(source: Source, location: Location | None, state: str) -> str:
        if state != "verified":
            return state
        return "verified" if location and location.identity == source.identity_key else "mismatch"

    def _unbound_paths(self, source_id: str | None, *, active_only: bool) -> dict[str, Location | None]:
        with self._connection() as db:
            rows = db.execute("SELECT * FROM sources WHERE identity_key=''").fetchall()
        return {row["id"]: self._probe(row["root"])[0] for row in rows
                if row["id"] != source_id and (row["active"] or not active_only)}

    @staticmethod
    def _check_overlap(db, source_id, root, location, unbound, *, active_only):
        key = comics_locations.path_key(root)
        for row in db.execute("SELECT * FROM sources"):
            if row["id"] == source_id or (active_only and not row["active"]):
                continue
            saved_key = comics_locations.path_key(row["root"])
            other = unbound.get(row["id"])
            other_resolved = row["resolved_key"] or (other.resolved if other else "")
            other_volume = row["volume_path"] or (other.volume_path if other else "")
            other_identity = row["identity_key"] or (other.identity if other else "")
            aliases = (key, location.resolved)
            if (any(comics_locations.overlaps(left, right) for left in aliases
                    for right in (saved_key, other_resolved) if left and right)
                    or (location.volume_path and other_volume
                        and comics_locations.overlaps(location.volume_path, other_volume))
                    or (other_identity and other_identity == location.identity)):
                raise SourceError(f"Папка уже подключена или перекрывается с источником «{row['name']}».")
            # An inactive unbound source reserves its known paths but cannot overlap in use.
            if row["active"] and not other_identity:
                raise SourceError(f"Не удалось исключить пересечение с источником «{row['name']}».")

    def add(self, folder: str, cancelled: Event) -> Snapshot | None:
        root = os.path.abspath(folder)
        location, state = self._probe(root)
        if state == "offline":
            raise SourceError("Папка недоступна. Проверьте, открывается ли она в Проводнике.")
        if state != "verified":
            raise SourceError("Система не вернула идентификатор папки или её носителя.")
        unbound = self._unbound_paths(None, active_only=False)
        with self._connection(write=True) as db:
            self._check_overlap(db, None, root, location, unbound, active_only=False)
            if cancelled.is_set():
                return None
            source_id = self._insert_source(db, root, location)
        return self.read(source_id)

    def update(self, source_id: str, *, name: str, kind: str, cancelled: Event) -> Snapshot:
        if not name.strip() or kind not in SOURCE_TYPES:
            raise SourceError("Укажите название и тип источника.")
        with self._connection(write=True) as db:
            if not cancelled.is_set():
                db.execute("UPDATE sources SET name=?, kind=? WHERE id=?", (name.strip(), kind, source_id))
        return self.read(source_id)

    def set_active(self, source_id: str, active: bool, cancelled: Event) -> Snapshot:
        if cancelled.is_set():
            return self.read(source_id)
        if active:
            source = self.read(source_id).source
            if not source.identity_key:
                raise SourceError("Сначала подтвердите носитель источника.")
            unbound = self._unbound_paths(source_id, active_only=True)
            location, state = self._probe(source.root)
            verification = self._matches(source, location, state)
            if verification == "mismatch":
                raise SourceError("Обнаружен другой носитель. Включение источника отклонено.")
            if verification != "verified":
                raise SourceError("Не удалось подтвердить носитель перед включением источника.")
        with self._connection(write=True) as db:
            if not cancelled.is_set():
                if active:
                    # Check the current active set under the lock after probing the disk.
                    self._check_overlap(db, source_id, source.root, location, unbound, active_only=True)
                db.execute("UPDATE sources SET active=?, generation=generation+1 WHERE id=? AND active<>?",
                           (active, source_id, active))
        return self.read(source_id)

    def confirm(self, source_id: str, cancelled: Event) -> Snapshot:
        source = self.read(source_id).source
        if self._bind(source, cancelled) != "verified" and not cancelled.is_set():
            raise SourceError("Не удалось подтвердить прежнюю папку и её носитель.")
        return self.read(source_id)

    def _bind(self, source: Source, cancelled: Event, generation: int | None = None) -> str:
        location, state = self._probe(source.root)
        if state != "verified":
            return state
        unbound = self._unbound_paths(source.id, active_only=True)
        with self._connection(write=True) as db:
            row = db.execute("SELECT identity_key, generation, active FROM sources WHERE id=?", (source.id,)).fetchone()
            if cancelled.is_set() or (generation is not None and
                                      (not row["active"] or row["generation"] != generation)):
                return "unverified"
            if row["identity_key"]:
                return "verified" if row["identity_key"] == location.identity else "mismatch"
            self._check_overlap(db, source.id, source.root, location, unbound, active_only=True)
            self._save_identity(db, source.id, location)
            # A confirmed binding still needs a fresh scan of any legacy entries.
            if source.verification == "confirmation":
                db.execute("UPDATE sources SET verification='unverified' WHERE id=?", (source.id,))
        return "verified"

    def read(self, source_id: str) -> Snapshot:
        with self._connection() as db:
            row = db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
            if row is None:
                raise SourceError("Источник не найден.")
            return self._snapshot(db, row)

    def read_all(self) -> list[Snapshot]:
        with self._connection() as db:
            return [self._snapshot(db, row) for row in db.execute("SELECT * FROM sources ORDER BY rowid")]

    @staticmethod
    def _snapshot(db, row) -> Snapshot:
        count = db.execute("SELECT COUNT(*) FROM entries WHERE source_id=? AND present=1 AND (kind='cbz' OR format='pages')",
                           (row["id"],)).fetchone()[0]
        source = Source(row["id"], row["root"], row["scan_result"], row["name"], row["kind"], bool(row["active"]),
                        row["scanned_at_ns"], count, row["resolved_key"], row["volume_path"],
                        row["identity_key"], row["verification"])
        errors = {Path(path) for path in json.loads(row["scan_errors"])}
        catalog = Catalog(folders={ROOT: []}, inaccessible=errors)
        applied = row["applied_generation"]
        if not source.active:
            return Snapshot(source, catalog)
        for record in db.execute("""
                SELECT e.*, m.title AS metadata_title,
                       json_extract(m.fields, '$.Number') AS metadata_number,
                       CASE WHEN json_extract(m.fields, '$.LanguageISO.status')='declared'
                           THEN json_extract(m.fields, '$.LanguageISO.code') END AS metadata_language
                FROM entries e
                LEFT JOIN comicinfo m ON m.entry_id=e.id AND m.state='ok'
                    AND m.result_size=e.size_bytes AND m.result_mtime_ns=e.modified_ns AND m.result_parser=?
                WHERE e.source_id=?
                """, (METADATA_PARSER_VERSION, source.id)):
            path = Path(record["relative_path"])
            is_folder = record["kind"] == "folder" and record["format"] != "pages"
            present = bool(record["present"])
            if not present and (path == ROOT or record["format"] == "zip"):
                continue
            # Schema 1 cannot identify which records a partial scan confirmed.
            confirmed = record["seen_generation"] == applied if applied is not None else source.scan_result == "complete"
            availability = Availability.LAST_KNOWN
            if confirmed and source.verification == "verified" and path not in errors:
                availability = Availability.PRESENT if present else Availability.ABSENT
            entry = Entry(path, is_folder, record["size_bytes"], record["modified_ns"], record["id"],
                          availability, present, record["format"])
            if record["metadata_title"] and present:
                catalog.metadata_titles[entry.id] = record["metadata_title"]
            if present and (record["metadata_number"] or record["metadata_language"]):
                catalog.release_facts[entry.id] = comics_catalog.ReleaseFacts(
                    record["metadata_number"] or "", record["metadata_language"] or "")
            catalog.folders.setdefault(path.parent, []).append(entry)
            if is_folder:
                catalog.folders.setdefault(path, [])
        for entries in catalog.folders.values():
            entries.sort(key=sort_key)
        catalog.summarize()
        return Snapshot(source, catalog)

    def refresh(self, source: Source, cancelled: Event) -> Snapshot:
        generation = self.start_scan(source, cancelled)
        if generation is None:
            return self.read(source.id)
        if not source.identity_key and source.verification != "confirmation":
            state = self._bind(source, cancelled, generation)
            if state == "verified":
                source = self.read(source.id).source
        else:
            state = source.verification if not source.identity_key else "verified"
        if state == "verified":
            state = self._matches(source, *self._probe(source.root))
        catalog = Catalog()
        if state == "verified":
            try:
                root = comics_locations.windows_unc_path(source.volume_path) or source.root
                catalog = comics_catalog.scan(Path(root), cancelled)
                self._filter_image_zips(replace(source, verification=state), catalog, cancelled)
            except (OSError, ValueError):
                catalog = Catalog(inaccessible={ROOT})
        self.finish_scan(source, generation, catalog, cancelled, verification=state)
        return self.read(source.id)

    @staticmethod
    def _filter_image_zips(source, catalog, cancelled):
        from .comics_covers import is_image_zip, Request

        for children in catalog.folders.values():
            kept = []
            for child in children:
                if cancelled.is_set():
                    return
                status = is_image_zip(Request(source, child)) if child.format == "zip" else True
                if status:
                    kept.append(child)
                elif status is None:
                    catalog.inaccessible.add(child.path)
            children[:] = kept

    def start_scan(self, source: Source, cancelled: Event) -> int | None:
        with self._connection(write=True) as db:
            if cancelled.is_set():
                return None
            row = db.execute("""
                UPDATE sources SET generation=generation+1 WHERE id=? AND active=1 RETURNING generation
            """, (source.id,)).fetchone()
            return row[0] if row else None

    def finish_scan(self, source: Source, generation: int, catalog: Catalog, cancelled: Event,
                    *, verification="verified") -> bool:
        if cancelled.is_set():
            return False
        # Verify again after filesystem traversal, before taking SQLite's writer lock.
        if verification == "verified":
            verification = self._matches(source, *self._probe(source.root))
        with self._connection(write=True) as db:
            current = db.execute("SELECT generation FROM sources WHERE id=? AND active=1", (source.id,)).fetchone()
            if cancelled.is_set() or not current or current[0] != generation:
                return False
            errors = catalog.inaccessible
            if verification != "verified":
                errors = {ROOT}
                result = "unavailable"
            elif ROOT in errors and not catalog.root_accessible:
                result = "unavailable"
            else:
                result = "partial" if errors else "complete"
            if result != "unavailable":
                entries = (
                    (uuid4().hex, source.id, entry.path.as_posix(),
                     "folder" if entry.is_folder or entry.format == "pages" else "cbz",
                     entry.title, entry.size, entry.modified_ns, generation, entry.format)
                    for children in catalog.folders.values() for entry in children
                )
                db.executemany("""
                    INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(source_id, relative_path, kind) DO UPDATE SET
                        title=excluded.title, size_bytes=excluded.size_bytes, modified_ns=excluded.modified_ns,
                        present=1, seen_generation=excluded.seen_generation, format=excluded.format
                """, entries)
                if result == "complete":
                    db.execute("UPDATE entries SET present=0, seen_generation=? WHERE source_id=? AND seen_generation<>?",
                               (generation, source.id, generation))
                else:
                    self._mark_missing_in_completed_folders(db, source.id, generation, catalog)
            db.execute("""
                UPDATE sources SET scan_result=?, scanned_at_ns=?, scan_errors=?, applied_generation=?, verification=?
                WHERE id=?
            """, (result, time.time_ns(), json.dumps(sorted(path.as_posix() for path in errors)),
                  generation, verification, source.id))
            if cancelled.is_set():
                db.rollback()
                return False
            # This decision enters commit. SQLite still owns the writer lock.
            db.commit()
            return True

    @staticmethod
    def _mark_missing_in_completed_folders(db, source_id, generation, catalog):
        rows = db.execute("SELECT id, relative_path FROM entries WHERE source_id=? AND seen_generation<>?",
                          (source_id, generation))
        missing = []
        for row in rows:
            path = Path(row["relative_path"])
            if path in catalog.inaccessible:
                continue
            # A completed ancestor can also confirm that a whole branch is gone.
            ancestor = next((parent for parent in path.parents if parent in catalog.folders), None)
            if ancestor in catalog.completed_folders:
                missing.append((generation, row["id"]))
        db.executemany("UPDATE entries SET present=0, seen_generation=? WHERE id=?", missing)
