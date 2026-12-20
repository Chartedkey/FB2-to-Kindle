import sys
import sqlite3
import struct
import zlib
from shutil import copyfile
from pathlib import Path
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_covers as covers, comics_index, comics_pages, core
from fb2kindle.comics_catalog import ROOT
from fb2kindle.ui.main_window import MainWindow
from test_comics import app, capture, click_card, wait_for_events
from test_comics_covers import archive, color, load_window, picture

SOLID_RAR4 = Path(__file__).with_name("data") / "solid-rar4.cbr"


def rar(path, entries):
    def header(kind, flags=0, payload=b""):
        body = struct.pack("<BHH", kind, flags, 7 + len(payload)) + payload
        return struct.pack("<H", zlib.crc32(body) & 0xFFFF) + body

    raw = b"Rar!\x1a\x07\x00" + header(0x73, payload=bytes(6))
    for name, data in entries:
        name = name.encode("ascii")
        payload = struct.pack("<IIBIIBBHI", len(data), len(data), 3, zlib.crc32(data),
                              0, 20, 0x30, len(name), 0o100644) + name
        raw += header(0x74, 0x8000, payload) + data
    path.write_bytes(raw + header(0x7B))


def test_solid_rar4_extracts_cover_despite_legacy_cached_miss(app, tmp_path):
    root = tmp_path / "Collection"
    root.mkdir()
    issue = root / "Volume 1.cbr"
    copyfile(SOLID_RAR4, issue)
    original = issue.read_bytes()
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    snapshot = index.refresh(index.add(str(root), Event()).source, Event())
    entry, = snapshot.catalog.folders[ROOT]
    request = covers.Request(snapshot.source, entry)
    cache = covers.CoverCache(tmp_path / "covers")
    cache.path.mkdir()
    (cache.path / (request.key + ".miss")).touch()

    assert color(cache.load(request, Event()).image) == "red"
    assert issue.read_bytes() == original


def test_rar_directory_read_limit_leaves_budget_for_cover(app, tmp_path, monkeypatch):
    monkeypatch.setattr(comics_pages, "RAR_PASS_BYTES", 16 * 1024)
    path = tmp_path / "Large.cbr"
    rar(path, [("001.png", picture("red")), ("notes.txt", b" " * 65536), ("cover.png", picture("blue"))])
    with path.open("rb") as stream:
        image = comics_pages.rar_thumbnail(stream, path.stat().st_size, Event())
    assert color(image) == "red"


def test_mixed_formats_keep_hierarchy_and_show_real_covers(app, tmp_path, monkeypatch):
    root = tmp_path / "Комиксы"
    volume = root / "Berserk" / "Vol.01"
    volume.mkdir(parents=True)
    archive(volume / "Chapter A0.zip", [("10.png", picture("blue")), ("2.png", picture("red"))])
    rar(volume / "Chapter B0.cbr", [("10.png", picture("red")), ("2.png", picture("lime"))])
    archive(volume / "Chapter C0.cbz", [("001.png", picture("blue"))])
    archive(volume / "Книга.zip", [("book.fb2", b"<FictionBook/>"), ("image.png", picture())])
    pages = root / "BLAME!" / "Том 01"
    pages.mkdir(parents=True)
    (pages / "001.png").write_bytes(picture("blue"))
    (pages / "000_cover.png").write_bytes(picture("lime"))
    (pages / "004-005.png").write_bytes(picture("red"))

    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for_events(lambda: len(tab.model.entries) == 2 and
                        all(tab.covers.pixmap(i) for i in range(2)))
        assert [card.title for card in tab.model.entries] == ["Berserk", "BLAME!"]
        assert "4 выпуска" in tab.summary.text()
        capture(win, "29-comics-formats-series.png")
        click_card(tab, 0)
        assert [card.title for card in tab.model.entries] == ["Vol.01"]
        wait_for_events(lambda: tab.covers.pixmap(0) is not None)
        assert color(tab.covers.pixmap(0).toImage()) == "red"
        click_card(tab, 0)
        wait_for_events(lambda: all(tab.covers.pixmap(i) for i in range(3)))
        assert [card.entry.format for card in tab.model.entries] == ["zip", "cbr", "cbz"]
        assert [color(tab.covers.pixmap(i).toImage()) for i in range(3)] == ["red", "lime", "blue"]
        capture(win, "30-comics-formats-chapters.png")
        tab.breadcrumbs.linkActivated.emit("1")
        click_card(tab, 1)
        wait_for_events(lambda: tab.covers.pixmap(0) is not None)
        assert tab.model.entries[0].title == "Том 01"
        assert tab.model.entries[0].entry.format == "pages"
        assert color(tab.covers.pixmap(0).toImage()) == "lime"
        capture(win, "31-comics-formats-page-folder.png")
    finally:
        win.close()


def test_v4_migration_preserves_ids_and_page_folder_revisions(app, tmp_path):
    root = tmp_path / "Pages"
    root.mkdir()
    folder = root / "Volume 1"
    folder.mkdir()
    archive(root / "Issue 1.cbz", [("1.png", picture())])
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(root), Event()).source
    first = index.refresh(source, Event())
    previous = {entry.title: entry.id for entry in first.catalog.folders[ROOT]}
    with sqlite3.connect(index.path) as db:
        db.execute("ALTER TABLE entries DROP COLUMN format")
        db.execute("PRAGMA user_version=4")
    index.initialize("", Event())
    assert len(list(tmp_path.glob("comics.before-v5-*.sqlite3"))) == 1
    page = folder / "001.png"
    page.write_bytes(picture("red"))
    second = index.refresh(source, Event())
    issue = next(entry for entry in second.catalog.folders[ROOT] if entry.format == "pages")
    assert issue.id == previous["Volume 1"]
    assert second.catalog.summaries[ROOT].issues == 2
    assert next(entry.id for entry in second.catalog.folders[ROOT] if entry.format == "cbz") == previous["Issue 1"]
    assert color(comics_pages.folder_thumbnail(covers.Request(second.source, issue), Event())) == "red"
    cache = covers.CoverCache(core.data_dir() / "revision-check")
    assert color(cache.load(covers.Request(second.source, issue), Event()).image) == "red"
    page.write_bytes(picture("blue", size=(10, 10)))
    third = index.refresh(source, Event())
    changed = next(entry for entry in third.catalog.folders[ROOT] if entry.format == "pages")
    assert changed.id == issue.id and changed.modified_ns != issue.modified_ns
    assert color(cache.load(covers.Request(third.source, changed), Event()).image) == "blue"


def test_connecting_page_folder_directly_shows_one_volume(app, tmp_path, monkeypatch):
    root = tmp_path / "BLAME! Vol. 01"
    root.mkdir()
    (root / "2.png").write_bytes(picture("blue"))
    (root / "10.png").write_bytes(picture("red"))
    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for_events(lambda: tab.covers.pixmap(0) is not None)
        assert [card.title for card in tab.model.entries] == [root.name]
        assert color(tab.covers.pixmap(0).toImage()) == "blue"
    finally:
        win.close()
