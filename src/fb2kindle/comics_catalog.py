"""Снимок папок и файлов CBZ без чтения содержимого архивов."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

ROOT = Path(".")
NUMBERS = re.compile(r"([0-9]+)")


@dataclass(frozen=True)
class Entry:
    path: Path
    is_folder: bool

    @property
    def title(self) -> str:
        return self.path.name if self.is_folder else self.path.stem


@dataclass
class Catalog:
    folders: dict[Path, list[Entry]] = field(default_factory=dict)
    inaccessible: set[Path] = field(default_factory=set)


def _sort_key(entry: Entry):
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
    while pending and not cancelled.is_set():
        folder = pending.pop()
        path = root / folder
        entries = []
        catalog.folders[folder] = entries
        try:
            info = path.stat(follow_symlinks=folder == ROOT)
            if _is_link(info):
                continue
            identity = (info.st_dev, info.st_ino)
            if info.st_ino and identity in visited:
                continue
            visited.add(identity)
            with os.scandir(path) as children:
                for child in children:
                    if cancelled.is_set():
                        return catalog
                    relative = folder / child.name
                    try:
                        is_folder = child.is_dir(follow_symlinks=False)
                        if not is_folder and not child.name.lower().endswith(".cbz"):
                            continue
                        if _is_link(child.stat(follow_symlinks=False)):
                            continue
                        if is_folder:
                            pending.append(relative)
                            entries.append(Entry(relative, True))
                        elif child.is_file(follow_symlinks=False):
                            entries.append(Entry(relative, False))
                    except OSError:
                        catalog.inaccessible.add(relative)
        except (OSError, ValueError):
            catalog.inaccessible.add(folder)
        entries.sort(key=_sort_key)
    return catalog
