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
from fb2kindle import comics_catalog, comics_index, comics_locations, core
from fb2kindle.comics_catalog import Availability
from fb2kindle.ui import comics_tab
from fb2kindle.ui.main_window import MainWindow, create_app

SHOTS = Path(__file__).resolve().parents[1] / "screenshots"


class ComicsWindow(MainWindow):
    """Host the detached comics widget for its own UI regression tests."""

    def __init__(self, settings=None):
        settings = settings or core.Settings.load()
        restore_comics = settings.last_tab == 4
        super().__init__(settings)
        self.comics_tab = comics_tab.ComicsTab(self.s)
        tab_index = self.tabs.addTab(self.comics_tab, "Комиксы и манга")
        self.tabs.currentChanged.connect(
            lambda index: self.comics_tab.ensure_loaded() if index == tab_index else None
        )
        if restore_comics:
            self.tabs.setCurrentIndex(tab_index)

    def closeEvent(self, event):
        super().closeEvent(event)
        if event.isAccepted():
            self.comics_tab.shutdown()


def test_scan_preserves_structure_and_sorts_names(tmp_path, monkeypatch):
    root = tmp_path / "Комиксы"
    series = root / "Серия 10" / "Том 2"
    series.mkdir(parents=True)
    (root / "Серия 2").mkdir()
    for name in ("Выпуск 10.cbz", "Выпуск 2.CBZ", "Выпуск 1.cbz", "Пропустить.txt", "Рар.cbr"):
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
        "Выпуск 1", "Выпуск 2", "Выпуск 10", "Рар",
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


def wait_for_events(predicate):
    from PySide6.QtCore import QEventLoop, QTimer

    if predicate():
        return
    loop = QEventLoop()
    check = QTimer(interval=15)
    check.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline = QTimer(singleShot=True, interval=15_000)
    deadline.timeout.connect(loop.quit)
    check.start()
    deadline.start()
    loop.exec()
    check.stop()
    deadline.stop()
    assert predicate(), "Timed out waiting for the Qt event loop"


def click_card(tab, row):
    index = tab.model.card_index(row)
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
    win = ComicsWindow()
    try:
        win.show()
        win.tabs.setCurrentIndex(4)
        assert win.tabs.tabText(4) == "Комиксы и манга"
        tab = win.comics_tab
        wait_for(lambda: tab.loaded)
        assert tab.add.isVisible()
        capture(win, "12-comics-empty.png")
        tab.add.click()
        wait_for(lambda: not tab.jobs)
        assert core.Settings.load().comics_root == str(root), tab.message.text()
        assert [card.title for card in tab.model.entries] == [root.name]
        capture(win, "13-comics-catalog.png")
        click_card(tab, 0)
        click_card(tab, 0)
        click_card(tab, 0)
        assert tab.folder == Path("Атлас неба", "Том 1")
        assert [item.title for item in tab.model.entries] == ["Выпуск 2"]
        assert "Атлас неба" in tab.breadcrumbs.text()
        (folder / "Выпуск 1.cbz").touch()
        tab.refresh.click()
        wait_for(lambda: not tab.jobs)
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
    win = ComicsWindow()
    try:
        assert win.tabs.currentIndex() == 4
        assert win.s.comics_root == str(root)
        assert (win.s.output_format, win.s.workers) == ("azw8", 2)
        tab = win.comics_tab
        wait_for(lambda: not tab.jobs)
        assert [card.title for card in tab.model.entries] == [root.name]
        click_card(tab, 0)
        assert [item.title for item in tab.model.entries] == [
            "Атлас неба", "Город фонарей", "Дальний берег", "Летний выпуск 2", "Летний выпуск 10",
        ]
        assert not scanned
        ids = [card.entry.id for card in tab.model.entries]
        disconnected = root.rename(tmp_path / "Отключена")
        tab.refresh.click()
        wait_for(lambda: not tab.jobs)
        assert "Недоступен" in tab.message.text()
        assert [card.entry.id for card in tab.model.entries] == ids
        assert all(card.entry.availability is Availability.LAST_KNOWN for card in tab.model.entries)
        assert all(card.entry.last_known_present for card in tab.model.entries)
        assert "состояние не проверено" in tab.model.card_index(0).data(Qt.ItemDataRole.ToolTipRole)
        disconnected.rename(root)
        tab.refresh.click()
        wait_for(lambda: not tab.jobs)
        assert [card.entry.id for card in tab.model.entries] == ids
        assert all(card.entry.available for card in tab.model.entries)
        assert win.s.comics_root == str(root)
        win.tabs.setCurrentIndex(0)
        assert win.tabs.currentWidget() is win.convert_tab
    finally:
        win.close()


