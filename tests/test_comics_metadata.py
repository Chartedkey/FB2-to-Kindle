import os
import sqlite3
import sys
from pathlib import Path
from threading import Event
from xml.parsers.expat import ExpatError

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_covers as covers, comics_index, comics_locations, comics_metadata as metadata
from fb2kindle.comics_catalog import ROOT
from fb2kindle.comics_folder_covers import UserCovers
from fb2kindle.comics_metadata_store import BATCH_SIZE, MetadataStore
from fb2kindle.ui.comics_issue_details import IssueDetails
from fb2kindle.ui.main_window import MainWindow
from test_comics import app, capture, wait_for, wait_for_events
from test_comics_covers import archive, load_window, picture


def xml(**fields):
    return ("<ComicInfo>" + "".join(f"<{key}>{value}</{key}>" for key, value in fields.items()) +
            "</ComicInfo>").encode()


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_parse_complete_namespace_and_unicode(encoding):
    sample = {
        "Title": "Северный ветер", "Series": "Атлас неба", "Number": "2.5a", "Volume": 3, "Count": 17,
        "Writer": "Сценарист", "Penciller": "Художник", "Inker": "Тушь", "Colorist": "Колорист",
        "Letterer": "Буквы", "CoverArtist": "Обложка", "Editor": "Редактор", "Translator": "Переводчик",
        "Publisher": "Издатель", "Imprint": "Импринт", "Year": 2024, "Month": 2, "Day": 29,
        "Genre": "Фантастика", "Tags": "Небо, Ветер", "Summary": "Строка &amp; смысл",
        "PageCount": 99, "Manga": "YesAndRightToLeft", "Format": "One-Shot",
    }
    source = '<c:ComicInfo xmlns:c="urn:comicinfo">' + "".join(
        f"<c:{key}>{value}</c:{key}>" for key, value in sample.items())
    source += "<c:LanguageISO>RUS</c:LanguageISO><c:Unknown>XX</c:Unknown></c:ComicInfo>"
    assert metadata.parse(source.encode(encoding)) == {
        **sample, "Summary": "Строка & смысл", "reading_direction": "rtl",
        "LanguageISO": {"raw": "RUS", "code": "ru", "status": "declared"}}
    assert metadata.parse(xml(Number="1/2", Year="2023", Month="2", Day="29", Volume="-1",
                              PageCount="0", Manga="Yes", Publisher="   ", Format="unknown")) == {
        "Number": "1/2", "Year": 2023, "Month": 2, "Manga": "Yes"}
    assert metadata.parse(xml(Day="12")) == {"Day": 12}


@pytest.mark.parametrize("raw, status, code", [
    ("eng", "declared", "en"), ("ZH_hant_tw", "declared", "zh-Hant-TW"),
    ("fre", "declared", "fr"), ("und", "unknown", None), ("-1", "unknown", None),
    ("en/ru", "unsupported", None), ("mul", "unsupported", None), ("xx", "unsupported", None),
])
def test_language_provenance(raw, status, code):
    fields = metadata.parse(xml(LanguageISO=raw))
    assert fields["LanguageISO"] == ({"raw": raw, "status": status, "code": code} if code else
                                     {"raw": raw, "status": status})
    assert "reading_direction" not in fields


def test_xml_limits_and_plain_text():
    sample = xml(Title="X" * 1000, Summary="&lt;a href='file:///tmp/file'&gt;слово&lt;/a&gt;" + "Ю" * 8000)
    parsed = metadata.parse(sample)
    assert len(parsed["Title"]) == metadata.MAX_TEXT
    assert len(parsed["Summary"]) == metadata.MAX_DESCRIPTION and parsed["Summary"].startswith("<a href=")
    for payload in (
        b"<!DOCTYPE ComicInfo [<!ENTITY x SYSTEM 'file:///tmp/x'>]><ComicInfo>&x;</ComicInfo>",
        b"<!DOCTYPE ComicInfo><ComicInfo/>",
        ("<ComicInfo>" + "<item>" * 35 + "</item>" * 35 + "</ComicInfo>").encode(),
        b"<Other/>", b"<ComicInfo>", b"<ComicInfo/>" + b" " * covers.MAX_XML_BYTES,
    ):
        with pytest.raises((ExpatError, covers.CoverUnavailable)):
            metadata.parse(payload)


@pytest.fixture
def library(app, tmp_path):
    root = tmp_path / "Collection"
    root.mkdir()
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(root), Event()).source
    return root, index, source, MetadataStore(index.path)


