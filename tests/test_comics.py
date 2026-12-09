import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, get_ident

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_catalog, comics_index, core
from fb2kindle.comics_catalog import Availability
from fb2kindle.ui import comics_tab
from fb2kindle.ui.main_window import MainWindow, create_app

SHOTS = Path(__file__).resolve().parents[1] / "screenshots"


def test_scan_preserves_structure_and_sorts_names(tmp_path, monkeypatch):
    root = tmp_path / "Комиксы"
    series = root / "Серия 10" / "Том 2"
    series.mkdir(parents=True)
    (root / "Серия 2").mkdir()
    for name in ("Выпуск 10.cbz", "Выпуск 2.CBZ", "Выпуск 1.cbz", "Пропустить.cbr"):
        (series / name).write_bytes(b"not a ZIP archive")
    originals = {p: p.stat() for p in series.iterdir()}

    def forbid_read(*_args, **_kwargs):
        pytest.fail("The catalog opened a source file")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", forbid_read)
        patch.setattr("builtins.open", forbid_read)
        catalog = comics_catalog.scan(root, Event())

    assert [entry.title for entry in catalog.folders[Path(".")]] == ["Серия 2", "Серия 10"]
    assert [entry.title for entry in catalog.folders[series.relative_to(root)]] == [
        "Выпуск 1", "Выпуск 2", "Выпуск 10",
    ]
    assert not catalog.inaccessible
    assert set(series.iterdir()) == set(originals)
    for path, before in originals.items():
        assert path.stat().st_mtime_ns == before.st_mtime_ns
        assert path.read_bytes() == b"not a ZIP archive"


def test_scan_skips_cycle(tmp_path):
    (tmp_path / "Выпуск.cbz").touch()
    loop = tmp_path / "Цикл"
    if os.name == "nt":
        # A junction can be created on Windows without the symlink privilege.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(loop), str(tmp_path)], check=True)
    else:
        loop.symlink_to(tmp_path, target_is_directory=True)
    try:
        catalog = comics_catalog.scan(tmp_path, Event())
        assert len(catalog.folders) == 1
        assert [entry.title for entry in catalog.folders[Path(".")]] == ["Выпуск"]
    finally:
        if os.name == "nt":
            loop.rmdir()
        else:
            loop.unlink()