def test_slow_source_does_not_block_window_or_another_source(app, tmp_path, monkeypatch):
    root, replacement = tmp_path / "Медленная", tmp_path / "Доступная"
    root.mkdir()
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
    win = ComicsWindow(core.Settings(comics_root=str(root)))
    try:
        win.tabs.setCurrentIndex(4)
        wait_for(started.is_set)
        assert len(threads) == 1 and threads[0] != get_ident()
        tab = win.comics_tab
        tick = Event()
        QTimer.singleShot(0, tick.set)
        wait_for(tick.is_set)
        assert tab.jobs
        win.tabs.setCurrentIndex(0)
        tab.choose_folder()
        wait_for(lambda: any(card.title == replacement.name and card.detail == "1 выпуск"
                             for card in tab.model.entries))
        assert not finished.is_set()
        release.set()
        assert finished.wait(timeout=2)
        wait_for(lambda: not tab.jobs)
        row = next(i for i, card in enumerate(tab.model.entries) if card.title == replacement.name)
        tab._open(tab.model.card_index(row))
        assert [entry.title for entry in tab.model.entries] == ["Новый"]
    finally:
        release.set()
        win.close()


def test_legacy_comics_tab_selection_opens_converter_without_touching_data(app, monkeypatch, tmp_path):
    def unavailable(*_args):
        pytest.fail("The removed tab must not be initialized")

    monkeypatch.setattr(comics_tab, "ComicsTab", unavailable)
    index = core.data_dir() / "comics.sqlite3"
    index.write_bytes(b"existing comics index")
    root = str(tmp_path / "Collection")
    core.Settings(last_tab=4, comics_root=root, output_format="azw8", workers=2).save()
    win = MainWindow()
    try:
        assert [win.tabs.tabText(i) for i in range(win.tabs.count())] == [
            "Конвертация", "Библиотека", "Моё чтение", "Полная библиотека",
        ]
        assert win.tabs.currentWidget() is win.convert_tab
        assert (win.s.output_format, win.s.workers) == ("azw8", 2)
    finally:
        win.close()
    assert index.read_bytes() == b"existing comics index"
    assert (core.Settings.load().last_tab, core.Settings.load().comics_root) == (0, root)


@pytest.fixture
def indexed(tmp_path):
    root = tmp_path / "Коллекция"
    root.mkdir()
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    return index, root, index.add(str(root), Event()).source


