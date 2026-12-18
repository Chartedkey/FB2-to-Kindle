import os
import subprocess
import sys
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QListView, QMenu

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_catalog, comics_covers, comics_index, core
from fb2kindle.comics_catalog import ROOT, Availability, Catalog, Entry, ReleaseFacts
from fb2kindle.comics_index import Snapshot, Source
from fb2kindle.comics_metadata_store import MetadataStore
from fb2kindle.ui.comics_catalog_view import AVAILABILITY_ROLE, COVER_ROLE, DETAILS_ROLE, SECTION_ROLE, TILE_SIZE
from fb2kindle.ui.comics_tab import ComicsTab
from fb2kindle.ui.main_window import MainWindow
from test_comics import app, capture, click_card, wait_for_events
from test_comics_covers import archive, illustrated_cover
from test_comics_metadata import xml

PALETTES = [
    ("#183549", "#23546D", "#E1AD63"),
    ("#3B243E", "#693754", "#EE8767"),
    ("#133B38", "#2B6760", "#E0AA58"),
    ("#252B53", "#495482", "#98C9D1"),
    ("#362F40", "#654856", "#FDAF79"),
]


def seed_issue(root, name, title, palette=0, **fields):
    path = root / (name + ".cbz")
    path.parent.mkdir(parents=True, exist_ok=True)
    members = [("1.png", illustrated_cover(title or name, PALETTES[palette]))]
    if title is not None:
        members.append(("ComicInfo.xml", xml(Title=title, **fields)))
    archive(path, members)
    return path


def test_counts_live_and_partial_records_without_count_from_xml(tmp_path):
    root = tmp_path / "Collection"
    root.mkdir()
    paths = [root / "Shelf" / "Nested" / "1.cbz", root / "Shelf" / "2.cbz", root / "3.cbz"]
    for path in paths:
        path.parent.mkdir(exist_ok=True, parents=True)
        archive(path, [("ComicInfo.xml", xml(Title=path.stem, Count="500", Number="1.5a",
                                            LanguageISO="rus" if path == paths[0] else "unknown"))])
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(root), Event()).source
    first = index.refresh(source, Event())
    assert first.catalog.summaries[ROOT].issues == 3
    assert first.catalog.summaries[Path("Shelf")].issues == 2

    store = MetadataStore(index.path)
    for job in store.plan():
        store.process(job, Event())
    snap = index.read(source.id)
    parent = snap.catalog.summaries[Path("Shelf")]
    assert parent.issues == 2 and parent.languages == {"ru": 1}
    facts = next(facts for facts in snap.catalog.release_facts.values() if facts.language)
    assert facts.number == "1.5a" and facts.language == "ru"
    assert len(snap.catalog.release_facts) == 3
    paths[1].unlink()
    shot = index.refresh(snap.source, Event())
    assert shot.catalog.summaries[ROOT].issues == 2
    assert shot.catalog.summaries[Path("Shelf")].issues == 1

    root.rename(tmp_path / "Offline")
    offline = index.refresh(shot.source, Event())
    assert offline.catalog.summaries[ROOT].issues == 2
    assert offline.catalog.summaries[Path("Shelf")].unverified == 1
    assert offline.catalog.summaries[Path("Shelf")].languages == {"ru": 1}
    assert offline.catalog.folders[Path("Shelf")][-1].availability is Availability.LAST_KNOWN
    assert not offline.catalog.folders[Path("Shelf")][-1].last_known_present


def test_aggregate_updates_only_ancestors():
    folder = Path("Group")
    nested = folder / "Nested"
    path = nested / "01.cbz"
    item = Entry(path, False, id="issue")
    catalog = Catalog(folders={ROOT: [Entry(folder, True, id="folder")],
                               folder: [Entry(nested, True, id="nested")], nested: [item]},
                      release_facts={"issue": ReleaseFacts("1", "zh-Hant")})
    catalog.summarize()
    assert catalog.summaries[ROOT].languages == {"zh": 1}
    parents = catalog.apply_metadata(item.id, path, "Новый выпуск", ReleaseFacts("2", "en"))
    assert list(parents) == [nested, folder, ROOT]
    assert all(catalog.summaries[parent].languages == {"en": 1} for parent in parents)
    assert catalog.metadata_titles[item.id] == "Новый выпуск"
    catalog.apply_metadata(item.id, path, "", ReleaseFacts())
    assert catalog.summaries[ROOT].languages == {} and catalog.summaries[ROOT].issues == 1


def find_card(tab, label, caption=None):
    return next(i for i, card in enumerate(tab.model.entries)
                if card.title == label and (caption is None or card.caption == caption))