def test_scan_reports_inaccessible_subfolder(tmp_path, monkeypatch):
    blocked = tmp_path / "Закрытая"
    blocked.mkdir()
    (tmp_path / "Доступен.cbz").touch()
    scandir = os.scandir

    def scan_with_denial(path):
        if path == blocked:
            raise PermissionError(path)
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scan_with_denial)
        catalog = comics_catalog.scan(tmp_path, Event())
    assert catalog.inaccessible == {Path("Закрытая")}
    assert catalog.folders[Path("Закрытая")] == []
    assert [entry.title for entry in catalog.folders[Path(".")]] == ["Закрытая", "Доступен"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    return create_app([])


def wait_for(predicate):
    for _ in range(500):
        if predicate():
            return
        QTest.qWait(10)
    pytest.fail("Timed out waiting for the comics catalog")


def click_card(tab, row):
    index = tab.model.index(row, 0)
    wait_for(lambda: tab.grid.visualRect(index).isValid())
    QTest.mouseClick(tab.grid.viewport(), Qt.MouseButton.LeftButton, pos=tab.grid.visualRect(index).center())


def capture(win, name):
    SHOTS.mkdir(exist_ok=True)
    assert win.grab().save(str(SHOTS / name))


def test_tab_navigation_refresh_and_restart(app, tmp_path, monkeypatch):
    root = tmp_path / "Коллекция"
    folder = root / "Атлас неба" / "Том 1"
    folder.mkdir(parents=True)
    (root / "Город фонарей").mkdir()
    (root / "Дальний берег").mkdir()
    (root / "Летний выпуск 2.cbz").touch()
    (root / "Летний выпуск 10.cbz").touch()
    (folder / "Выпуск 2.cbz").touch()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(root))
    core.Settings(output_format="azw8", workers=2).save()
    win = MainWindow()
    try:
        win.show()
        win.tabs.setCurrentIndex(4)
        assert win.tabs.tabText(4) == "Комиксы и манга"
        tab = win.comics_tab
        assert tab.add.isVisible()
        capture(win, "12-comics-empty.png")
        tab.add.click()
        wait_for(lambda: tab.result is None)
        assert core.Settings.load().comics_root == str(root), tab.message.text()
        wait_for(lambda: tab.grid.visualRect(tab.model.index(4, 0)).isValid())
        capture(win, "13-comics-catalog.png")
        click_card(tab, 0)
        click_card(tab, 0)
        assert tab.folder == Path("Атлас неба", "Том 1")
        assert [item.title for item in tab.model.entries] == ["Выпуск 2"]
        assert "Атлас неба" in tab.breadcrumbs.text()
        (folder / "Выпуск 1.cbz").touch()
        tab.refresh.click()
        wait_for(lambda: tab.result is None)
        assert [item.title for item in tab.model.entries] == ["Выпуск 1", "Выпуск 2"]
        tab.back.click()
        assert tab.folder == Path("Атлас неба")
        tab.breadcrumbs.linkActivated.emit("0")
        assert tab.folder == Path(".")
    finally:
        win.close()

    scan = comics_catalog.scan
    scanned = []

    def track_scan(path, cancelled):
        scanned.append(path)
        return scan(path, cancelled)

    monkeypatch.setattr(comics_catalog, "scan", track_scan)
    win = MainWindow()
    try:
        assert win.tabs.currentIndex() == 4
        assert win.s.comics_root == str(root)
        assert (win.s.output_format, win.s.workers) == ("azw8", 2)
        tab = win.comics_tab
        wait_for(lambda: tab.result is None)
        assert [item.title for item in tab.model.entries] == [
            "Атлас неба", "Город фонарей", "Дальний берег", "Летний выпуск 2", "Летний выпуск 10",
        ]
        assert not scanned
        ids = [entry.id for entry in tab.model.entries]
        disconnected = root.rename(tmp_path / "Отключена")
        tab.refresh.click()
        wait_for(lambda: tab.result is None)
        assert "Папка недоступна" in tab.message.text()
        assert [entry.id for entry in tab.model.entries] == ids
        assert all(entry.availability is Availability.LAST_KNOWN for entry in tab.model.entries)
        assert all(entry.last_known_present for entry in tab.model.entries)
        assert "состояние не проверено" in tab.model.index(0, 0).data(Qt.ItemDataRole.ToolTipRole)
        disconnected.rename(root)
        tab.refresh.click()
        wait_for(lambda: tab.result is None)
        assert [entry.id for entry in tab.model.entries] == ids
        assert all(entry.available for entry in tab.model.entries)
        assert win.s.comics_root == str(root)
        win.tabs.setCurrentIndex(0)
        assert win.tabs.currentWidget() is win.convert_tab
    finally:
        win.close()


def test_scan_does_not_block_window_and_can_be_replaced(app, tmp_path, monkeypatch):
    root, replacement = tmp_path / "Медленная", tmp_path / "Доступная"
    replacement.mkdir()
    (replacement / "Новый.cbz").touch()
    started, release, finished = Event(), Event(), Event()
    threads = []
    scan = comics_catalog.scan

    def slow_scan(path, cancelled):
        if path == root:
            threads.append(get_ident())
            started.set()
            try:
                release.wait(timeout=10)
                return comics_catalog.Catalog(inaccessible={Path(".")})
            finally:
                finished.set()
        return scan(path, cancelled)

    monkeypatch.setattr(comics_catalog, "scan", slow_scan)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(replacement))
    win = MainWindow(core.Settings(comics_root=str(root)))
    try:
        win.tabs.setCurrentIndex(4)
        wait_for(started.is_set)
        assert len(threads) == 1 and threads[0] != get_ident()
        tab = win.comics_tab
        tick = Event()
        QTimer.singleShot(0, tick.set)
        wait_for(tick.is_set)
        assert tab.result is not None
        win.tabs.setCurrentIndex(0)
        tab.choose_folder()
        wait_for(lambda: tab.result is None)
        release.set()
        assert finished.wait(timeout=2)
        app.processEvents()
        assert [entry.title for entry in tab.model.entries] == ["Новый"]
    finally:
        release.set()
        win.close()


def test_module_failure_leaves_converter_available(app, monkeypatch):
    def unavailable(*_args):
        raise RuntimeError("Module unavailable")

    monkeypatch.setattr(comics_tab, "ComicsTab", unavailable)
    win = MainWindow()
    try:
        assert win.comics_tab is None
        assert win.tabs.currentWidget() is win.convert_tab
        assert "Каталог комиксов недоступен" in win.tabs.widget(4).text()
    finally:
        win.close()