def refresh(index, source):
    cancelled = Event()
    generation = index.start_scan(source, cancelled)
    catalog = comics_catalog.scan(Path(source.root), cancelled)
    assert index.finish_scan(source, generation, catalog, cancelled)
    return index.read(source.id)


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
    snapshot, = restarted.initialize(str(root.parent / "Старая настройка"), Event())
    assert snapshot.source == first.source
    assert snapshot.catalog == first.catalog
    unchanged = refresh(restarted, source)
    # NTFS can update the directory timestamp after the first enumeration.
    # A rescan preserves identity and file metadata; directory mtime is observational.
    rescanned_folder, = unchanged.catalog.folders[Path(".")]
    assert rescanned_folder.path == folder.path and rescanned_folder.id == folder.id
    assert rescanned_folder.is_folder and rescanned_folder.available
    assert unchanged.catalog.folders.keys() == first.catalog.folders.keys()
    assert unchanged.catalog.folders[Path("Серия")] == [entry]

    issue.write_bytes(b"updated content")
    os.utime(issue, ns=(entry.modified_ns, entry.modified_ns + 2_000_000_000))
    (series / "Новый.cbz").touch()
    updated = refresh(restarted, source).catalog.folders[Path("Серия")]
    added, changed = updated
    assert added.path.name == "Новый.cbz" and added.id not in (folder.id, entry.id)
    assert changed.id == entry.id
    assert (changed.size, changed.modified_ns) == (len(b"updated content"), issue.stat().st_mtime_ns)
    with sqlite3.connect(index.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (5,)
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
    assert comics_index.ComicsIndex(index.path).read(source.id) == partial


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
            if before_commit and sql.lstrip().startswith("UPDATE sources SET scan_result"):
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
            assert comics_index.ComicsIndex(index.path).read(source.id) == previous
            cancelled.set()
        finally:
            resume.set()
        assert pending.result(timeout=5) is not before_commit
    applied = index.read(source.id)
    if before_commit:
        assert applied == previous
    else:
        assert [entry.title for entry in applied.catalog.folders[Path(".")]] == ["Новый", "Прежний"]


def test_stale_scan_cannot_write_after_disabling_or_newer_scan(indexed):
    index, root, first = indexed
    old = index.start_scan(first, Event())
    index.set_active(first.id, False, Event())
    stale = comics_catalog.Catalog(folders={Path("."): [comics_catalog.Entry(Path("Старый.cbz"), False)]})
    assert not index.finish_scan(first, old, stale, Event())
    assert index.read(first.id).catalog.folders[Path(".")] == []

    original = index.set_active(first.id, True, Event()).source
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
        return index.read(original.id)

    with ThreadPoolExecutor() as pool:
        pending = pool.submit(newer_scan)
        try:
            assert newer_started.wait(timeout=5)
            assert not index.finish_scan(original, superseded, stale, Event())
        finally:
            apply_newer.set()
        current = pending.result(timeout=5)
    assert index.read(original.id) == current


@pytest.mark.parametrize("unsupported", [False, True])
def test_bad_index_is_preserved_and_converter_remains_available(app, tmp_path, unsupported):
    db_path = core.data_dir() / "comics.sqlite3"
    if unsupported:
        index = comics_index.ComicsIndex(db_path)
        index.initialize("", Event())
        with sqlite3.connect(db_path) as db:
            db.execute("PRAGMA user_version = 999")
    else:
        db_path.write_bytes(b"Damaged SQLite index")
    before = db_path.read_bytes()
    root = str(tmp_path / "Коллекция")
    config = core.Settings(comics_root=root, output_format="azw8", workers=2)
    config.save()
    win = ComicsWindow()
    try:
        win.tabs.setCurrentIndex(4)
        wait_for(lambda: not win.comics_tab.jobs)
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
        initial = pool.submit(index.initialize, str(root.parent / "Прежний источник"), cancelled)
        try:
            assert started.wait(timeout=5)
            cancelled.set()
            chosen = pool.submit(comics_index.ComicsIndex(path).initialize, str(root), Event())
        finally:
            release.set()
        initial.result(timeout=5)
        selected, = chosen.result(timeout=5)
    assert selected.source.root == str(root)
    assert index.read_all() == [selected]


def use_legacy_schema(index, version):
    with sqlite3.connect(index.path) as db:
        db.execute("DROP TABLE comicinfo")
        db.execute("ALTER TABLE entries DROP COLUMN format")
        for column in ("name", "kind", "resolved_key", "volume_path", "identity_key", "verification"):
            db.execute(f"ALTER TABLE sources DROP COLUMN {column}")
        db.execute("CREATE UNIQUE INDEX one_active_source ON sources(active) WHERE active=1")
        if version == 1:
            db.execute("ALTER TABLE sources DROP COLUMN applied_generation")
            db.execute("UPDATE sources SET scan_result='partial'")
        db.execute(f"PRAGMA user_version={version}")


@pytest.mark.parametrize("version, backup_fails", [(1, False), (2, False), (2, True)])
def test_migration_backs_up_before_preserving_ids(indexed, monkeypatch, version, backup_fails):
    index, root, source = indexed
    (root / "Выпуск.cbz").touch()
    before = refresh(index, source)
    original = before.catalog.folders[Path(".")][0]
    use_legacy_schema(index, version)
    if backup_fails:
        data = index.path.read_bytes()

        def unavailable():
            raise PermissionError("Cannot write the backup")

        monkeypatch.setattr(index, "_backup", unavailable)
        with pytest.raises(PermissionError):
            index.initialize(str(root), Event())
        assert index.path.read_bytes() == data
        return

    migrated, = index.initialize(str(root), Event())
    assert migrated.source.id == source.id and migrated.source.verification == "confirmation"
    entry = migrated.catalog.folders[Path(".")][0]
    assert entry.id == original.id and entry.availability is Availability.LAST_KNOWN
    assert entry.last_known_present
    backup, = root.parent.glob("comics.before-v3-*.sqlite3")
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (version,)
        assert db.execute("SELECT id FROM entries").fetchone() == (original.id,)
        assert db.execute("SELECT id FROM sources").fetchone() == (source.id,)
    (root / "Чужой выпуск.cbz").touch()
    refused = index.refresh(migrated.source, Event())
    assert refused.catalog.folders[Path(".")] == [entry]
    assert refused.source.verification == "confirmation"
    (root / "Чужой выпуск.cbz").unlink()
    confirmed = index.confirm(source.id, Event())
    assert index.refresh(confirmed.source, Event()).catalog.folders[Path(".")][0] == original


def test_disabled_offline_legacy_source_allows_new_independent_root(indexed, tmp_path, monkeypatch):
    index, root, source = indexed
    (root / "Выпуск.cbz").touch()
    original = refresh(index, source).catalog.folders[Path(".")][0]
    use_legacy_schema(index, 2)
    offline = root.rename(tmp_path / "Отключённый том")
    migrated, = index.initialize(str(root), Event())
    assert migrated.source.id == source.id and migrated.source.verification == "confirmation"
    index.set_active(source.id, False, Event())

    independent = tmp_path / "Независимая"
    independent.mkdir()
    identity = r"\\?\Volume{11111111-2222-3333-4444-555555555555}\NewRoot"
    locate = comics_locations.locate

    def locate_new_volume(path):
        if Path(path) == independent:
            return comics_locations.Location(str(independent.resolve()), identity, identity)
        return locate(path)

    monkeypatch.setattr(comics_locations, "locate", locate_new_volume)
    new = index.add(str(independent), Event()).source
    assert new.active and new.id != source.id
    old = index.read(source.id).source
    assert not old.active and not old.identity_key and old.file_count == 1
    with pytest.raises(comics_index.SourceError, match="Сначала подтвердите"):
        index.set_active(source.id, True, Event())
    with pytest.raises(comics_index.SourceError, match="Не удалось подтвердить"):
        index.confirm(source.id, Event())
    with sqlite3.connect(index.path) as db:
        assert db.execute("SELECT id, relative_path FROM entries WHERE source_id=?", (source.id,)).fetchall() == [
            (original.id, original.path.as_posix()),
        ]
    offline.rename(root)
    index.confirm(source.id, Event())
    restored = index.set_active(source.id, True, Event())
    assert restored.source.id == source.id
    assert restored.catalog.folders[Path(".")][0].id == original.id


def test_known_overlap_rejected_for_disabled_unbound_source(indexed, monkeypatch):
    index, root, source = indexed
    child = root / "Вложенная"
    child.mkdir()
    use_legacy_schema(index, 2)
    index.initialize(str(root), Event())
    index.set_active(source.id, False, Event())
    locate = comics_locations.locate

    def locate_without_old_guid(path):
        location = locate(path)
        if Path(path) == root:
            return comics_locations.Location(location.resolved, "", "")
        return location

    monkeypatch.setattr(comics_locations, "locate", locate_without_old_guid)
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.add(str(child), Event())
    assert not index.read(source.id).source.active


def test_confirmed_legacy_sources_cannot_be_enabled_if_they_overlap(indexed):
    index, root, source = indexed
    child = root / "Вложенная"
    child.mkdir()
    use_legacy_schema(index, 2)
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE sources SET active=0")
        db.execute("INSERT INTO sources (id,root,root_key,scan_result) VALUES (?,?,?,'complete')",
                   ("nested", str(child), comics_locations.path_key(str(child))))
    index.initialize(str(root), Event())
    index.confirm(source.id, Event())
    index.confirm("nested", Event())
    assert index.set_active(source.id, True, Event()).source.active
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.set_active("nested", True, Event())
    assert not index.read("nested").source.active


@pytest.mark.parametrize("problem", ["offline", "unknown", "replaced"])
def test_reactivation_rechecks_saved_identity(indexed, monkeypatch, problem):
    index, root, source = indexed
    (root / "Выпуск.cbz").touch()
    original = refresh(index, source).catalog.folders[Path(".")][0]
    saved = index.set_active(source.id, False, Event()).source

    def changed_location(_path):
        if problem == "offline":
            raise FileNotFoundError(root)
        identity = "" if problem == "unknown" else "different-volume"
        return comics_locations.Location(saved.resolved_key, "", identity)

    with monkeypatch.context() as patch:
        patch.setattr(comics_locations, "locate", changed_location)
        warning = "другой носитель" if problem == "replaced" else "подтвердить носитель"
        with pytest.raises(comics_index.SourceError, match=warning):
            index.set_active(source.id, True, Event())
        assert index.read(source.id).source == saved
    assert index.set_active(source.id, True, Event()).catalog.folders[Path(".")][0] == original


def test_independent_sources_survive_restart_and_disable(indexed, tmp_path):
    index, first, source = indexed
    second, third = tmp_path / "Другая", tmp_path / "Третья"
    for folder in (first, second, third):
        folder.mkdir(exist_ok=True)
        (folder / "Одинаковое имя.cbz").write_bytes(b"synthetic fixture")
    other = index.add(str(second), Event()).source
    last = index.add(str(third), Event()).source
    first_snapshot = index.refresh(source, Event())
    other_snapshot = index.refresh(other, Event())
    old_id = first_snapshot.catalog.folders[Path(".")][0].id
    assert old_id != other_snapshot.catalog.folders[Path(".")][0].id
    index.update(other.id, name="Манга из дома", kind="manga", cancelled=Event())
    other_snapshot = index.read(other.id)
    (first / "Новый.cbz").touch()
    index.refresh(source, Event())
    assert index.read(other.id) == other_snapshot
    index.set_active(source.id, False, Event())
    assert index.read(source.id).catalog.folders[Path(".")] == []
    index.set_active(other.id, False, Event())
    index.set_active(last.id, False, Event())
    restarted = comics_index.ComicsIndex(index.path)
    saved = restarted.initialize(str(first), Event())
    assert len(saved) == 3 and not any(item.source.active for item in saved)
    assert saved[1].source.id == other.id and saved[1].source.name == "Манга из дома"
    assert saved[1].source.kind == "manga" and saved[1].source.file_count == 1
    assert saved[1].source.scanned_at_ns == other_snapshot.source.scanned_at_ns
    restored = restarted.set_active(source.id, True, Event())
    issue = next(e for e in restored.catalog.folders[Path(".")] if e.title == "Одинаковое имя")
    assert issue.id == old_id
    assert all((folder / "Одинаковое имя.cbz").read_bytes() == b"synthetic fixture"
               for folder in (first, second, third))


def test_reject_duplicate_and_parent_or_child_even_if_disabled(indexed, tmp_path):
    index, root, source = indexed
    nested = root / "Вложенная"
    nested.mkdir()
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.add(str(root), Event())
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.add(str(tmp_path), Event())
    index.set_active(source.id, False, Event())
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.add(str(nested), Event())
    assert [item.source.id for item in index.read_all()] == [source.id]


@pytest.mark.parametrize("change", ["before", "after", "unknown"])
def test_mocked_windows_volume_change_retains_old_catalog(tmp_path, monkeypatch, change):
    root = tmp_path / "Коллекция"
    root.mkdir()
    old_issue = root / "Старый.cbz"
    old_issue.write_bytes(b"old")
    original_guid = "11111111-2222-3333-4444-555555555555"
    other_guid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    guid = original_guid

    def final_path(_path):
        return f"\\\\?\\Volume{{{guid}}}\\Comics" if guid else ""

    monkeypatch.setattr(comics_locations, "_windows_volume_path", final_path)
    monkeypatch.setattr(comics_locations, "locate",
                        lambda path: comics_locations._windows_location(Path(path), str(Path(path).resolve())))
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(root), Event()).source
    first = index.refresh(source, Event()).catalog.folders[Path(".")][0]
    (root / "Чужой.cbz").write_bytes(b"new")
    scan = comics_catalog.scan
    scanned = []

    def switch_after_scan(path, cancelled):
        nonlocal guid
        scanned.append(path)
        result = scan(path, cancelled)
        guid = other_guid
        return result

    monkeypatch.setattr(comics_catalog, "scan", switch_after_scan)
    if change != "after":
        guid = other_guid if change == "before" else ""
    refreshed = index.refresh(source, Event())
    assert bool(scanned) == (change == "after")
    assert refreshed.source.verification == ("unverified" if change == "unknown" else "mismatch")
    assert refreshed.source.scan_result == "unavailable"
    assert refreshed.source.id == source.id and refreshed.source.identity_key == source.identity_key
    old, = refreshed.catalog.folders[Path(".")]
    assert old.id == first.id and old.availability is Availability.LAST_KNOWN
    assert old_issue.read_bytes() == b"old"


