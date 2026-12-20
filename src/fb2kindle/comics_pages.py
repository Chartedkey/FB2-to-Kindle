"""Read cover candidates from RAR archives and directories of pages."""

import os
import stat
import sys
from pathlib import Path

from PySide6.QtGui import QImage

from . import comics_catalog as catalog, comics_covers as covers

RAR4 = b"Rar!\x1a\x07\x00"
RAR5 = b"Rar!\x1a\x07\x01\x00"
# Reserve half the read budget for extraction, even if the RAR directory
# can't be enumerated to the end.
RAR_PASS_BYTES = 32 * covers.MIB
RAR_DECLARED_LIMIT = 1024 * covers.MIB


def _pages(request, cancelled):
    from .comics_folder_covers import _directory_entries

    pages = {}
    with _directory_entries(request.source, request.entry.path) as children:
        for index, child in enumerate(children):
            if index >= catalog.MAX_PAGE_FOLDER_ENTRIES or cancelled.is_set():
                raise covers.CoverUnavailable("Page folder limit")
            if catalog.page_file(child.name):
                info = child.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and not catalog._is_link(info):
                    pages[child.name] = info
    if catalog.page_revision(pages) != (request.entry.size, request.entry.modified_ns):
        raise covers.CoverUnavailable("Page folder no longer matches the index")
    return pages


def folder_thumbnail(request, cancelled):
    if not request.entry.available:
        return QImage()
    pages = _pages(request, cancelled)
    ordered = sorted((name for name in pages if not covers._service_page(name)),
                     key=lambda name: (not covers._named_cover(name), covers._natural_name(name)))
    budget = covers.MAX_JOB_BYTES
    for name in ordered[:covers.MAX_ATTEMPTS]:
        if cancelled.is_set():
            break
        size = pages[name].st_size
        if not 0 < size <= min(covers.MAX_IMAGE_BYTES, budget):
            continue
        budget -= size
        relative = request.entry.path / name
        with covers._open_local_file(request.source, relative) as stream:
            opened = os.fstat(stream.fileno())
            fingerprint = covers._fingerprint(opened)
            # Windows DirEntry.stat() does not report the file ID. Compare
            # the listing's revision, then compare identities from open files.
            if (opened.st_size, opened.st_mtime_ns) != (size, pages[name].st_mtime_ns):
                raise covers.CoverUnavailable("Page changed after listing")
            data = stream.read(size + 1)
            if len(data) != size or fingerprint != covers._fingerprint(os.fstat(stream.fileno())):
                raise covers.CoverUnavailable("Page changed during reading")
        image = covers._decode(data)
        if not image.isNull():
            with covers._open_local_file(request.source, relative) as current:
                if fingerprint != covers._fingerprint(os.fstat(current.fileno())):
                    raise covers.CoverUnavailable("Page replaced during reading")
            _pages(request, cancelled)
            return image
    return QImage()


class _RarStream:
    def __init__(self, stream, cancelled):
        self.stream = stream
        self.cancelled = cancelled
        self.remaining = RAR_PASS_BYTES

    def readinto(self, buffer):
        if self.cancelled.is_set() or self.remaining <= 0:
            return 0
        try:
            count = self.stream.readinto(memoryview(buffer).cast("B")[:self.remaining])
        except OSError:
            return 0
        self.remaining -= count
        return count

    def seekable(self):
        # Sequential callbacks work with the already verified file descriptor.
        return False


def _rar_reader():
    runtime = Path(getattr(sys, "_MEIPASS", "")) / "archive-runtime"
    bundled = next((runtime / name for name in ("archive.dll", "libarchive.dll")
                    if (runtime / name).is_file()), None) if getattr(sys, "frozen", False) else None
    if bundled:
        os.environ["LIBARCHIVE"] = str(bundled)
        if os.name == "nt":
            # Keep the DLL search directory alive for the lifetime of the process.
            global _dll_directory
            if _dll_directory is None:
                _dll_directory = os.add_dll_directory(str(bundled.parent))
    from libarchive import stream_reader
    return stream_reader


_dll_directory = None


def rar_thumbnail(stream, length, cancelled):
    if not 8 <= length <= covers.MAX_ARCHIVE_BYTES:
        return QImage()
    signature = stream.read(8)
    if signature.startswith(RAR4):
        format_name = "rar"
    elif signature == RAR5:
        format_name = "rar5"
    else:
        return QImage()
    try:
        reader = _rar_reader()
    except (ImportError, OSError):
        return QImage()
    from libarchive.exception import ArchiveError

    stream.seek(0)
    bounded = _RarStream(stream, cancelled)
    candidates = []
    total = 0
    try:
        with reader(bounded, format_name=format_name, filter_name="none") as archive:
            for index, item in enumerate(archive):
                if cancelled.is_set() or index >= covers.MAX_MEMBERS:
                    break
                size = item.size or 0
                total += max(size, 0)
                if total > RAR_DECLARED_LIMIT:
                    break
                name = item.pathname
                if (item.isreg and isinstance(name, str) and 0 < len(name) <= 1024
                        and 0 < size <= covers.MAX_IMAGE_BYTES and catalog.page_file(name)
                        and not any(part in ("", ".", "..") or ":" in part
                                    for part in name.replace("\\", "/").split("/"))
                        and not covers._service_page(name)):
                    candidates.append((not covers._named_cover(name), covers._natural_name(name), index))
    except (ArchiveError, ValueError, UnicodeError):
        # A solid RAR4 can expose a decodable first file before libarchive
        # encounters a dependent member. Keep the candidates already seen.
        pass

    selected = {candidate[2]: priority for priority, candidate in enumerate(sorted(candidates)[:covers.MAX_ATTEMPTS])}
    if not selected or cancelled.is_set():
        return QImage()
    stream.seek(0)
    bounded = _RarStream(stream, cancelled)
    last_candidate = max(selected)
    best = len(selected)
    result = QImage()
    budget = covers.MAX_JOB_BYTES
    try:
        with reader(bounded, format_name=format_name, filter_name="none") as archive:
            for index, item in enumerate(archive):
                if cancelled.is_set() or index > last_candidate:
                    break
                priority = selected.get(index, best)
                if priority >= best or not item.size or item.size > budget:
                    continue
                data = bytearray()
                for block in item.get_blocks(block_size=65536):
                    if cancelled.is_set():
                        return QImage()
                    if len(data) + len(block) > min(item.size, budget):
                        return result
                    data.extend(block)
                budget -= len(data)
                if len(data) == item.size:
                    image = covers._decode(bytes(data))
                    if not image.isNull():
                        best, result = priority, image
                        if best == 0:
                            break
    except (ArchiveError, ValueError, UnicodeError):
        pass
    return QImage() if cancelled.is_set() else result