@pytest.fixture
def indexed(tmp_path):
    root = tmp_path / "Коллекция"
    root.mkdir()
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    snapshot = index.select(str(root), None, Event())
    return index, root, snapshot.source


def refresh(index, source):
    cancelled = Event()
    generation = index.start_scan(source, cancelled)
    catalog = comics_catalog.scan(Path(source.root), cancelled)
    assert index.finish_scan(source, generation, catalog, cancelled)
    return index.read()


def test_index_migrates_once_and_preserves_catalog_and_file_metadata(indexed):
    index, root, source = indexed
    series = root / "Серия"
    series.mkdir()
    issue = series / "Облачный выпуск.cbz"
    issue.write_bytes(b"test")
    first = refresh(index, source)
    folder = first.catalog.folders[Path(".")][0]
    entry = first.catalog.folders[Path("Серия")][0]
    assert folder.id and entry.id and folder.id != entry.id
    assert (entry.size, entry.modified_ns) == (4, issue.stat().st_mtime_ns)

    restarted = comics_index.ComicsIndex(index.path)
    snapshot = restarted.select(str(root.parent / "Старая настройка"), None, Event())
    assert snapshot.source == first.source
    assert snapshot.catalog == first.catalog
    unchanged = refresh(restarted, source)
    assert unchanged.catalog == first.catalog

    issue.write_bytes(b"updated content")
    os.utime(issue, ns=(entry.modified_ns, entry.modified_ns + 2_000_000_000))
    (series / "Новый.cbz").touch()
    updated = refresh(restarted, source).catalog.folders[Path("Серия")]
    added, changed = updated
    assert added.path.name == "Новый.cbz" and added.id not in (folder.id, entry.id)
    assert changed.id == entry.id
    assert (changed.size, changed.modified_ns) == (len(b"updated content"), issue.stat().st_mtime_ns)
    with sqlite3.connect(index.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM sources").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM entries").fetchone() == (3,)


def test_missing_issue_is_retained_and_can_reappear(indexed):
    index, root, source = indexed
    issue = root / "Выпуск.cbz"
    issue.touch()
    first = refresh(index, source).catalog.folders[Path(".")][0]
    issue.unlink()
    missing = refresh(index, source).catalog.folders[Path(".")][0]
    assert missing.id == first.id and missing.availability is Availability.ABSENT
    issue.touch()
    restored = refresh(index, source).catalog.folders[Path(".")][0]
    assert restored.id == first.id and restored.available


def test_partial_scan_confirms_absence_only_in_completed_folders(indexed, monkeypatch):
    index, root, source = indexed
    blocked, accessible = root / "Неполная", root / "Доступная"
    blocked.mkdir()
    vanished = accessible / "Исчезла"
    vanished.mkdir(parents=True)
    in_blocked, absent_before = blocked / "Выпуск.cbz", blocked / "Прежде отсутствовал.cbz"
    removed, kept = accessible / "Удалён.cbz", accessible / "На месте.cbz"
    nested = vanished / "Выпуск.cbz"
    for path in (in_blocked, absent_before, removed, kept, nested):
        path.touch()
    refresh(index, source)
    absent_before.unlink()
    initial = refresh(index, source)
    in_blocked.unlink()
    removed.unlink()
    nested.unlink()
    vanished.rmdir()
    added = accessible / "Добавлен.cbz"
    added.touch()
    scandir = os.scandir

    def denied(path):
        if path == blocked:
            raise PermissionError(path)
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", denied)
        partial = refresh(index, source)
    assert partial.source.scan_result == "partial"
    before = {entry.path: entry for entries in initial.catalog.folders.values() for entry in entries}
    after = {entry.path: entry for entries in partial.catalog.folders.values() for entry in entries}
    for path, state, last_present in (
        (in_blocked, Availability.LAST_KNOWN, True), (absent_before, Availability.LAST_KNOWN, False),
        (removed, Availability.ABSENT, False), (kept, Availability.PRESENT, True),
        (nested, Availability.ABSENT, False), (added, Availability.PRESENT, True),
    ):
        key = path.relative_to(root)
        assert (after[key].availability, after[key].last_known_present) == (state, last_present)
        if key in before:
            assert after[key].id == before[key].id
    assert comics_index.ComicsIndex(index.path).read() == partial


