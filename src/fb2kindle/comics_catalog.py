"""Обнаружение папок и файлов CBZ по сведениям файловой системы."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from threading import Event

ROOT = Path(".")
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
ARCHIVE_SUFFIXES = (".cbz", ".cbr", ".zip")
MAX_PAGE_FOLDER_ENTRIES = 4096
NUMBERS = re.compile(r"([0-9]+)")


class Availability(Enum):
    PRESENT = auto()
    ABSENT = auto()
    LAST_KNOWN = auto()


@dataclass(frozen=True)
class Entry:
    path: Path
    is_folder: bool
    size: int | None = None
    modified_ns: int | None = None
    id: str | None = None
    availability: Availability = Availability.PRESENT
    last_known_present: bool = True
    format: str = "cbz"

    @property
    def available(self) -> bool:
        return self.availability is Availability.PRESENT

    @property
    def title(self) -> str:
        return self.path.name if self.is_folder or self.format == "pages" else self.path.stem


@dataclass(frozen=True)
class ReleaseFacts:
    number: str = ""
    language: str = ""

    @classmethod
    def from_fields(cls, fields):
        language = fields.get("LanguageISO", {})
        return cls(fields.get("Number", ""), language.get("code", "") if language.get("status") == "declared" else "")

    @property
    def primary_language(self):
        return self.language.partition("-")[0]


@dataclass
class FolderSummary:
    issues: int = 0
    unverified: int = 0
    languages: Counter = field(default_factory=Counter)


@dataclass
class Catalog:
    folders: dict[Path, list[Entry]] = field(default_factory=dict)
    inaccessible: set[Path] = field(default_factory=set)
    completed_folders: set[Path] = field(default_factory=set)
    root_accessible: bool = False
    metadata_titles: dict[str, str] = field(default_factory=dict)
    release_facts: dict[str, ReleaseFacts] = field(default_factory=dict)
    summaries: dict[Path, FolderSummary] = field(default_factory=dict, compare=False)

    def summarize(self):
        """Build summaries once per snapshot, summing disjoint child trees."""
        self.summaries = {path: FolderSummary() for path in self.folders}
        seen = set()
        for path, entries in self.folders.items():
            summary = self.summaries[path]
            for entry in entries:
                if entry.is_folder or not entry.last_known_present or entry.availability is Availability.ABSENT:
                    continue
                identity = entry.id or entry.path
                if identity in seen:
                    continue
                seen.add(identity)
                summary.issues += 1
                summary.unverified += not entry.available
                facts = self.release_facts.get(entry.id)
                if facts and facts.primary_language:
                    summary.languages[facts.primary_language] += 1
        for path in sorted(self.summaries, key=lambda folder: len(folder.parts), reverse=True):
            if path != ROOT and path.parent in self.summaries:
                summary, parent = self.summaries[path], self.summaries[path.parent]
                parent.issues += summary.issues
                parent.unverified += summary.unverified
                parent.languages.update(summary.languages)

    def apply_metadata(self, entry_id, path, title, facts):
        old = self.release_facts.get(entry_id, ReleaseFacts())
        if title:
            self.metadata_titles[entry_id] = title
        else:
            self.metadata_titles.pop(entry_id, None)
        if facts.number or facts.language:
            self.release_facts[entry_id] = facts
        else:
            self.release_facts.pop(entry_id, None)
        if old.primary_language == facts.primary_language:
            return ()
        for ancestor in path.parents:
            if ancestor not in self.summaries:
                continue
            languages = self.summaries[ancestor].languages
            if old.primary_language:
                languages[old.primary_language] -= 1
                if languages[old.primary_language] <= 0:
                    del languages[old.primary_language]
            if facts.primary_language:
                languages[facts.primary_language] += 1
        return path.parents


def natural_title_key(title: str):
    parts = NUMBERS.split(title.casefold())
    return tuple(int(part) if index % 2 else part for index, part in enumerate(parts))


def sort_key(entry: Entry):
    return not entry.is_folder, natural_title_key(entry.title), entry.path.name


def _is_link(info: os.stat_result) -> bool:
    # Windows junctions and other reparse points can redirect traversal too.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def page_file(name: str) -> bool:
    return not name.startswith(".") and Path(name).suffix.casefold() in IMAGE_SUFFIXES


def page_revision(pages):
    digest = hashlib.sha256()
    size = 0
    for name, info in sorted(pages.items()):
        size += info.st_size
        digest.update(os.fsencode(name) + bytes(1))
        digest.update(f"{info.st_size}:{info.st_mtime_ns};".encode("ascii"))
    return size, int.from_bytes(digest.digest()[:8], "big") >> 1


def scan(root: Path, cancelled: Event) -> Catalog:
    catalog = Catalog()
    pending = [ROOT]
    visited = set()
    root_identity = None
    page_folders = {}
    while pending and not cancelled.is_set():
        folder = pending.pop()
        path = root / folder
        entries = []
        catalog.folders[folder] = entries
        try:
            info = path.stat(follow_symlinks=folder == ROOT)
            identity = (info.st_dev, info.st_ino)
            if folder == ROOT:
                root_identity = identity
            if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                catalog.inaccessible.add(folder)
                continue
            if info.st_ino and identity in visited:
                catalog.inaccessible.add(folder)
                continue
            visited.add(identity)
            complete = True
            pictures = {}
            position = 0
            with os.scandir(path) as children:
                if folder == ROOT:
                    catalog.root_accessible = True
                for position, child in enumerate(children, 1):
                    if cancelled.is_set():
                        return catalog
                    relative = folder / child.name
                    try:
                        is_folder = child.is_dir(follow_symlinks=False)
                        extension = Path(child.name).suffix.casefold()
                        is_page = position <= MAX_PAGE_FOLDER_ENTRIES and page_file(child.name)
                        if not is_folder and extension not in ARCHIVE_SUFFIXES and not is_page:
                            continue
                        child_info = child.stat(follow_symlinks=False)
                        if _is_link(child_info):
                            continue
                        if stat.S_ISDIR(child_info.st_mode):
                            pending.append(relative)
                            entries.append(Entry(relative, True, modified_ns=child_info.st_mtime_ns))
                        elif stat.S_ISREG(child_info.st_mode):
                            if extension in ARCHIVE_SUFFIXES:
                                entries.append(Entry(relative, False, child_info.st_size, child_info.st_mtime_ns,
                                                     format=extension[1:]))
                            elif is_page:
                                pictures[child.name] = child_info
                    except OSError:
                        catalog.inaccessible.add(relative)
                        complete = False
            if complete:
                catalog.completed_folders.add(folder)
                has_pages = any(re.sub(r"[\s_.-]+", "", Path(name).stem.casefold()) not in
                                {"cover", "folder", "frontcover", "обложка"} for name in pictures)
                if not entries and position <= MAX_PAGE_FOLDER_ENTRIES and has_pages:
                    page_folders[folder] = Entry(folder, False, *page_revision(pictures), format="pages")
        except (OSError, ValueError):
            catalog.inaccessible.add(folder)
        entries.sort(key=sort_key)
    if root_identity is not None and not cancelled.is_set():
        try:
            current = root.stat()
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != root_identity:
                catalog.inaccessible.add(ROOT)
                catalog.root_accessible = False
        except OSError:
            catalog.inaccessible.add(ROOT)
            catalog.root_accessible = False
    if not cancelled.is_set():
        if ROOT in page_folders:
            catalog.folders[ROOT].append(page_folders.pop(ROOT))
        for path in page_folders:
            catalog.folders.pop(path)
        for parent in {path.parent for path in page_folders}:
            children = catalog.folders[parent]
            children[:] = [page_folders.get(entry.path, entry) for entry in children]
            children.sort(key=sort_key)
    return catalog