def ready(tab):
    return (not tab.jobs and not tab.covers.timer.isActive()
            and tab.metadata.timer.interval() == 60_000 and not tab.metadata.pending)


def test_added_source_stays_a_single_folder_alongside_existing_sources(app, tmp_path, monkeypatch):
    blame, fables = tmp_path / "BLAME!", tmp_path / "Fables"
    seed_issue(blame, "Том 01", None, 0)
    seed_issue(fables, "Fables 10", None, 1)
    seed_issue(fables, "Fables 2", None, 2)
    seed_issue(fables / "Дополнения", "История", None, 3)
    index = comics_index.ComicsIndex(core.data_dir() / "comics.sqlite3")
    index.initialize("", Event())
    saved = index.refresh(index.add(str(blame), Event()).source, Event())

    win = MainWindow()
    try:
        win.show()
        win.tabs.setCurrentIndex(4)
        tab = win.comics_tab
        wait_for_events(lambda: tab.loaded and len(tab.model.entries) == 1)
        assert tab.model.entries[0].entry.id == saved.source.id
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(fables))
        tab.add.click()
        wait_for_events(lambda: len(tab.model.entries) == 2 and ready(tab))
        assert [card.title for card in tab.model.entries] == ["BLAME!", "Fables"]
        assert all(card.entry.is_folder and tab.covers.pixmap(row)
                   for row, card in enumerate(tab.model.entries))
        assert tab.summary.text() == "2 коллекции · 4 выпуска"
        capture(win, "32-comics-source-folders.png")

        click_card(tab, find_card(tab, "Fables"))
        assert [card.title for card in tab.model.entries] == ["Дополнения", "Fables 2", "Fables 10"]
        click_card(tab, find_card(tab, "Дополнения"))
        assert [card.title for card in tab.model.entries] == ["История"]
        tab.breadcrumbs.linkActivated.emit("1")
        assert tab.folder == ROOT and tab.source_id is not None
        tab.back.click()
        click_card(tab, find_card(tab, "BLAME!"))
        assert tab.model.entries[0].entry.id == saved.catalog.folders[ROOT][0].id
    finally:
        win.close()


