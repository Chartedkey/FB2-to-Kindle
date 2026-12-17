"""Schedule visible CBZ covers first and create Qt pixmaps on the UI thread."""

from __future__ import annotations

from collections import OrderedDict
from queue import Empty, SimpleQueue
from threading import BoundedSemaphore, Event, Thread
from time import time_ns

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap

from .. import core
from ..comics_covers import RETRY_NS, CoverCache, CoverResult, Request
from ..comics_folder_covers import FolderCovers, FolderRequest, UserCovers

MAX_WORKERS = 2
MAX_VISIBLE = 128
MAX_PIXMAPS = 96
MAX_MISSES = 384
LOOKAHEAD = 128


class CoverLoader(QObject):
    changed = Signal(int)

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.cache = CoverCache(core.data_dir() / "comics-covers")
        self.user_covers = UserCovers(core.data_dir() / "comics-user-covers")
        self.folder_covers = FolderCovers(self.cache, self.user_covers)
        self.slots = BoundedSemaphore(MAX_WORKERS)
        self.editing = False
        self.metadata_waiting = False
        self.timer = QTimer(self, interval=35)
        self.timer.timeout.connect(self._pump)
        self.rows = []
        self.blocked = set()
        self.visible = OrderedDict()
        self.cursor = 0
        self.cancelled = Event()
        self.closed = False
        self.pending = {}
        self.results = SimpleQueue()
        self.images = OrderedDict()
        self.misses = OrderedDict()
        self.retry_dates = {}

    def reset(self, rows, blocked=()):
        if self.closed:
            return
        self.cancelled.set()
        self.cancelled = Event()
        self.rows = rows
        self.blocked = set(blocked)
        self.visible.clear()
        self.misses.clear()
        self.cursor = 0
        if rows or self.pending:
            self.timer.start()

    def retry(self, source_id):
        self.retry_dates[source_id] = time_ns()
        self.misses.clear()

    def cover_edited(self, folder_id):
        for key in list(self.images):
            if isinstance(key, tuple) and key[1] == folder_id:
                del self.images[key]
        self.reset(self.rows, self.blocked)
        self.view.viewport().update()

    def _recent_miss(self, key):
        retry_at = self.misses.get(key)
        if retry_at is None:
            return False
        if time_ns() < retry_at:
            return True
        del self.misses[key]
        return False

    def _request(self, row) -> Request | FolderRequest | None:
        if not 0 <= row < len(self.rows):
            return None
        card = self.rows[row]
        entry = card.entry
        if not entry.id or card.source.id in self.blocked:
            return None
        if entry.is_folder:
            return FolderRequest(card.source, entry, card.catalog) if card.catalog is not None else None
        return Request(card.source, entry)

    def pixmap(self, row):
        request = self._request(row)
        if request is None:
            return None
        key = request.key
        if key in self.images:
            self.images.move_to_end(key)
            return self.images[key]
        return None

    def prioritize(self, row):
        if self.closed:
            return
        request = self._request(row)
        if request and request.key not in self.images and not self._recent_miss(request.key):
            self.visible[row] = None
            self.visible.move_to_end(row)
            if len(self.visible) > MAX_VISIBLE:
                self.visible.popitem(last=False)
            if not self.timer.isActive():
                self.timer.start()

    def _on_screen(self, row):
        index = self.view.model().card_index(row)
        return index.isValid() and self.view.visualRect(index).intersects(self.view.viewport().rect())

    def _next(self):
        for row in list(self.visible):
            request = self._request(row)
            if (request is None or request.key in self.images or self._recent_miss(request.key)
                    or not self._on_screen(row)):
                del self.visible[row]
                continue
            if request.key not in self.pending:
                del self.visible[row]
                return row, request
        for _ in range(LOOKAHEAD):
            if self.cursor >= len(self.rows):
                break
            row = self.cursor
            self.cursor += 1
            request = self._request(row)
            if (request and request.key not in self.pending and request.key not in self.images
                    and not self._recent_miss(request.key)):
                return row, request
        return None

    def _pump(self):
        while True:
            try:
                key, result = self.results.get_nowait()
            except Empty:
                break
            row, cancelled = self.pending.pop(key)
            if cancelled.is_set():
                continue
            if result.image.isNull():
                self.misses[key] = result.retry_at_ns or time_ns() + RETRY_NS
                if len(self.misses) > MAX_MISSES:
                    self.misses.popitem(last=False)
            elif self._on_screen(row):
                self.images[key] = QPixmap.fromImage(result.image)
                if len(self.images) > MAX_PIXMAPS:
                    self.images.popitem(last=False)
                self.changed.emit(row)

        if self.view.isVisible() and not self.editing:
            while len(self.pending) < MAX_WORKERS - int(self.metadata_waiting):
                if not self.slots.acquire(blocking=False):
                    break
                next_cover = self._next()
                if not next_cover:
                    self.slots.release()
                    break
                row, request = next_cover
                key = request.key
                self.pending[key] = (row, self.cancelled)
                retry = self.retry_dates.get(request.source.id, 0)
                if not self._launch(self._work, request, key, self.cancelled, retry):
                    self.results.put((key, CoverResult(QImage())))
        if not self.pending and (not self.view.isVisible() or self.cursor >= len(self.rows) and not self.visible):
            self.timer.stop()

    def _work(self, request, key, cancelled, retry):
        try:
            provider = self.folder_covers if isinstance(request, FolderRequest) else self.cache
            result = provider.load(request, cancelled, retry)
        except Exception:
            result = CoverResult(QImage())
        self.results.put((key, result))

    def start_preview(self, task):
        return self.start_worker(task)

    def start_worker(self, task):
        return not self.closed and self.slots.acquire(blocking=False) and self._launch(task)

    def _launch(self, task, *args):
        def run():
            try:
                task(*args)
            finally:
                self.slots.release()

        try:
            Thread(target=run, daemon=True).start()
        except RuntimeError:
            self.slots.release()
            return False
        return True

    def shutdown(self):
        self.closed = True
        self.cancelled.set()
        self.timer.stop()
        self.rows = []
        self.images.clear()
        self.misses.clear()