def test_mid_iteration_error_preserves_unseen_entries(indexed, monkeypatch):
    index, root, source = indexed
    folder = root / "Неполная"
    folder.mkdir()
    for name in ("Сохранился.cbz", "Не проверен.cbz"):
        (folder / name).touch()
    refresh(index, source)
    (folder / "Не проверен.cbz").unlink()
    scandir = os.scandir

    @contextmanager
    def interrupted(path):
        with scandir(path) as entries:
            if path != folder:
                yield entries
                return

            def failing_iterator():
                yield next(entries)
                raise OSError("Directory iteration interrupted")

            yield failing_iterator()

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", interrupted)
        snapshot = refresh(index, source)
    entries = {entry.title: entry for entry in snapshot.catalog.folders[Path("Неполная")]}
    assert entries["Сохранился"].availability is Availability.PRESENT
    assert entries["Не проверен"].availability is Availability.LAST_KNOWN
    assert entries["Не проверен"].last_known_present


def test_root_iteration_error_still_confirms_completed_child(indexed, monkeypatch):
    index, root, source = indexed
    child = root / "Подпапка"
    child.mkdir()
    removed = child / "Удалён.cbz"
    removed.touch()
    (root / "Не проверен.cbz").touch()
    refresh(index, source)
    removed.unlink()
    scandir = os.scandir

    @contextmanager
    def interrupted(path):
        with scandir(path) as entries:
            if path != root:
                yield entries
                return

            def failing_iterator():
                yield next(entry for entry in entries if entry.name == child.name)
                raise OSError("Root iteration interrupted")

            yield failing_iterator()

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", interrupted)
        snapshot = refresh(index, source)
    assert snapshot.source.scan_result == "partial"
    assert snapshot.catalog.folders[Path("Подпапка")][0].availability is Availability.ABSENT
    unseen = next(entry for entry in snapshot.catalog.folders[Path(".")] if not entry.is_folder)
    assert unseen.availability is Availability.LAST_KNOWN and unseen.last_known_present


@pytest.mark.parametrize("before_commit", [True, False])
def test_scan_cancellation_at_commit_boundary(indexed, monkeypatch, before_commit):
    index, root, source = indexed
    (root / "Прежний.cbz").touch()
    previous = refresh(index, source)
    (root / "Новый.cbz").touch()
    cancelled = Event()
    generation = index.start_scan(source, cancelled)
    catalog = comics_catalog.scan(root, cancelled)
    at_boundary, resume = Event(), Event()
    connection = index._connection

    def pause():
        at_boundary.set()
        assert resume.wait(timeout=5)

    class PausingConnection:
        def __init__(self, db):
            self.db = db

        def __getattr__(self, name):
            return getattr(self.db, name)

        def execute(self, sql, *args):
            result = self.db.execute(sql, *args)
            if before_commit and sql.startswith("UPDATE sources SET scan_result"):
                pause()
            return result

        def commit(self):
            if not before_commit:
                pause()
            self.db.commit()

    @contextmanager
    def pausing_connection(**kwargs):
        with connection(**kwargs) as db:
            yield PausingConnection(db)

    monkeypatch.setattr(index, "_connection", pausing_connection)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(index.finish_scan, source, generation, catalog, cancelled)
        try:
            assert at_boundary.wait(timeout=5)
            assert comics_index.ComicsIndex(index.path).read() == previous
            cancelled.set()
        finally:
            resume.set()
        assert pending.result(timeout=5) is not before_commit
    applied = index.read()
    if before_commit:
        assert applied == previous
    else:
        assert [entry.title for entry in applied.catalog.folders[Path(".")]] == ["Новый", "Прежний"]


