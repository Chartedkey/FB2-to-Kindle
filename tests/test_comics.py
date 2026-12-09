import os
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Event, get_ident

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_catalog, core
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
        assert core.Settings.load().comics_root == str(root)
        wait_for(lambda: tab.result is None)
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
        shutil.rmtree(root)
        tab.refresh.click()
        wait_for(lambda: tab.result is None)
        assert "Папка недоступна" in tab.message.text()
        assert not tab.model.entries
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
        assert started.wait(timeout=2)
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
