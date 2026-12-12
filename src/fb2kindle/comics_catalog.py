"""Обнаружение папок и файлов CBZ по сведениям файловой системы."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from threading import Event

ROOT = Path(".")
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

    @property
    def available(self) -> bool:
        return self.availability is Availability.PRESENT

    @property
    def title(self) -> str:
        return self.path.name if self.is_folder else self.path.stem


@dataclass
class Catalog:
    folders: dict[Path, list[Entry]] = field(default_factory=dict)
    inaccessible: set[Path] = field(default_factory=set)
    completed_folders: set[Path] = field(default_factory=set)
    root_accessible: bool = False
    metadata_titles: dict[str, str] = field(default_factory=dict)


def sort_key(entry: Entry):
    parts = NUMBERS.split(entry.title.casefold())
    natural = tuple(int(part) if index % 2 else part for index, part in enumerate(parts))
    return not entry.is_folder, natural, entry.path.name


def _is_link(info: os.stat_result) -> bool:
    # Windows junctions and other reparse points can redirect traversal too.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def scan(root: Path, cancelled: Event) -> Catalog:
    catalog = Catalog()
    pending = [ROOT]
    visited = set()
    root_identity = None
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
            with os.scandir(path) as children:
                if folder == ROOT:
                    catalog.root_accessible = True
                for child in children:
                    if cancelled.is_set():
                        return catalog
                    relative = folder / child.name
                    try:
                        is_folder = child.is_dir(follow_symlinks=False)
                        if not is_folder and not child.name.lower().endswith(".cbz"):
                            continue
                        child_info = child.stat(follow_symlinks=False)
                        if _is_link(child_info):
                            continue
                        if stat.S_ISDIR(child_info.st_mode):
                            pending.append(relative)
                            entries.append(Entry(relative, True, modified_ns=child_info.st_mtime_ns))
                        elif stat.S_ISREG(child_info.st_mode):
                            entries.append(Entry(relative, False, child_info.st_size, child_info.st_mtime_ns))
                    except OSError:
                        catalog.inaccessible.add(relative)
                        complete = False
            if complete:
                catalog.completed_folders.add(folder)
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
    return catalog