def test_stale_scan_cannot_write_after_source_switch_or_newer_scan(indexed):
    index, root, first = indexed
    old = index.start_scan(first, Event())
    other = index.select(str(root), str(root.parent / "Другая"), Event()).source
    stale = comics_catalog.Catalog(folders={Path("."): [comics_catalog.Entry(Path("Старый.cbz"), False)]})
    assert other.id != first.id
    assert not index.finish_scan(first, old, stale, Event())
    assert index.read().catalog.folders[Path(".")] == []

    original = index.select("", str(root), Event()).source
    assert original.id == first.id
    assert not index.finish_scan(original, old, stale, Event())
    superseded = index.start_scan(original, Event())
    (root / "Актуальный.cbz").touch()
    newer_started, apply_newer = Event(), Event()

    def newer_scan():
        cancelled = Event()
        generation = index.start_scan(original, cancelled)
        newer_started.set()
        assert apply_newer.wait(timeout=5)
        assert index.finish_scan(original, generation, comics_catalog.scan(root, cancelled), cancelled)
        return index.read()

    with ThreadPoolExecutor() as pool:
        pending = pool.submit(newer_scan)
        try:
            assert newer_started.wait(timeout=5)
            assert not index.finish_scan(original, superseded, stale, Event())
        finally:
            apply_newer.set()
        current = pending.result(timeout=5)
    assert index.read() == current


@pytest.mark.parametrize("unsupported", [False, True])
def test_bad_index_is_preserved_and_converter_remains_available(app, tmp_path, unsupported):
    db_path = core.data_dir() / "comics.sqlite3"
    if unsupported:
        index = comics_index.ComicsIndex(db_path)
        index.select("", None, Event())
        with sqlite3.connect(db_path) as db:
            db.execute("PRAGMA user_version = 999")
    else:
        db_path.write_bytes(b"Damaged SQLite index")
    before = db_path.read_bytes()
    root = str(tmp_path / "Коллекция")
    config = core.Settings(comics_root=root, output_format="azw8", workers=2)
    config.save()
    win = MainWindow()
    try:
        win.tabs.setCurrentIndex(4)
        wait_for(lambda: win.comics_tab.result is None)
        assert "Индекс комиксов недоступен" in win.comics_tab.message.text()
        assert core.Settings.load().comics_root == root
        win.tabs.setCurrentIndex(0)
        assert win.tabs.currentWidget() is win.convert_tab
        assert (win.s.output_format, win.s.workers) == ("azw8", 2)
        assert db_path.read_bytes() == before
    finally:
        win.close()


def test_replacing_initial_load_during_database_creation(indexed, monkeypatch, tmp_path):
    _, root, _ = indexed
    path = tmp_path / "fresh.sqlite3"
    index = comics_index.ComicsIndex(path)
    started, release = Event(), Event()
    create = index._create

    def slow_create(db):
        started.set()
        assert release.wait(timeout=5)
        create(db)

    monkeypatch.setattr(index, "_create", slow_create)
    cancelled = Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(index.select, str(root.parent / "Прежний источник"), None, cancelled)
        try:
            assert started.wait(timeout=5)
            cancelled.set()
            chosen = pool.submit(comics_index.ComicsIndex(path).select, "", str(root), Event())
        finally:
            release.set()
        initial.result(timeout=5)
        selected = chosen.result(timeout=5)
    assert selected.source.root == str(root)
    assert index.read() == selected


@pytest.mark.parametrize("backup_fails", [False, True])
def test_migration_from_v1_backs_up_before_preserving_ids(indexed, monkeypatch, backup_fails):
    index, root, source = indexed
    (root / "Выпуск.cbz").touch()
    before = refresh(index, source)
    original = before.catalog.folders[Path(".")][0]
    with sqlite3.connect(index.path) as db:
        db.execute("ALTER TABLE sources DROP COLUMN applied_generation")
        db.execute("UPDATE sources SET scan_result='partial'")
        db.execute("PRAGMA user_version=1")
    if backup_fails:
        data = index.path.read_bytes()

        def unavailable():
            raise PermissionError("Cannot write the backup")

        monkeypatch.setattr(index, "_backup_v1", unavailable)
        with pytest.raises(PermissionError):
            index.select(str(root), None, Event())
        assert index.path.read_bytes() == data
        return

    migrated = index.select(str(root), None, Event())
    assert migrated.source.id == source.id
    entry = migrated.catalog.folders[Path(".")][0]
    assert entry.id == original.id and entry.availability is Availability.LAST_KNOWN
    assert entry.last_known_present
    backup, = root.parent.glob("comics.before-v2-*.sqlite3")
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT id FROM entries").fetchone() == (original.id,)
        assert db.execute("SELECT id FROM sources").fetchone() == (source.id,)
    assert refresh(index, source).catalog.folders[Path(".")][0] == original