def test_mocked_windows_mount_aliases_overlap(tmp_path, monkeypatch):
    folder, alias, other = (tmp_path / name for name in ("Корень", "Другой путь", "Другая папка"))
    for path in (folder, alias, other):
        path.mkdir()
    volume = "11111111-2222-3333-4444-555555555555"
    suffixes = {folder: r"\Library", alias: r"\LIBRARY\Inner", other: r"\library2"}
    monkeypatch.setattr(comics_locations, "_windows_volume_path",
                        lambda path: f"\\\\?\\Volume{{{volume}}}" + suffixes[path])
    monkeypatch.setattr(comics_locations, "locate",
                        lambda path: comics_locations._windows_location(Path(path), str(Path(path).resolve())))
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    index.add(str(folder), Event())
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.add(str(alias), Event())
    assert index.add(str(other), Event()).source.active


@pytest.mark.skipif(os.name != "nt", reason="Uses the native Windows volume API and NTFS junction")
def test_native_windows_guid_and_junction_are_resolved(tmp_path):
    root = tmp_path / "Книги"
    root.mkdir()
    alias = tmp_path / "Соединение"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(root)], check=True)
    try:
        location = comics_locations.locate(str(root))
        assert comics_locations.VOLUME_PATH.match(location.volume_path)
        assert comics_locations.locate(str(alias)).identity == location.identity
        index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
        index.initialize("", Event())
        index.add(str(root), Event())
        with pytest.raises(comics_index.SourceError, match="перекрывается"):
            index.add(str(alias), Event())
    finally:
        alias.rmdir()