def test_catalog_views_sections_sources_and_offline_screenshots(app, tmp_path, monkeypatch):
    books = tmp_path / "Графические романы"
    manga = tmp_path / "Манга"
    shelf = books / "Северный ветер"
    seed_issue(shelf / "Архив неба", "01", "Карта ветров", 0, LanguageISO="RUS", Number="1")
    path = seed_issue(shelf, "02", "Город фонарей", 1, LanguageISO="en", Number="2.5a")
    seed_issue(shelf, "03", None, 2)
    seed_issue(books / "Избранное", "01", "Огни на берегу", 3, LanguageISO="ru", Number="7")
    seed_issue(books / "Тихая орбита", "01", "Тихая орбита", 3, LanguageISO="en")
    seed_issue(manga / "Избранное", "01", "Письма из Ито", 4, LanguageISO="jpn", Number="4")
    seed_issue(manga / "Белый прилив", "01", "Белый прилив", 2, LanguageISO="ja")
    seed_issue(manga, "01 - Дальний берег", "Дальний берег", 2, LanguageISO="ja", Number="15")
    win = MainWindow()
    try:
        win.resize(1320, 940)
        win.show()
        win.tabs.setCurrentIndex(4)
        tab = win.comics_tab
        wait_for_events(lambda: tab.loaded)
        assert tab.add.isVisible() and tab.empty.isVisible() and not tab.refresh.isEnabled()
        assert tab.summary.text() == "0 коллекций · 0 выпусков"
        capture(win, "23-comics-view-empty.png")
        current_root = books
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(current_root))
        tab.add.click()
        wait_for_events(lambda: tab.loaded and bool(tab.snapshots) and not tab.jobs)
        current_root = manga
        tab.add.click()
        wait_for_events(lambda: len(tab.snapshots) == 2 and ready(tab))
        assert tab.summary.text() == "2 коллекции · 8 выпусков"
        assert tab.model.sections == {}
        assert [card.title for card in tab.model.entries] == ["Графические романы", "Манга"]
        assert sum(tab.model.card_index(row).data(COVER_ROLE) is not None
                   for row in range(len(tab.model.entries))) == 2
        capture(win, "24-comics-view-tile.png")

        with monkeypatch.context() as patch:
            calls = []

            def tracked(operation):
                def run(*args, **kwargs):
                    calls.append(operation.__name__)
                    return operation(*args, **kwargs)
                return run

            patch.setattr(comics_catalog, "scan", tracked(comics_catalog.scan))
            patch.setattr(comics_covers, "_open_local_archive", tracked(comics_covers._open_local_archive))
            ids = [card.entry.id for card in tab.model.entries]
            tab.list_mode.click()
            assert tab.grid.viewMode() == QListView.ViewMode.ListMode
            assert tab.list_mode.isChecked() and [card.entry.id for card in tab.model.entries] == ids
            wait_for_events(lambda: tab.grid.visualRect(tab.model.card_index(1)).width() > TILE_SIZE.width())
            capture(win, "25-comics-view-list.png")
            tab.tiles.click()
            assert tab.grid.viewMode() == QListView.ViewMode.IconMode
            assert tab.tiles.isChecked() and tab.folder == ROOT
            wait_for_events(lambda: ready(tab))
            assert calls == []

        click_card(tab, find_card(tab, "Манга"))
        assert set(tab.model.sections.values()) == {"Коллекции", "Отдельные произведения"}
        click_card(tab, find_card(tab, "Избранное"))
        wait_for_events(lambda: tab.model.card_index(0).data(COVER_ROLE) is not None)
        assert tab.model.sections == {} and "Манга" in tab.breadcrumbs.text()
        capture(win, "26-comics-view-nested.png")
        tab.breadcrumbs.linkActivated.emit("0")
        click_card(tab, find_card(tab, "Графические романы"))
        click_card(tab, find_card(tab, "Северный ветер"))
        assert tab.folder == Path("Северный ветер")
        assert tab.summary.text() == "1 коллекция · 3 выпуска"
        assert tab.model.card_index(find_card(tab, "Город фонарей")).data(DETAILS_ROLE) == "№ 2.5a · EN"
        assert tab.model.card_index(find_card(tab, "03")).data(DETAILS_ROLE) == ""
        wait_for_events(lambda: all(tab.model.card_index(row).data(COVER_ROLE) is not None
                                    for row in range(len(tab.model.entries))))
        capture(win, "27-comics-view-mixed.png")

        actions = []
        calls = []
        monkeypatch.setattr(tab, "_edit_cover", lambda card: calls.append(card.title))
        monkeypatch.setattr(tab, "_show_issue", lambda card: calls.append(card.title))
        for label in ("Архив неба", "Город фонарей"):
            index = tab.model.card_index(find_card(tab, label))
            tab._card_menu(tab.grid.visualRect(index).center())
            menu = QApplication.activePopupWidget()
            assert isinstance(menu, QMenu)
            action, = menu.actions()
            actions.append(action.text())
            action.trigger()
            menu.close()
        assert actions == ["Изменить обложку", "Сведения о выпуске"]
        assert calls == ["Архив неба", "Город фонарей"]

        tab.list_mode.click()
        assert tab.folder == Path("Северный ветер")
        tab.tiles.click()
        tab.back.click()
        wait_for_events(lambda: ready(tab))
        path.unlink()
        tab.refresh.click()
        wait_for_events(lambda: ready(tab))
        moved = books.rename(tmp_path / "Отключённый диск")
        tab.refresh.click()
        wait_for_events(lambda: ready(tab))
        tab.breadcrumbs.linkActivated.emit("0")
        assert "по сохранённым данным" in tab.summary.text() and "7 выпусков" in tab.summary.text()
        click_card(tab, find_card(tab, "Графические романы"))
        index = tab.model.card_index(find_card(tab, "Северный ветер"))
        assert index.data(AVAILABILITY_ROLE) == "Источник недоступен"
        assert index.data(DETAILS_ROLE) == "2 выпуска · RU"
        assert index.data(COVER_ROLE) is not None
        capture(win, "28-comics-view-offline.png")
        assert moved.is_dir()
    finally:
        win.close()


def synthetic_source(root, jobs=10_000):
    source = Source("scale-test", str(root), "unavailable", "Архив", "mixed", True, 1, jobs, "", "", "", "offline")
    folders = [Entry(Path(f"Серия {i}"), True, id=f"folder-{i}", availability=Availability.LAST_KNOWN)
               for i in range(6)]
    catalog = Catalog(folders={ROOT: [*folders, *(
        Entry(Path(f"Выпуск {i}.cbz"), False, id=f"issue-{i}", availability=Availability.LAST_KNOWN)
        for i in range(jobs))]})
    for folder in folders:
        catalog.folders[folder.path] = []
    catalog.summarize()
    return Snapshot(source, catalog)


