"""Bounded local extraction and recoverable caching of automatic CBZ covers."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from threading import Event, Lock
from time import time_ns
from xml.parsers import expat

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader

from . import comics_locations
from .comics_catalog import ARCHIVE_SUFFIXES, IMAGE_SUFFIXES, NUMBERS, Entry, _is_link
from .comics_index import Source

ALGORITHM_VERSION = 1
MIB = 1024**2
MAX_ARCHIVE_BYTES = 4 * 1024**3 - 1
MAX_MEMBERS = 4096
MAX_DIRECTORY_BYTES = 4 * MIB
MAX_XML_BYTES = 128 * 1024
MAX_XML_DEPTH = 32
MAX_IMAGE_BYTES = 16 * MIB
MAX_JOB_BYTES = 32 * MIB
MAX_RATIO = 250
MAX_ATTEMPTS = 8  # per priority tier
MAX_DIMENSION = 8192
MAX_PIXELS = 16_000_000
THUMBNAIL = QSize(256, 384)
MAX_THUMBNAIL_BYTES = MIB
CACHE_BYTES = 256 * MIB
CACHE_FILES = 12_000
CACHE_PRUNE_BATCH = 64
RETRY_NS = 3600 * 10**9

END_RECORD = struct.Struct("<4s4H2LH")
NAME_WORDS = re.compile(r"[\W_]+")
COVER_NAMES = {"cover", "front", "frontcover", "обложка", "лицеваяобложка"}
SERVICE_NAMES = {"back", "backcover", "rear", "rearcover", "logo", "logos", "advert",
                 "advertisement", "ads", "credits", "watermark", "translator", "переводчики",
                 "реклама", "логотип", "задняяобложка", "задник", "служебное"}
SYSTEM_NAMES = {"__macosx", "thumbs.db", "desktop.ini"}
CACHE_NAME = re.compile(r"[0-9a-f]{64}\.(?:png|miss|ref)")


class CoverUnavailable(ValueError):
    """The archive or a member cannot be safely used as a cover."""


@dataclass(frozen=True)
class CoverResult:
    image: QImage
    # Zero means no persisted miss deadline was available.
    retry_at_ns: int = 0


@dataclass(frozen=True)
class Request:
    source: Source
    entry: Entry

    @property
    def key(self) -> str:
        value = f"{ALGORITHM_VERSION}:{self.entry.id}:{self.entry.size}:{self.entry.modified_ns}"
        if self.entry.format != "cbz":
            value += f":{self.entry.format}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _same_source(source: Source) -> bool:
    if not source.active or source.verification != "verified" or not source.identity_key:
        return False
    try:
        return comics_locations.locate(source.root).identity == source.identity_key
    except (OSError, ValueError, RuntimeError):
        return False


def _fingerprint(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _check_local_path(source: Source, relative: Path):
    if (relative.anchor or not relative.parts or len(relative.parts) > 128
            or any(part in (".", "..") or ":" in part or "\\" in part for part in relative.parts)
            or not _same_source(source)):
        raise CoverUnavailable("The path is not available in a verified source")


def _windows_local_path(source: Source, relative: Path):
    path = Path(comics_locations.windows_unc_path(source.volume_path) or source.root)
    for part in relative.parts:
        path /= part
        info = path.lstat()
        if _is_link(info):
            raise CoverUnavailable("Redirected source path")
    return path, info


def _open_local_directory(source: Source, parts):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(Path(source.root).resolve(strict=True), flags)
    try:
        root_info = os.fstat(directory)
        if f"{root_info.st_dev}:{root_info.st_ino}" != source.identity_key:
            raise CoverUnavailable("Source changed before opening the directory")
        for part in parts:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        return directory
    except BaseException:
        os.close(directory)
        raise


def _open_local_file(source: Source, relative: Path):
    _check_local_path(source, relative)
    if os.name == "nt":
        path, info = _windows_local_path(source, relative)
        if not stat.S_ISREG(info.st_mode):
            raise CoverUnavailable("Not a regular file")
        stream = comics_locations.windows_open_readonly(path)
    else:
        directory = _open_local_directory(source, relative.parts[:-1])
        try:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        stream = os.fdopen(fd, "rb")
    try:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise CoverUnavailable("Not a regular file")
        if os.name == "nt":
            import msvcrt

            network = bool(comics_locations.windows_unc_path(source.volume_path))
            handle = msvcrt.get_osfhandle(stream.fileno())
            actual = comics_locations.windows_handle_path(handle, network=network)
            expected = str(PureWindowsPath(source.volume_path, *relative.parts))
            if (not actual or comics_locations.windows_source_path(actual, network)
                    != comics_locations.windows_source_path(expected, network)):
                raise CoverUnavailable("Opened file is outside the verified source")
        return stream
    except BaseException:
        stream.close()
        raise


def _open_local_archive(request: Request):
    entry = request.entry
    if not entry.available or entry.path.suffix.lower() not in ARCHIVE_SUFFIXES:
        raise CoverUnavailable("Archive is unavailable")
    stream = _open_local_file(request.source, entry.path)
    try:
        opened = os.fstat(stream.fileno())
        if (opened.st_size, opened.st_mtime_ns) != (entry.size, entry.modified_ns):
            raise CoverUnavailable("Archive no longer matches the index")
        return stream
    except BaseException:
        stream.close()
        raise


def _check_directory(stream, length: int) -> None:
    # Validate the ordinary single-volume ZIP directory before ZipFile allocates it.
    if not END_RECORD.size <= length <= MAX_ARCHIVE_BYTES:
        raise CoverUnavailable("Archive size limit")
    tail_size = min(length, END_RECORD.size + 65535)
    stream.seek(length - tail_size)
    tail = stream.read(tail_size)
    position = tail.rfind(b"PK\x05\x06")
    if position < 0 or position + END_RECORD.size > len(tail):
        raise CoverUnavailable("Missing ZIP directory")
    _, disk, directory_disk, disk_count, count, size, offset, comment = END_RECORD.unpack_from(tail, position)
    end_offset = length - tail_size + position
    if (disk or directory_disk or disk_count != count or count > MAX_MEMBERS or size > MAX_DIRECTORY_BYTES
            or offset + size != end_offset or position + END_RECORD.size + comment != len(tail)):
        raise CoverUnavailable("Unsupported ZIP directory")
    if end_offset >= 20:
        stream.seek(end_offset - 20)
        if stream.read(4) == b"PK\x06\x07":
            raise CoverUnavailable("ZIP64 archives are outside the cover reader limits")
    stream.seek(offset)
    directory = stream.read(size)
    position = 0
    for _ in range(count):
        if directory[position:position + 4] != b"PK\x01\x02" or position + 46 > len(directory):
            raise CoverUnavailable("Invalid ZIP directory record")
        position += 46 + sum(struct.unpack_from("<3H", directory, position + 28))
    if position != len(directory) or len(directory) != size:
        raise CoverUnavailable("ZIP directory length mismatch")


def _member_name(member: zipfile.ZipInfo) -> str:
    name = member.orig_filename.replace("\\", "/")
    mode = stat.S_IFMT(member.external_attr >> 16)
    if (len(name) > 1024 or "\x00" in name or member.is_dir() or mode not in (0, stat.S_IFREG)
            or any(part in ("", ".", "..") or ":" in part for part in name.split("/"))):
        return ""
    return name


def _natural_name(name: str) -> tuple:
    return (tuple(int(part) if ix % 2 else part for ix, part in enumerate(NUMBERS.split(name.casefold()))),
            name)


def _service_page(name: str) -> bool:
    parts = name.lower().split("/")
    if any(part.startswith(".") or part in SYSTEM_NAMES for part in parts):
        return True
    for part in (*parts[:-1], parts[-1].rsplit(".", 1)[0]):
        words = [word for word in NAME_WORDS.split(part.casefold()) if word]
        if SERVICE_NAMES.intersection(words) or re.sub(r"\d+$", "", "".join(words)) in SERVICE_NAMES:
            return True
    return False


def _named_cover(name: str) -> bool:
    stem = name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    words = NAME_WORDS.split(stem.casefold())
    return "".join(word for word in words if not word.isdecimal()) in COVER_NAMES


def _read_member(archive, member, limit: int, budget: list[int]) -> bytes:
    charge = max(member.file_size, member.compress_size)
    if (member.flag_bits & 1 or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or not 0 < charge <= limit or member.file_size > MAX_RATIO * max(member.compress_size, 1)
            or charge > budget[0]):
        raise CoverUnavailable("Unusable archive member")
    budget[0] -= charge
    with archive.open(member, "r") as stream:
        return stream.read(member.file_size + 1)


def _parse_comicinfo(data: bytes, start, end, characters=None):
    parser = expat.ParserCreate(namespace_separator="|")
    depth = 0

    def open_element(name, attrs):
        nonlocal depth
        depth += 1
        if depth > MAX_XML_DEPTH:
            raise CoverUnavailable("ComicInfo.xml depth limit")
        start(name.rsplit("|", 1)[-1], attrs)

    def close_element(name):
        nonlocal depth
        end(name.rsplit("|", 1)[-1])
        depth -= 1

    def reject_doctype(*_):
        raise CoverUnavailable("DTD is forbidden in ComicInfo.xml")

    parser.StartElementHandler = open_element
    parser.EndElementHandler = close_element
    parser.CharacterDataHandler = characters
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.ExternalEntityRefHandler = reject_doctype
    parser.Parse(data, True)


def _comicinfo_member(members):
    return min(((name, member) for name, member in members if
                name.rsplit("/", 1)[-1].casefold() == "comicinfo.xml" and not _service_page(name)),
               key=lambda pair: (pair[0].count("/"), pair[0].casefold(), pair[0]),
               default=(None, None))


def _front_covers(data: bytes, page_count: int) -> tuple[list[int], set[int]]:
    parents = []
    front, excluded = [], set()

    def start(name, attrs):
        parents.append(name)
        if parents != ["ComicInfo", "Pages", "Page"]:
            return
        raw_index = attrs.get("Image", "")
        if not 0 < len(raw_index) <= 8 or not raw_index.isascii() or not raw_index.isdecimal():
            return
        page = int(raw_index)
        if page >= page_count:
            return
        tag = attrs.get("Type", "").casefold()
        if tag == "frontcover":
            front.append(page)
        if tag in {"backcover", "advertisement", "delete"}:
            excluded.add(page)

    _parse_comicinfo(data, start, lambda _: parents.pop())
    return front[:MAX_ATTEMPTS], excluded


def _decode(data: bytes, *, cached=False) -> QImage:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        fmt = b"png"
    elif not cached and data.startswith(b"\xff\xd8\xff"):
        fmt = b"jpeg"
    elif not cached and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        fmt = b"webp"
    else:
        return QImage()
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer, fmt)
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    width, height = size.width(), size.height()
    if (not 0 < width <= MAX_DIMENSION or not 0 < height <= MAX_DIMENSION or width * height > MAX_PIXELS
            or cached and (width > THUMBNAIL.width() or height > THUMBNAIL.height())):
        return QImage()
    reader.setAutoTransform(True)
    if width > THUMBNAIL.width() or height > THUMBNAIL.height():
        fit = size.scaled(THUMBNAIL, Qt.AspectRatioMode.KeepAspectRatio)
        reader.setScaledSize(QSize(max(1, fit.width()), max(1, fit.height())))
    image = reader.read()
    if image.isNull():
        return image
    if image.width() > THUMBNAIL.width() or image.height() > THUMBNAIL.height():
        fit = image.size().scaled(THUMBNAIL, Qt.AspectRatioMode.KeepAspectRatio)
        return image.scaled(max(1, fit.width()), max(1, fit.height()),
                            Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return image


MEMBER_ERRORS = (CoverUnavailable, zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError, zlib.error)
ARCHIVE_ERRORS = (*MEMBER_ERRORS, ValueError, struct.error)


def is_image_zip(request: Request) -> bool | None:
    try:
        stream = _open_local_archive(request)
    except ARCHIVE_ERRORS:
        return None
    try:
        with stream:
            fingerprint = _fingerprint(os.fstat(stream.fileno()))
            _check_directory(stream, request.entry.size)
            with zipfile.ZipFile(stream, "r") as archive:
                names = [name for item in archive.infolist() if (name := _member_name(item))]
            if fingerprint != _fingerprint(os.fstat(stream.fileno())):
                return None
        with _open_local_archive(request) as current:
            if fingerprint != _fingerprint(os.fstat(current.fileno())):
                return None
        return (any(name.lower().endswith(IMAGE_SUFFIXES) and not _service_page(name) for name in names)
                and not any(name.lower().endswith((".fb2", ".epub")) for name in names))
    except OSError:
        return None
    except ARCHIVE_ERRORS:
        return False



def extract(stream, length: int, cancelled: Event) -> QImage:
    """Read only bounded metadata and candidate images from a read-only stream."""
    try:
        _check_directory(stream, length)
        with zipfile.ZipFile(stream, "r") as archive:
            members = [(name, member) for member in archive.infolist() if (name := _member_name(member))]
            pages = sorted(((name, member) for name, member in members if
                            name.lower().endswith(IMAGE_SUFFIXES)
                            and not any(part.startswith(".") or part.lower() == "__macosx" for part in name.split("/"))),
                           key=lambda pair: _natural_name(pair[0]))
            budget = [MAX_JOB_BYTES]
            _, xml = _comicinfo_member(members)
            front, excluded = [], set()
            if xml is not None and not cancelled.is_set():
                try:
                    front, excluded = _front_covers(_read_member(archive, xml, MAX_XML_BYTES, budget),
                                                    len(pages))
                except (*MEMBER_ERRORS, expat.ExpatError):
                    pass
            eligible = [ix for ix, (name, _) in enumerate(pages) if ix not in excluded and not _service_page(name)]
            named = [ix for ix in eligible if _named_cover(pages[ix][0])]
            tried = set()
            for group in (front, named, eligible):
                candidates = [ix for ix in dict.fromkeys(group) if ix not in tried and ix not in excluded]
                for ix in candidates[:MAX_ATTEMPTS]:
                    if cancelled.is_set():
                        return QImage()
                    tried.add(ix)
                    try:
                        image = _decode(_read_member(archive, pages[ix][1], MAX_IMAGE_BYTES, budget))
                    except MEMBER_ERRORS:
                        continue
                    if not image.isNull():
                        return image
    except ARCHIVE_ERRORS:
        pass
    return QImage()


class CoverCache:
    """Automatic covers only. User overrides can use separate storage keyed by record UUID."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = Lock()
        self._issue_locks = tuple(Lock() for _ in range(32))
        self._writes = 0
        self._pruned = False

    def _prune(self):
        with self._lock:
            if self._pruned and self._writes < CACHE_PRUNE_BATCH:
                return
            self._writes = 0
            self._pruned = True
            files = []
            for item in self.path.iterdir():
                if CACHE_NAME.fullmatch(item.name):
                    info = item.lstat()
                    if stat.S_ISREG(info.st_mode) and not _is_link(info):
                        files.append((info.st_mtime_ns, info.st_size, item))
            total = 0
            for index, (_, size, path) in enumerate(sorted(files, reverse=True)):
                total += size
                if total > CACHE_BYTES or index >= CACHE_FILES:
                    path.unlink(missing_ok=True)

    def _write(self, path: Path, image: QImage, cancelled: Event) -> int | None:
        return self.write_bytes(path, b"" if image.isNull() else _png_bytes(image), cancelled)

    def write_bytes(self, path: Path, data: bytes, cancelled: Event) -> int | None:
        recorded = _atomic_write(path, data, cancelled)
        if recorded is not None:
            with self._lock:
                self._writes += 1
            self._prune()
        return recorded

    def read_image(self, key: str) -> QImage:
        return _decode(_read_store(self.path / (key + ".png"), MAX_THUMBNAIL_BYTES), cached=True)

    def load(self, request: Request, cancelled: Event, retry_since: int = 0) -> CoverResult:
        # A folder, an issue card and the picker can ask for the same thumbnail.
        with self._issue_locks[int(request.key[:2], 16) % len(self._issue_locks)]:
            return self._load(request, cancelled, retry_since)

    def _load(self, request: Request, cancelled: Event, retry_since: int) -> CoverResult:
        key = request.key
        thumbnail = self.path / (key + ".png")
        # Discard earlier CBR failures while keeping successful images and
        # the offline folder-cover references to them.
        miss_key = hashlib.sha256(f"rar-miss:2:{key}".encode()).hexdigest() if request.entry.format == "cbr" else key
        miss = self.path / (miss_key + ".miss")
        unavailable = CoverResult(QImage())
        if cancelled.is_set():
            return unavailable
        try:
            if self.path.is_dir() and not _is_link(self.path.lstat()):
                self._prune()
                image = self.read_image(key)
                if not image.isNull():
                    return CoverResult(image)
                if not miss.is_symlink() and miss.is_file():
                    recorded = miss.stat().st_mtime_ns
                    retry_at = recorded + RETRY_NS
                    if recorded >= retry_since and time_ns() < retry_at:
                        return CoverResult(QImage(), retry_at)
        except OSError:
            pass
        try:
            if cancelled.is_set():
                return unavailable
            if request.entry.format == "pages":
                from .comics_pages import folder_thumbnail
                image = folder_thumbnail(request, cancelled)
                info = None
            else:
                with _open_local_archive(request) as stream:
                    info = os.fstat(stream.fileno())
                    if request.entry.format == "cbr":
                        from .comics_pages import rar_thumbnail
                        image = rar_thumbnail(stream, info.st_size, cancelled)
                    else:
                        image = extract(stream, info.st_size, cancelled)
                    if _fingerprint(info) != _fingerprint(os.fstat(stream.fileno())):
                        return unavailable
            if cancelled.is_set():
                return unavailable
            if image.isNull():
                if not _same_source(request.source):
                    return unavailable
            elif info is not None:
                # The original FD can remain valid after replacement of the path.
                # Reopen without reading payload and compare the current file.
                with _open_local_archive(request) as current:
                    if _fingerprint(info) != _fingerprint(os.fstat(current.fileno())):
                        return unavailable
            if cancelled.is_set():
                return unavailable
        except ARCHIVE_ERRORS:
            return unavailable
        recorded = None
        try:
            recorded = self._write(miss if image.isNull() else thumbnail, image, cancelled)
        except OSError:
            pass
        return CoverResult(image, recorded + RETRY_NS if recorded is not None else 0)


def _read_store(path: Path, limit: int) -> bytes:
    try:
        if _is_link(path.parent.lstat()):
            return b""
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_link(info) or info.st_size > limit:
            return b""
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        return data if len(data) <= limit else b""
    except OSError:
        return b""


def _png_bytes(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if image.isNull() or not image.save(buffer, "PNG") or buffer.size() > MAX_THUMBNAIL_BYTES:
        raise OSError("Не удалось сохранить миниатюру.")
    return bytes(buffer.data())


def _atomic_write(path: Path, data: bytes, cancelled: Event) -> int | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(path.parent.lstat()) or cancelled.is_set():
        return None
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            recorded = temporary.stat().st_mtime_ns
            if cancelled.is_set():
                return None
            os.replace(temporary, path)
            return recorded
        finally:
            temporary.unlink(missing_ok=True)