def put(root, title="Первый", filename="Issue.cbz"):
    path = root / filename
    archive(path, [("1.png", picture()), ("ComicInfo.xml", xml(Title=title, PageCount="50"))])
    return path


def test_archive_choice_and_statuses(library):
    root, index, source, store = library
    entries = {
        "Missing": ([("1.png", picture())], "missing"),
        "Empty record": ([("ComicInfo.xml", b"<ComicInfo/>")], "ok"),
        "Empty file": ([("ComicInfo.xml", b"")], "invalid"),
        "Corrupt": ([("ComicInfo.xml", b"<ComicInfo>")], "invalid"),
        "Too large": ([("ComicInfo.xml", b"X" * (covers.MAX_XML_BYTES + 1))], "invalid"),
        "Entity": ([("ComicInfo.xml", b"<!DOCTYPE ComicInfo SYSTEM 'file:///tmp/x'><ComicInfo/>")], "invalid"),
        "Nested": ([("z/ComicInfo.xml", xml(Title="Z")), ("a/ComicInfo.xml", xml(Title="A"))], "ok"),
        "Root wins": ([("a/ComicInfo.xml", xml(Title="Nested")), ("ComicInfo.xml", xml(Title="Root"))], "ok"),
        "No merge": ([("ComicInfo.xml", b"bad"), ("a/ComicInfo.xml", xml(Title="Forged"))], "invalid"),
        "Unsafe name": ([("../ComicInfo.xml", xml(Title="Forged"))], "missing"),
    }
    for name, (members, _) in entries.items():
        archive(root / (name + ".cbz"), members)
    index.refresh(source, Event())
    after = 0
    names = set()
    while jobs := store.plan(after=after):
        assert len(jobs) <= BATCH_SIZE
        for job in jobs:
            name = job.request.entry.title
            names.add(name)
            result = store.process(job, Event())
            assert result.state == entries[name][1]
            record = store.details(job.request.entry.id)
            assert record.state == result.state
            if name in ("Nested", "Root wins"):
                assert result.fields["Title"] == ("A" if name == "Nested" else "Root")
            else:
                assert not result.fields
        after = jobs[-1].sequence
    assert names == set(entries)


def test_lifecycle_revisions_absence_and_cache_independence(library, monkeypatch):
    root, index, source, store = library
    path = put(root)
    original = path.read_bytes()
    shot = index.refresh(source, Event())
    entry, = shot.catalog.folders[ROOT]
    first, = store.plan()
    assert store.details(entry.id).state == "pending"
    assert store.process(first, Event()).fields["PageCount"] == 50
    assert path.read_bytes() == original
    assert index.read(source.id).catalog.metadata_titles == {entry.id: "Первый"}
    persisted = MetadataStore(index.path)
    assert not persisted.plan()
    cache = covers.CoverCache(root.parent / "automatic")
    assert not cache.load(covers.Request(shot.source, entry), Event()).image.isNull()
    for artifact in cache.path.iterdir():
        artifact.unlink()
    assert persisted.details(entry.id).fields["Title"] == "Первый"

    archive(path, [("ComicInfo.xml", xml(Title="Другой"))])
    revised = index.refresh(source, Event())
    assert revised.catalog.metadata_titles == {}
    saved = store.details(entry.id)
    assert saved.fields["Title"] == "Первый" and not saved.current
    changed, = store.plan()
    assert store.process(changed, Event()).fields == {"Title": "Другой"}
    assert store.details(entry.id).current

    archive(path, [("1.png", picture("blue"))])
    index.refresh(source, Event())
    missing, = store.plan()
    assert store.process(missing, Event()).state == "missing"
    assert store.details(entry.id).fields == {}
    assert not persisted.plan()
    path.unlink()
    final = index.refresh(source, Event())
    assert final.catalog.folders[ROOT][0].id == entry.id
    assert not store.plan()


def test_retry_and_last_known_on_changed_unavailable_revision(library, monkeypatch):
    root, index, source, store = library
    put(root)
    shot = index.refresh(source, Event())
    entry, = shot.catalog.folders[ROOT]
    store.process(store.plan()[0], Event())
    put(root, "Второй выпуск")
    index.refresh(source, Event())
    attempt, = store.plan()
    with monkeypatch.context() as patch:
        patch.setattr(metadata, "read", lambda *_: metadata.Parsed("temporary"))
        assert store.process(attempt, Event()).state == "temporary"
    saved = store.details(entry.id)
    assert saved.state == "temporary" and not saved.current and saved.fields["Title"] == "Первый"
    assert not store.plan()
    forced, = store.plan(retry_dates={source.id: 2**62})
    assert store.process(forced, Event()).fields["Title"] == "Второй выпуск"
    index.set_active(source.id, False, Event())
    assert not store.plan() and store.details(entry.id).fields["Title"] == "Второй выпуск"