def test_source_manager_and_combined_catalog(app, tmp_path, monkeypatch):
    first, second = tmp_path / "Графические романы", tmp_path / "Манга"
    for root, issue in ((first, "Север"), (second, "Восток")):
        series = root / "Избранное"
        series.mkdir(parents=True)
        (series / f"{issue}.cbz").touch()
        (root / f"{issue} 2.cbz").touch()
        (root / f"{issue} 10.cbz").touch()
    folders = iter((first, second))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(next(folders)))
    win = ComicsWindow()
    try:
        win.show()
        win.tabs.setCurrentIndex(4)
        tab = win.comics_tab
        wait_for(lambda: tab.loaded)
        tab.folders.click()
        dialog = tab.dialog
        wait_for(dialog.isVisible)
        dialog.add.click()
        wait_for(lambda: not tab.jobs)
        dialog.add.click()
        wait_for(lambda: not tab.jobs)
        first_id, second_id = tab.snapshots
        tab.edit_source(first_id, "Графические романы", "comics")
        tab.edit_source(second_id, "Манга", "manga")
        wait_for(lambda: not tab.jobs)
        assert dialog.table.rowCount() == 2
        assert dialog.table.item(0, 3).text() == "3"
        assert dialog.table.item(1, 2).text() == "Манга"
        assert dialog.table.item(1, 4).text() == "Доступен"
        assert dialog.table.item(1, 5).text() != "—"
        capture(dialog, "14-comics-sources.png")
        dialog.close()
        cards = tab.model.entries
        assert [card.title for card in cards] == ["Графические романы", "Манга"]
        assert all(card.entry.is_folder and card.detail == "3 выпуска" for card in cards)
        capture(win, "15-comics-unified.png")
        click_card(tab, 1)
        assert [card.title for card in tab.model.entries] == ["Избранное", "Восток 2", "Восток 10"]
        click_card(tab, 0)
        assert tab.source_id == second_id and [card.title for card in tab.model.entries] == ["Восток"]
        tab.back.click()
        assert tab.source_id == second_id and tab.folder == comics_catalog.ROOT
        tab.back.click()
        assert tab.source_id is None
        click_card(tab, 0)
        assert [card.title for card in tab.model.entries] == ["Избранное", "Север 2", "Север 10"]
        click_card(tab, 0)
        assert tab.source_id == first_id and [card.title for card in tab.model.entries] == ["Север"]
        tab.breadcrumbs.linkActivated.emit("0")

        tab.folders.click()
        dialog.table.selectRow(0)
        old_id = next(card.entry.id for card in tab.model.entries if card.source.id == first_id)
        dialog.toggle.click()
        wait_for(lambda: not tab.jobs)
        assert {card.source.id for card in tab.model.entries} == {second_id}
        assert "Отключён" in dialog.table.item(0, 4).text()
        dialog.toggle.click()
        wait_for(lambda: not tab.jobs)
        assert next(card.entry.id for card in tab.model.entries if card.source.id == first_id) == old_id

        moved = first.rename(tmp_path / "Отключённый диск")
        (second / "Восток 11.cbz").touch()
        dialog.refresh_all.click()
        wait_for(lambda: not tab.jobs)
        assert "Недоступен" in dialog.table.item(0, 4).text()
        assert dialog.table.item(1, 3).text() == "4"
        assert next(card.detail for card in tab.model.entries if card.source.id == second_id) == "4 выпуска"
        assert all(card.entry.availability is Availability.LAST_KNOWN for card in tab.model.entries
                   if card.source.id == first_id)
        moved.rename(first)
        dialog.table.selectRow(0)
        dialog.refresh.click()
        wait_for(lambda: not tab.jobs)
        assert dialog.table.item(0, 4).text() == "Доступен"
        assert next(card.entry.id for card in tab.model.entries if card.source.id == first_id) == old_id
    finally:
        win.close()
