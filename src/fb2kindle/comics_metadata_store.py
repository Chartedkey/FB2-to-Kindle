"""Plan bounded metadata work and publish it against the current SQLite snapshot."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import time_ns
from uuid import uuid4

from . import comics_metadata
from .comics_catalog import Entry
from .comics_covers import RETRY_NS, Request
from .comics_index import METADATA_PARSER_VERSION, ComicsIndex, Source

BATCH_SIZE = 8
MAX_FIELDS_BYTES = 48 * 1024
ELIGIBLE_SOURCE = """
    s.active=1 AND s.verification='verified' AND s.identity_key<>''
    AND e.kind='cbz' AND e.format IN ('cbz','zip') AND e.present=1 AND e.seen_generation=s.applied_generation
    AND e.size_bytes IS NOT NULL AND e.modified_ns IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM json_each(s.scan_errors) x WHERE x.value=e.relative_path)
"""


@dataclass(frozen=True)
class Job:
    sequence: int
    request: Request
    generation: int
    applied_generation: int
    previous_attempt: str | None


@dataclass(frozen=True)
class Record:
    state: str
    fields: dict
    member: str | None = None
    current: bool = False


class MetadataStore:
    def __init__(self, path: Path):
        self.index = ComicsIndex(path)

    def plan(self, *, ids=None, after=0, blocked=(), retry_dates=None) -> list[Job]:
        if ids is not None and not ids:
            return []
        cutoff = time_ns() - RETRY_NS
        retry = [(source, date) for source, date in (retry_dates or {}).items() if date > cutoff]
        when = " ".join("WHEN ? THEN ?" for _ in retry)
        deadline = f"CASE s.id {when} ELSE ? END" if when else "?"
        params = [METADATA_PARSER_VERSION, *(value for pair in retry for value in pair), cutoff]
        conditions = [ELIGIBLE_SOURCE, f"""(
            m.entry_id IS NULL OR m.attempted_size<>e.size_bytes OR m.attempted_mtime_ns<>e.modified_ns
            OR m.parser_version<>?
            OR (m.state IN ('invalid','temporary') AND m.attempted_ns<{deadline})
        )"""]
        if blocked:
            conditions.append("s.id NOT IN (" + ",".join("?" for _ in blocked) + ")")
            params.extend(blocked)
        if ids is not None:
            conditions.append("e.id IN (" + ",".join("?" for _ in ids) + ")")
            params.extend(ids)
            order = "instr(?, '|' || e.id || '|')"
            params.append("|" + "|".join(ids) + "|")
        else:
            conditions.append("e.rowid>?")
            params.append(after)
            order = "e.rowid"
        params.append(BATCH_SIZE)
        with self.index._connection() as db:
            rows = db.execute(f"""
                SELECT e.rowid AS sequence, e.id AS entry_id, e.relative_path, e.size_bytes, e.modified_ns,
                       e.format, s.*, m.attempt_id
                FROM entries e JOIN sources s ON s.id=e.source_id
                LEFT JOIN comicinfo m ON m.entry_id=e.id
                WHERE {" AND ".join(conditions)}
                ORDER BY {order} LIMIT ?
            """, params).fetchall()
        jobs = []
        for row in rows:
            source = Source(row["id"], row["root"], row["scan_result"], row["name"], row["kind"],
                            True, row["scanned_at_ns"], 0, row["resolved_key"], row["volume_path"],
                            row["identity_key"], row["verification"])
            entry = Entry(Path(row["relative_path"]), False, row["size_bytes"], row["modified_ns"], row["entry_id"],
                          format=row["format"])
            jobs.append(Job(row["sequence"], Request(source, entry), row["generation"],
                            row["applied_generation"], row["attempt_id"]))
        return jobs

    def _matches(self, db, job):
        source, entry = job.request.source, job.request.entry
        return db.execute(f"""
            SELECT 1 FROM entries e JOIN sources s ON s.id=e.source_id
            LEFT JOIN comicinfo m ON m.entry_id=e.id
            WHERE {ELIGIBLE_SOURCE} AND e.id=? AND e.relative_path=? AND e.size_bytes=? AND e.modified_ns=?
                  AND s.id=? AND s.root=? AND s.identity_key=? AND s.volume_path=? AND s.generation=?
                  AND s.applied_generation=? AND m.attempt_id IS ?
        """, (entry.id, entry.path.as_posix(), entry.size, entry.modified_ns,
              source.id, source.root, source.identity_key, source.volume_path, job.generation,
              job.applied_generation, job.previous_attempt)).fetchone() is not None

    def process(self, job: Job, cancelled: Event) -> comics_metadata.Parsed | None:
        if cancelled.is_set():
            return None
        with self.index._connection() as db:
            if not self._matches(db, job):
                return None
        result = comics_metadata.read(job.request, cancelled)
        return self._publish(job, result, cancelled)

    def _publish(self, job, result, cancelled):
        if cancelled.is_set():
            return None
        fields = json.dumps(result.fields, ensure_ascii=False, separators=(",", ":"))
        if len(fields.encode("utf-8")) > MAX_FIELDS_BYTES:
            result = comics_metadata.Parsed("invalid")
            fields = "{}"
        current = result.state in ("ok", "missing")
        entry = job.request.entry
        with self.index._connection(write=True) as db:
            if cancelled.is_set() or not self._matches(db, job):
                return None
            db.execute("""
                INSERT INTO comicinfo (
                    entry_id, attempt_id, attempted_size, attempted_mtime_ns, parser_version,
                    attempted_ns, state, title, fields, xml_member, result_size, result_mtime_ns, result_parser
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(entry_id) DO UPDATE SET
                    attempt_id=excluded.attempt_id, attempted_size=excluded.attempted_size,
                    attempted_mtime_ns=excluded.attempted_mtime_ns, parser_version=excluded.parser_version,
                    attempted_ns=excluded.attempted_ns, state=excluded.state,
                    title=CASE WHEN excluded.result_parser IS NOT NULL THEN excluded.title ELSE comicinfo.title END,
                    fields=CASE WHEN excluded.result_parser IS NOT NULL THEN excluded.fields ELSE comicinfo.fields END,
                    xml_member=CASE WHEN excluded.result_parser IS NOT NULL THEN excluded.xml_member
                                    ELSE comicinfo.xml_member END,
                    result_size=coalesce(excluded.result_size, comicinfo.result_size),
                    result_mtime_ns=coalesce(excluded.result_mtime_ns, comicinfo.result_mtime_ns),
                    result_parser=coalesce(excluded.result_parser, comicinfo.result_parser)
            """, (entry.id, uuid4().hex, entry.size, entry.modified_ns, METADATA_PARSER_VERSION, time_ns(),
                  result.state, result.fields.get("Title"), fields if current else None,
                  result.member if current else None, entry.size if current else None,
                  entry.modified_ns if current else None, METADATA_PARSER_VERSION if current else None))
            if cancelled.is_set():
                db.rollback()
                return None
            db.commit()
        return result

    def details(self, entry_id: str) -> Record:
        with self.index._connection() as db:
            row = db.execute("""
                SELECT e.size_bytes, e.modified_ns, m.* FROM entries e
                JOIN comicinfo m ON m.entry_id=e.id WHERE e.id=?
            """, (entry_id,)).fetchone()
        if row is None:
            return Record("pending", {})
        revision = (row["size_bytes"], row["modified_ns"], METADATA_PARSER_VERSION)
        attempted = (row["attempted_size"], row["attempted_mtime_ns"], row["parser_version"])
        saved = (row["result_size"], row["result_mtime_ns"], row["result_parser"])
        state = row["state"] if revision == attempted else "pending"
        return Record(state, json.loads(row["fields"] or "{}"), row["xml_member"],
                      revision == saved and state in ("ok", "missing"))