def test_replaced_media_and_unsafe_paths_are_not_read(library, monkeypatch):
    root, index, source, store = library
    path = put(root)
    shot = index.refresh(source, Event())
    entry, = shot.catalog.folders[ROOT]
    task, = store.plan()

    def unreachable(*_):
        pytest.fail("Archive data must not be read")

    monkeypatch.setattr(metadata, "_extract", unreachable)
    with monkeypatch.context() as patch:
        patch.setattr(comics_locations, "locate", lambda _: comics_locations.Location("", "", "another-volume"))
        assert metadata.read(task.request, Event()).state == "temporary"
    outside = path.rename(root.parent / path.name)
    try:
        path.symlink_to(outside)
    except OSError:
        path.write_bytes(outside.read_bytes())
        real_is_link = covers._is_link
        inode = path.stat().st_ino
        monkeypatch.setattr(covers, "_is_link", lambda info: info.st_ino == inode or real_is_link(info))
    assert metadata.read(covers.Request(shot.source, entry), Event()).state == "temporary"


def test_cancelled_and_stale_results_cannot_commit(library, monkeypatch):
    root, index, source, store = library
    put(root)
    index.refresh(source, Event())
    first, = store.plan()
    event = Event()
    raw = metadata.read

    def cancel(request, stopped):
        result = raw(request, stopped)
        stopped.set()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(metadata, "read", cancel)
        assert store.process(first, event) is None
    assert store.details(first.request.entry.id).state == "pending"
    second, = store.plan()
    assert store.process(second, Event()).state == "ok"
    assert store._publish(first, metadata.Parsed("ok", {"Title": "Stale"}), Event()) is None
    put(root, "Другая версия")
    index.refresh(source, Event())
    third, = store.plan()
    assert index.start_scan(source, Event()) is not None
    assert store._publish(third, metadata.Parsed("ok", {"Title": "Old snapshot"}), Event()) is None
    assert not store.details(first.request.entry.id).current


def test_archive_changed_during_read_is_temporary(library, monkeypatch):
    root, index, source, store = library
    path = put(root)
    index.refresh(source, Event())
    task, = store.plan()
    original = metadata._extract

    def change(*args):
        result = original(*args)
        stamp = path.stat()
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
        return result

    monkeypatch.setattr(metadata, "_extract", change)
    assert store.process(task, Event()).state == "temporary"
    assert store.details(task.request.entry.id).fields == {}


def test_zip_directory_limit(library, monkeypatch):
    root, index, source, store = library
    put(root)
    index.refresh(source, Event())
    task, = store.plan()
    monkeypatch.setattr(covers, "MAX_MEMBERS", 1)
    assert store.process(task, Event()).state == "invalid"


@pytest.mark.parametrize("fail", [False, True])
def test_schema3_migration_and_manual_covers(library, monkeypatch, fail):
    root, index, source, _ = library
    folder = root / "Series"
    folder.mkdir()
    put(folder)
    shot = index.refresh(source, Event())
    manual = UserCovers(root.parent / "comics-user-covers")
    folder_id = shot.catalog.folders[ROOT][0].id
    manual.save(folder_id, covers._decode(picture("blue")))
    original = manual._file(folder_id).read_bytes()
    with sqlite3.connect(index.path) as db:
        db.execute("DROP TABLE comicinfo")
        db.execute("ALTER TABLE entries DROP COLUMN format")
        db.execute("PRAGMA user_version=3")
    saved = index.path.read_bytes()
    if fail:
        def fail_backup():
            raise PermissionError("backup unavailable")
        monkeypatch.setattr(index, "_backup", fail_backup)
        with pytest.raises(PermissionError):
            index.initialize("", Event())
        assert index.path.read_bytes() == saved
    else:
        assert index.initialize("", Event()) == [shot]
        backup, = root.parent.glob("comics.before-v4-*.sqlite3")
        with sqlite3.connect(backup) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (3,)
            assert db.execute("SELECT id FROM entries WHERE kind='folder'").fetchone() == (folder_id,)
        assert len(MetadataStore(index.path).plan()) == 1
    assert manual._file(folder_id).read_bytes() == original