def test_large_catalog_keeps_geometry_and_scroll_on_updates(app, tmp_path):

    tab = ComicsTab(core.Settings())
    tab.resize(1180, 730)
    snapshot = synthetic_source(tmp_path)
    tab.snapshots[snapshot.source.id] = snapshot
    tab.source_id = snapshot.source.id
    tick = Event()
    try:
        tab.show()
        QTimer.singleShot(0, tick.set)
        tab._show_folder()
        wait_for_events(tick.is_set)
        assert len(tab.model.entries) == 10_006
        assert tab.grid.layoutMode() == QListView.LayoutMode.Batched
        assert "10 000 выпусков" in tab.summary.text()
        tab.list_mode.click()
        bar = tab.grid.verticalScrollBar()
        last = tab.model.card_index(len(tab.model.entries) - 1)

        def laid_out():
            rect = tab.grid.visualRect(last)
            return (rect.width() > TILE_SIZE.width() and rect.top() > tab.grid.viewport().height()
                    and bar.maximum() > 0)

        wait_for_events(laid_out)
        bar.setValue(bar.maximum() // 3)
        original = bar.value()
        assert original > 0

        def visible_card():
            return next((index for y in range(8, 160, 12)
                         if (index := tab.grid.indexAt(QPoint(tab.grid.spacing() + 5, y))).isValid()
                         and tab.model.card(index) is not None), None)

        wait_for_events(visible_card)
        position = visible_card()
        assert tab.model.card(position) is not None
        assert tab.model.card_row(position) > 1000
        card = tab.model.card(position)
        tab._metadata_changed(snapshot.source, card.entry.id, card.entry.path, "Сохранённое название",
                              ReleaseFacts("7", "en"))
        assert position.data() == "Сохранённое название"
        assert position.data(DETAILS_ROLE) == "№ 7 · EN"
        row = tab.model.card_row(position)
        request = tab.covers._request(row)
        thumb = QPixmap(32, 48)
        thumb.fill(Qt.GlobalColor.blue)
        tab.covers.images[request.key] = thumb
        tab.covers.changed.emit(row)
        QApplication.processEvents()
        assert position.data(COVER_ROLE).cacheKey() == thumb.cacheKey()
        assert bar.value() == original and tab.folder == ROOT
    finally:
        tab.shutdown()
        tab.close()


@pytest.mark.parametrize("factor", ["1", "1.25", "1.5"])
def test_scales_and_resizes_without_clipping_catalog_controls(factor, tmp_path):
    env = dict(os.environ, QT_SCALE_FACTOR=factor, QT_QPA_PLATFORM="offscreen", APPDATA=str(tmp_path))
    result = subprocess.run([sys.executable, __file__, "--scale", factor, str(tmp_path)], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def check_scale(factor, path):
    app = QApplication([])
    tab = ComicsTab(core.Settings())
    try:
        tab.show()
        for width, height in ((1280, 760), (700, 560)):
            tab.resize(width, height)
            app.processEvents()
            assert tab.empty.isVisible()
            for label in tab.empty.findChildren(QLabel):
                assert label.height() >= label.heightForWidth(label.width())
                assert label.width() == tab.empty.layout().contentsRect().width()

        snap = synthetic_source(path, jobs=8)
        tab.snapshots[snap.source.id] = snap
        tab.source_id = snap.source.id
        tab.resize(1280, 760)
        tab._show_folder()
        app.processEvents()
        assert abs(tab.devicePixelRatioF() - factor) < 0.02

        def columns():
            boxes = [tab.grid.visualRect(tab.model.card_index(i)) for i in range(6)]
            assert all(box.isValid() and box.right() < tab.grid.viewport().width() for box in boxes)
            return sum(box.y() == boxes[0].y() for box in boxes)

        wide = columns()
        for width, height in ((840, 620), (700, 560)):
            tab.resize(width, height)
            app.processEvents()
            tab.grid.doItemsLayout()
            app.processEvents()
            assert columns() < wide
            assert all(tab.rect().contains(widget.geometry()) for widget in (tab.add, tab.refresh, tab.folders))
        tab.list_mode.click()
        app.processEvents()
        assert tab.grid.visualRect(tab.model.card_index(0)).width() > TILE_SIZE.width()
        assert tab.grid.visualRect(tab.model.card_index(0)).left() == (
            tab.grid.visualRect(tab.model.card_index(1)).left())
    finally:
        tab.shutdown()
        tab.close()


if __name__ == "__main__" and sys.argv[1] == "--scale":
    check_scale(float(sys.argv[2]), Path(sys.argv[3]))
