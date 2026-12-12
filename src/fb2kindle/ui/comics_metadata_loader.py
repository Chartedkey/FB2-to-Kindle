"""Schedule small ComicInfo batches using the covers' shared worker limit."""

from collections import OrderedDict
from queue import Empty, SimpleQueue
from threading import Event

from PySide6.QtCore import QObject, QTimer, Signal

from .. import core
from ..comics_catalog import ReleaseFacts
from ..comics_metadata_store import BATCH_SIZE, MetadataStore

VISIBLE_LIMIT = 128
LOOKAHEAD = 128
IDLE_MS = 60_000
POLL_MS = 35


class MetadataLoader(QObject):
    changed = Signal(object, str, object, str, object)

    def __init__(self, view, covers):
        super().__init__(view)
        self.covers = covers
        self.store = MetadataStore(core.data_dir() / "comics.sqlite3")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._pump)
        self.cancelled = Event()
        self.rows = []
        self.blocked = ()
        self.results = SimpleQueue()
        self.visible = OrderedDict()
        self.asked = OrderedDict()
        self.pending = False
        self.cursor = 0
        self.after = 0
        self.carry = ()
        self.eligible = False
        self.closed = False

    def reset(self, rows, blocked, eligible):
        if self.closed:
            return
        self.cancelled.set()
        self.cancelled = Event()
        self.rows = rows
        self.blocked = tuple(blocked)
        self.eligible = eligible
        self.visible.clear()
        self.asked.clear()
        self.cursor = self.after = 0
        self.carry = ()
        self.covers.metadata_waiting = False
        if eligible or self.pending:
            self.timer.start(POLL_MS)
        else:
            self.timer.stop()

    def prioritize(self, row):
        if not (self.eligible and 0 <= row < len(self.rows)) or row in self.asked or self.timer.interval() != POLL_MS:
            return
        entry = self._candidate(row)
        if entry:
            self.visible[row] = entry
            if len(self.visible) > VISIBLE_LIMIT:
                self.visible.popitem(last=False)

    def _candidate(self, row):
        card = self.rows[row]
        if (not card.entry.is_folder and card.entry.available and card.entry.id
                and card.source.verification == "verified" and card.source.id not in self.blocked):
            return card.entry.id
        return None

    def _batch(self):
        rows = list(self.visible)[:BATCH_SIZE]
        ids = []
        for row in rows:
            if row not in self.asked:
                ids.append(self.visible[row])
                self.asked[row] = None
                if len(self.asked) > VISIBLE_LIMIT:
                    self.asked.popitem(last=False)
            del self.visible[row]
        ids = list(dict.fromkeys((*ids, *self.carry)))
        while self.cursor < len(self.rows) and len(ids) < LOOKAHEAD and len(rows) < LOOKAHEAD:
            row = self.cursor
            self.cursor += 1
            rows.append(row)
            if row in self.asked:
                continue
            entry = self._candidate(row)
            if entry:
                ids.append(entry)
        return tuple(dict.fromkeys(ids))

    def _pump(self):
        if self.pending:
            try:
                operation, position, remaining, updates = self.results.get_nowait()
            except Empty:
                return
            self.pending = False
            for update in updates:
                self.changed.emit(*update)
            if not operation.is_set():
                if position is None:
                    self.after = 0
                    self.cursor = len(self.rows)
                    self.asked.clear()
                    self.timer.start(IDLE_MS)
                    self.covers.metadata_waiting = False
                    return
                self.after = position
                self.carry = remaining
            self.covers.metadata_waiting = False
            return
        if not self.eligible:
            self.timer.stop()
            self.covers.metadata_waiting = False
            return
        if self.covers.editing:
            self.covers.metadata_waiting = False
            self.timer.start(POLL_MS)
            return
        self.timer.setInterval(POLL_MS)
        before = (self.cursor, self.visible.copy(), self.asked.copy())
        ids = self._batch()
        after = self.after
        options = dict(blocked=self.blocked, retry_dates=self.covers.retry_dates.copy())
        cancelled = self.cancelled
        if not ids and self.cursor < len(self.rows):
            return

        def run():
            updates = []
            position = after
            remaining = ()
            try:
                jobs = self.store.plan(ids=ids or None, after=after, **options)
                if not ids:
                    position = jobs[-1].sequence if jobs else None
                elif len(jobs) == BATCH_SIZE:
                    remaining = ids[ids.index(jobs[-1].request.entry.id) + 1:]
                for job in jobs:
                    if cancelled.is_set():
                        break
                    result = self.store.process(job, cancelled)
                    if result is not None:
                        source, entry = job.request.source, job.request.entry
                        updates.append((source, entry.id, entry.path, result.fields.get("Title", ""),
                                        ReleaseFacts.from_fields(result.fields)))
            except Exception:
                # The catalog and converter remain usable while this index is unavailable.
                position = None
            self.results.put((cancelled, position, remaining, updates))

        if self.covers.start_worker(run):
            self.pending = True
            self.covers.metadata_waiting = False
        else:
            self.cursor, self.visible, self.asked = before
            self.covers.metadata_waiting = True

    def shutdown(self):
        self.closed = True
        self.cancelled.set()
        self.timer.stop()
        self.covers.metadata_waiting = False