def test_ui_displays_embedded_title_and_plain_details(app, tmp_path, monkeypatch):
    root = tmp_path / "Атлас"
    root.mkdir()
    archive(root / "01 - Выпуск.cbz", [("1.png", picture()),
            ("Extras/ComicInfo.xml", xml(Title="Северный ветер", Series="Небесный атлас", Number="1.5a",
                                        Writer="Анна Рощина", LanguageISO="rus", Year="2024",
                                        PageCount="25", Summary="&lt;b&gt;Рисованный путевой дневник&lt;/b&gt;"))])
    archive(root / "02 - Без метаданных.cbz", [("1.png", picture("blue"))])
    win = MainWindow()
    dialog = None
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for(lambda: tab.model.index(0, 0).data() == "Северный ветер")
        assert tab.model.index(1, 0).data() == "02 - Без метаданных"
        for row, name in [(0, "21-comics-issue-comicinfo.png"), (1, "22-comics-issue-file-only.png")]:
            dialog = IssueDetails(tab, tab.metadata.store, tab.model.entries[row])
            dialog.show()
            wait_for(lambda: not dialog.pending)
            labels = {item.text(): item for item in dialog.scroll.widget().findChildren(QLabel)}
            assert "Файл" in labels and "Формат" in labels
            assert ("Из ComicInfo.xml" in labels) == (row == 0)
            if row == 0:
                summary = labels["<b>Рисованный путевой дневник</b>"]
                assert summary.textFormat() == Qt.TextFormat.PlainText
                assert "Страниц по ComicInfo.xml" in labels and "25" in labels
                assert "Extras/ComicInfo.xml" in labels
            else:
                assert "Описание" not in labels
            capture(dialog, name)
            dialog.close()
    finally:
        if dialog:
            dialog.close()
        win.close()


def test_plans_visible_ids_and_isolates_sources(library):
    root, index, source, store = library
    for i in range(12):
        put(root, str(i), f"Issue {i}.cbz")
    other = root.with_name("Other")
    other.mkdir()
    put(other, "Другой источник")
    other_source = index.add(str(other), Event()).source
    first = index.refresh(source, Event())
    index.refresh(other_source, Event())
    ids = tuple(entry.id for entry in first.catalog.folders[ROOT][-2:])
    assert [job.request.entry.id for job in store.plan(ids=ids[::-1])] == list(ids[::-1])
    independent, = store.plan(blocked=(source.id,))
    assert independent.request.source.id == other_source.id
    assert store.process(independent, Event()).fields["Title"] == "Другой источник"
    assert not store.plan(blocked=(source.id,))


def test_background_metadata_shares_two_slots_and_reaches_nested_issues(app, tmp_path, monkeypatch):
    from threading import Lock

    from PySide6.QtCore import QTimer

    root = tmp_path / "Collection"
    deep = root / "One" / "Two"
    deep.mkdir(parents=True)
    for i in range(3):
        put(root, f"Выпуск {i}", f"Issue {i}.cbz")
    put(deep, "Вложенный")
    lock, release = Lock(), Event()
    active = peak = 0
    original_cover = covers.CoverCache.load
    original_metadata = metadata.read

    def track(operation):
        def run(*args):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                assert release.wait(20)
                return operation(*args)
            finally:
                with lock:
                    active -= 1
        return run

    monkeypatch.setattr(covers.CoverCache, "load", track(original_cover))
    monkeypatch.setattr(metadata, "read", track(original_metadata))
    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for_events(lambda: peak == 2)
        tick = Event()
        QTimer.singleShot(0, tick.set)
        wait_for_events(tick.is_set)
        release.set()
        wait_for_events(lambda: any("Вложенный" in shot.catalog.metadata_titles.values()
                                    for shot in tab.snapshots.values()))
        assert peak == 2
    finally:
        release.set()
        win.close()


@pytest.mark.skipif(os.name != "nt", reason="Uses Windows file sharing")
def test_windows_archive_read_allows_a_file_rename(library):
    root, index, source, store = library
    path = put(root)
    index.refresh(source, Event())
    job, = store.plan()
    with covers._open_local_archive(job.request) as opened:
        moved = path.rename(root / "Moved.cbz")
        assert opened.read(2) == b"PK"
    assert moved.is_file() and not path.exists()
