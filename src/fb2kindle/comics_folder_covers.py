"""Resolve a physical folder's cover using the catalog snapshot and shared cache."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path, PureWindowsPath
from threading import Event
from uuid import UUID

from PySide6.QtGui import QImage

from . import comics_covers as covers, comics_locations
from .comics_catalog import ROOT, Availability, Catalog, Entry
from .comics_index import Source

MAX_ISSUES = 12
MAX_INDEX_STEPS = 4096
MAX_LOCAL_NAMES = 4096
MAX_LOCAL_COVERS = 8
LOCAL_NAMES = ("cover", "folder", "frontcover", "обложка")
SEPARATORS = re.compile(r"[\s_.-]+")
CACHE_KEY = re.compile(rb"[0-9a-f]{64}")


@dataclass(frozen=True)
class FolderRequest:
    source: Source
    entry: Entry
    catalog: Catalog

    @property
    def key(self):
        return ("folder", self.entry.id, self.source.scanned_at_ns, self.entry.availability,
                self.source.verification)


def indexed_issues(catalog: Catalog, folder: Path, limit: int | None = None):
    """Visit direct issues first, then each child subtree in index order."""
    def ordered(path):
        children = catalog.folders.get(path, ())
        split = bisect_right(children, False, key=lambda entry: not entry.is_folder)
        for index in chain(range(split, len(children)), range(split)):
            yield children[index]

    pending = [ordered(folder)]
    while pending:
        entry = next(pending[-1], None)
        if entry is None:
            pending.pop()
            continue
        if limit is not None:
            if limit == 0:
                return
            limit -= 1
        if entry.availability is Availability.ABSENT or not entry.last_known_present:
            continue
        if entry.is_folder:
            pending.append(ordered(entry.path))
        else:
            yield entry


@contextmanager
def _directory_entries(source: Source, path: Path):
    if path == ROOT:
        if not covers._same_source(source):
            raise covers.CoverUnavailable("The source changed")
    else:
        covers._check_local_path(source, path)
    if os.name == "nt":
        unc = comics_locations.windows_unc_path(source.volume_path)
        if path == ROOT:
            local = Path(unc or source.root)
            info = local.stat()
        else:
            local, info = covers._windows_local_path(source, path)
        expected = str(PureWindowsPath(source.volume_path, *path.parts))
        final = comics_locations._windows_volume_path(local, network=bool(unc))
        if (not stat.S_ISDIR(info.st_mode) or not final or
                comics_locations.windows_source_path(final, bool(unc))
                != comics_locations.windows_source_path(expected, bool(unc))):
            raise covers.CoverUnavailable("Redirected cover directory")
        with os.scandir(final) as listing:
            yield listing
    else:
        directory = covers._open_local_directory(source, path.parts)
        try:
            with os.scandir(directory) as listing:
                yield listing
        finally:
            os.close(directory)


def _local_choices(request: FolderRequest, cancelled: Event):
    candidates = []
    with _directory_entries(request.source, request.entry.path) as listing:
        for index, item in enumerate(listing):
            if index >= MAX_LOCAL_NAMES or cancelled.is_set():
                return ()
            name = Path(item.name)
            stem = SEPARATORS.sub("", name.stem.casefold())
            if stem in LOCAL_NAMES and name.suffix.casefold() in covers.IMAGE_SUFFIXES:
                candidates.append((LOCAL_NAMES.index(stem), name.name.casefold(), name.name))
    return (request.entry.path / name for _, _, name in sorted(candidates)[:MAX_LOCAL_COVERS])


def _bounded_decode(stream) -> QImage:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= covers.MAX_IMAGE_BYTES:
        return QImage()
    data = stream.read(covers.MAX_IMAGE_BYTES + 1)
    if len(data) != info.st_size or covers._fingerprint(info) != covers._fingerprint(os.fstat(stream.fileno())):
        return QImage()
    return covers._decode(data)


def user_image(path: Path) -> QImage:
    if path.suffix.casefold() not in covers.IMAGE_SUFFIXES:
        return QImage()
    try:
        # Nonblocking open prevents a selected named pipe from holding up a worker.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        if not path.is_file():
            return QImage()
        with os.fdopen(os.open(path, flags), "rb") as stream:
            return _bounded_decode(stream)
    except (OSError, ValueError):
        return QImage()


class UserCovers:
    def __init__(self, path: Path):
        self.path = path

    def _file(self, folder_id: str) -> Path:
        return self.path / (str(UUID(folder_id)) + ".png")

    def read(self, folder_id: str) -> QImage:
        return covers._decode(covers._read_store(self._file(folder_id), covers.MAX_THUMBNAIL_BYTES), cached=True)

    def save(self, folder_id: str, image: QImage):
        if covers._atomic_write(self._file(folder_id), covers._png_bytes(image), Event()) is None:
            raise OSError("Хранилище обложек недоступно.")

    def remove(self, folder_id: str):
        path = self._file(folder_id)
        if self.path.exists() and covers._is_link(self.path.lstat()):
            raise OSError("Хранилище обложек недоступно.")
        path.unlink(missing_ok=True)


class FolderCovers:
    def __init__(self, cache: covers.CoverCache, user: UserCovers):
        self.cache = cache
        self.user = user

    def _local_cover(self, request: FolderRequest, relative: Path, cancelled: Event):
        source = request.source
        with covers._open_local_file(source, relative) as stream:
            fingerprint = covers._fingerprint(os.fstat(stream.fileno()))
            key = _key(f"folder-image:1:{request.entry.id}:{relative.name}:{fingerprint}")
            image = self.cache.read_image(key)
            if not image.isNull():
                return key, image
            image = _bounded_decode(stream)
        if not image.isNull() and not cancelled.is_set():
            with covers._open_local_file(source, relative) as current:
                if fingerprint != covers._fingerprint(os.fstat(current.fileno())):
                    return key, QImage()
            try:
                self.cache.write_bytes(self.cache.path / (key + ".png"), covers._png_bytes(image), cancelled)
            except OSError:
                pass
        return key, image

    def load(self, request: FolderRequest, cancelled: Event, retry_since: int = 0) -> covers.CoverResult:
        folder_id = request.entry.id
        manual = self.user.read(folder_id)
        if cancelled.is_set() or not manual.isNull():
            return covers.CoverResult(manual)
        reference = self.cache.path / (_key("folder-ref:1:" + folder_id) + ".ref")
        previous = covers._read_store(reference, 64)

        def last_known(retry_at=0):
            image = self.cache.read_image(previous.decode("ascii")) if CACHE_KEY.fullmatch(previous) else QImage()
            return covers.CoverResult(image, retry_at if image.isNull() else 0)

        def accept(key, image):
            if not covers._same_source(request.source):
                return last_known()
            if not cancelled.is_set() and key.encode("ascii") != previous:
                try:
                    self.cache.write_bytes(reference, key.encode("ascii"), cancelled)
                except OSError:
                    pass
            return covers.CoverResult(image)

        if request.entry.availability is Availability.ABSENT:
            return covers.CoverResult(QImage())
        if not request.entry.available or not covers._same_source(request.source):
            return last_known()

        directory_read = False
        try:
            for relative in _local_choices(request, cancelled):
                if cancelled.is_set():
                    break
                try:
                    key, image = self._local_cover(request, relative, cancelled)
                except covers.ARCHIVE_ERRORS:
                    continue
                if not image.isNull():
                    return accept(key, image)
            directory_read = True
        except covers.ARCHIVE_ERRORS:
            pass

        retry_at = 0
        for index, entry in enumerate(indexed_issues(request.catalog, request.entry.path, MAX_INDEX_STEPS)):
            if index >= MAX_ISSUES or cancelled.is_set():
                break
            issue = covers.Request(request.source, entry)
            result = self.cache.load(issue, cancelled, retry_since)
            if not result.image.isNull():
                return accept(issue.key, result.image)
            if result.retry_at_ns and (not retry_at or result.retry_at_ns < retry_at):
                retry_at = result.retry_at_ns
        if not cancelled.is_set():
            if not directory_read or not covers._same_source(request.source):
                return last_known(retry_at)
            if previous:
                try:
                    if not covers._is_link(reference.parent.lstat()):
                        reference.unlink(missing_ok=True)
                except OSError:
                    pass
        return covers.CoverResult(QImage(), retry_at)


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
