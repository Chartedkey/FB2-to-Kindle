import sys
import time
from pathlib import Path
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import make_library
from fb2kindle import core, livelib_import, reading
from fb2kindle.ui.main_window import MainWindow, create_app
from fb2kindle.ui.reading_dialogs import EntryDialog
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QDialog, QPushButton


def wait(app, cond, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(.01)
    return False


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = make_library(tmp_path / "Книги")
    settings = core.Settings(library_root=str(root), kindle_root=str(tmp_path / "Kindle"), wiki_enabled=False)
    app = create_app([])
    win = MainWindow(settings)
    win.show()
    win.tabs.setCurrentIndex(1)
    assert wait(app, lambda: win.library_tab.scanned_once)
    yield app, win
    win.close()
    app.processEvents()


def test_library_tracker_recommendations_and_reset(window):
    app, win = window
    tracker = win.reading_tab
    assert tracker is not None
    assert win.tabs.tabText(2) == "Моё чтение"
    lib = win.library_tab
    g = next(g for g in lib.groups if g.name == "Айзек Азимов")
    book = next(b for b in g.books if b.title == "Я, робот")
    conversion_before = dict(lib.status)
    entry = reading.Entry.from_book(book)
    entry.status, entry.rating = "read", 5
    assert tracker.save_entry(entry)
    assert tracker.entry_for_book(book).rating == 5
    assert lib.status == conversion_before
    lib.show_author(g.key)
    assert lib.book_rows[str(book.path)].reading_chip.text() == "Прочитано · ★★★★★"
    tracker.go("recs")
    tracker.store.set_pref("rec_source", "local")
    tracker.refresh()
    assert book.title not in [c["title"] for c in tracker.candidates]
    tracker.find_in_library("Конец Вечности", "Айзек Азимов")
    assert win.tabs.currentWidget() is lib
    assert lib.current_book.title == "Конец Вечности"
    tracker.find_in_library("Совсем другое название", "Айзек Азимов")
    assert lib.ed_search.text() == "Совсем другое название"
    assert lib.btn_reading_author.isVisible()
    lib.search_reading_author()
    assert lib.ed_search.text() == "Айзек Азимов"
    lib.reset_data(confirm=False)
    assert wait(app, lambda: lib.scanned_once and not lib.scanning)
    assert tracker.store.get(entry.key).rating == 5
    tracker.undo()
    assert tracker.store.get(entry.key) is None
    assert lib.status == conversion_before


def test_livelib_preview_cancel_and_confirm(window, monkeypatch):
    app, win = window
    win.tabs.setCurrentIndex(2)
    tab = win.reading_tab
    tab.go("read")
    old = reading.Entry("Сохранена", "Автор", status="read", rating=5, note="Запись")
    tab.store.save(old)
    new = reading.Entry("Новая книга", "Автор", status="read", refs=["book:15"])

    def fake_load(link, cancel, progress):
        progress(2, 2)
        return [old, new]

    monkeypatch.setattr(livelib_import, "load", fake_load)
    launch = next(button for button in tab.scroll.widget().findChildren(QPushButton)
                  if button.text() == "Импорт из LiveLib…")

    def preview(confirm):
        dialog = tab.import_dialog
        dialog.link.setText("https://www.livelib.ru/users/123/books/read")
        dialog.load_button.click()
        ready = wait(app, lambda: dialog.preview.topLevelItemCount() == 2, seconds=4)
        before = tab.store.get(new.key)
        labels = [dialog.preview.topLevelItem(i).text(2) for i in range(2)] if ready else []
        if confirm and ready:
            dialog.import_button.click()
        else:
            dialog.reject()
        return ready, before, labels

    def use(confirm):
        result = []
        QTimer.singleShot(0, lambda: result.append(preview(confirm)))
        launch.click()
        assert result == [(True, None, ["Уже прочитана", "Добавить"])]

    use(False)
    assert tab.store.all() == [old]
    use(True)
    assert tab.store.get(new.key) == new and tab.store.get(old.key) == old
    assert tab.view == "read"


def test_livelib_cancel_during_background_load(window, monkeypatch):
    app, win = window
    tab = win.reading_tab
    started, cancelled = Event(), Event()

    def fake_load(link, cancel, progress):
        started.set()
        if cancel.wait(4):
            cancelled.set()
        return []

    monkeypatch.setattr(livelib_import, "load", fake_load)

    def close_while_loading():
        dialog = tab.import_dialog
        dialog.link.setText("https://www.livelib.ru/users/123/books/read")
        dialog.load_button.click()
        wait(app, started.is_set, seconds=4)
        dialog.reject()

    QTimer.singleShot(0, close_while_loading)
    tab.import_from_livelib()
    assert wait(app, cancelled.is_set)
    assert tab.store.all() == []


def test_dialog_precision_and_dark_palette(window):
    app, win = window
    old = app.palette()
    dark = QPalette(old)
    dark.setColor(QPalette.ColorRole.Window, QColor("#111111"))
    dark.setColor(QPalette.ColorRole.ButtonText, QColor("white"))
    app.setPalette(dark)
    dialog = EntryDialog(reading.Entry("Книга", "Автор"), win, read=True)
    dialog.show()
    app.processEvents()
    assert dialog.save_button.text() == "Сохранить"
    assert dialog.save_button.palette().color(QPalette.ColorRole.ButtonText).name() == "#ffffff"
    assert dialog.save_button.palette().color(QPalette.ColorRole.Button).name() == "#005fb8"
    cancel = next(b for b in dialog.findChildren(__import__('PySide6.QtWidgets', fromlist=['QPushButton']).QPushButton)
                  if b.text() == "Отмена")
    assert cancel.palette().color(QPalette.ColorRole.ButtonText).name() == "#1b1b1b"
    assert dialog.palette().color(QPalette.ColorRole.Window).lightness() > 200
    dialog.rating.setCurrentIndex(5)
    dialog.precision.setCurrentIndex(dialog.precision.findData("year"))
    dialog.year.setValue(2024)
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.entry.finished == "2024" and dialog.entry.rating == 5
    win.reading_tab.save_entry(dialog.entry)
    assert len(reading.completed(win.reading_tab.store.all(), 2024)) == 1
    assert reading.completed(win.reading_tab.store.all(), 2024, month=1) == []
    app.setPalette(old)


def test_broken_history_does_not_block_converter(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    path = core.data_dir() / "reading.sqlite3"
    original = b'not a sqlite database'
    path.write_bytes(original)
    app = create_app([])
    win = MainWindow(core.Settings(wiki_enabled=False))
    assert win.reading_tab is None
    assert [win.tabs.tabText(i) for i in range(win.tabs.count())] == [
        "Конвертация", "Библиотека", "Моё чтение", "Полная библиотека",
    ]
    assert path.read_bytes() == original
    assert win.convert_tab is not None
    win.close()
    app.processEvents()


def test_broken_catalog_keeps_history_available(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    path = core.data_dir() / "editorial.sqlite3"
    original = b'not a catalog database'
    path.write_bytes(original)
    app = create_app([])
    win = MainWindow(core.Settings(wiki_enabled=False))
    tracker = win.reading_tab
    assert tracker is not None and tracker.catalog is None
    assert tracker.save_entry(reading.Entry("Моя книга", "Мой автор", "read"))
    tracker.go("recs")
    assert tracker.store.all()[0].title == "Моя книга"
    assert path.read_bytes() == original
    win.close()
    app.processEvents()


def test_covers_in_overview_list_and_recommendations(window):
    from PySide6.QtWidgets import QLabel, QTreeWidget
    from PySide6.QtGui import QImage
    app, win = window
    tracker = win.reading_tab
    group = next(g for g in win.library_tab.groups if g.name == 'Айзек Азимов')
    book = next(b for b in group.books if b.title == 'Я, робот')
    entry = reading.Entry.from_book(book)
    entry.status = 'read'
    tracker.save_entry(entry)
    source = QImage.fromData(core.read_cover(book.path))
    expected = source.pixelColor(source.width() // 2, source.height() // 2).name()
    def loaded():
        labels = [l for l in tracker.findChildren(QLabel, 'readingCover') if l.toolTip() == book.title and l.isVisible()]
        return any(l.pixmap().toImage().pixelColor(24, 36).name() == expected for l in labels)
    win.tabs.setCurrentIndex(2)
    tracker.go('overview')
    assert wait(app, loaded)
    tracker.go('read')
    app.processEvents()
    tree = next(t for t in tracker.findChildren(QTreeWidget) if t.isVisible())
    assert not tree.topLevelItem(0).icon(0).isNull()
    tracker.store.set_pref('rec_source', 'local')
    tracker.go('recs')
    app.processEvents()
    assert any(l.isVisible() for l in tracker.findChildren(QLabel, 'readingCover'))


def test_partial_recommendations_and_check_now_preserve_progress(window, monkeypatch):
    from PySide6.QtWidgets import QLabel
    app, win = window
    tracker = win.reading_tab
    doc = {'id': 'collection:10', 'kind': 'collection', 'title': 'Тестовая подборка',
           'url': 'https://www.livelib.ru/selection/10', 'complete': False, 'page': 2,
           'expected': 100, 'books': [], 'staged': {'book:500': {'ref': 'book:500',
               'title': 'Полученная книга', 'author': 'Новый автор', 'genres': [],
               'url': 'https://www.livelib.ru/book/500'}}}
    tracker.catalog.put(doc)
    tracker.catalog.set_state('active_task', {'type': 'document', 'id': doc['id'], 'page': 1, 'loading': False})
    win.tabs.setCurrentIndex(2)
    tracker.go('recs')
    app.processEvents()
    assert [c['title'] for c in tracker.candidates] == ['Полученная книга']
    assert 'частично загружено: 1' in tracker.network_status.text()
    labels = [label.text() for label in tracker.findChildren(QLabel) if label.isVisible()]
    assert any('1 из 100' in text for text in labels)
    assert any('Подборка загружена частично' in text for text in labels)
    monkeypatch.setattr(tracker, 'network_tick', lambda: None)
    for _ in range(3):
        tracker.check_now()
    assert tracker.catalog.documents() == [doc]
    assert tracker.catalog.state('enabled') is True


def test_weekly_start_does_not_reset_legacy_partial_catalog(window, monkeypatch):
    app, win = window
    tracker = win.reading_tab
    doc = {'id': 'collection:10', 'kind': 'collection', 'title': 'Сохранённая',
           'url': 'https://www.livelib.ru/selection/10', 'complete': False, 'page': 2,
           'expected': 100, 'books': [], 'staged': {'book:500': {'ref': 'book:500',
               'title': 'Книга', 'author': 'Автор', 'genres': []}}}
    tracker.catalog.put(doc)
    tracker.catalog.set_state('weekly', True)
    monkeypatch.setattr(tracker.catalog, 'run_batch', lambda *a, **k: None)
    tracker.network_tick()
    assert wait(app, lambda: not tracker.worker.is_alive())
    assert tracker.catalog.documents() == [doc]
    assert tracker.catalog.state('last_cycle') > 0


def test_not_interested_replaces_recommendation_and_can_restore_after_restart(window, tmp_path):
    from PySide6.QtWidgets import QPushButton, QListWidget
    app, win = window
    tracker = win.reading_tab
    books = [{'ref': f'book:{i}', 'title': f'Книга {i}', 'author': f'Автор {i}', 'genres': []}
             for i in range(1, 14)]
    tracker.catalog.put({'id': 'collection:1', 'kind': 'collection', 'title': 'Подборка',
        'url': 'https://www.livelib.ru/selection/1', 'complete': True, 'books': books})
    planned = reading.Entry(books[0]['title'], books[0]['author'], 'wish', rating=4, note='Сохранить заметку')
    tracker.save_entry(planned)
    tracker.store.set_pref('taste', {'authors': ['Любимый автор'], 'genres': ['Детективы']})
    before_entries = tracker.store.all()
    before_taste = tracker.store.pref('taste')
    win.tabs.setCurrentIndex(2)
    tracker.go('recs')
    app.processEvents()
    original = tracker.candidates[0]
    assert original['key'] == planned.key
    dismiss = next(b for b in tracker.findChildren(QPushButton) if b.text() == 'Не интересует' and b.isVisible())
    dismiss.click()
    app.processEvents()
    assert original['key'] not in [c['key'] for c in tracker.candidates]
    assert len(tracker.candidates) == 12 and tracker.candidates[-1]['title'] == 'Книга 13'
    assert tracker.store.all() == before_entries
    assert tracker.store.pref('taste') == before_taste
    reopened = reading.ReadingStore(tracker.store.path)
    assert reopened.pref('dismissed_recommendations')[0]['refs'] == ['book:1']
    backup = tmp_path / 'reading-backup.sqlite3'
    reopened.backup(backup)
    assert reading.ReadingStore(backup).pref('dismissed_recommendations') == reopened.pref('dismissed_recommendations')
    tracker.store = reopened
    tracker.refresh()
    assert original['key'] not in [c['key'] for c in tracker.candidates]
    selected = []
    def restore_in_dialog():
        dialog = next(d for d in tracker.findChildren(QDialog) if d.isVisible())
        selected.append(dialog.findChild(QListWidget).currentItem().data(Qt.ItemDataRole.UserRole))
        next(b for b in dialog.findChildren(QPushButton) if b.text() == 'Вернуть в рекомендации').click()
    QTimer.singleShot(0, restore_in_dialog)
    tracker.show_dismissed()
    assert selected == [original['key']]
    assert reopened.pref('dismissed_recommendations') == []
    assert original['key'] in [c['key'] for c in tracker.candidates]
    assert tracker.store.all() == before_entries


def test_library_mark_read_and_add_book_suggestions(window):
    from PySide6.QtWidgets import QApplication, QPushButton

    app, win = window
    lib, tracker = win.library_tab, win.reading_tab
    group = next(g for g in lib.groups if g.name == "Айзек Азимов")
    book = next(b for b in group.books if b.title == "Я, робот")
    original = book.path.read_bytes()
    lib.show_author(group.key)

    def mark():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, EntryDialog)
        assert dialog.precision.currentData() == "unknown"
        dialog.rating.setCurrentIndex(4)
        dialog.save_button.click()

    for _ in range(2):
        QTimer.singleShot(0, mark)
        lib.book_rows[str(book.path)].read_action.click()
    entry, = tracker.store.all()
    assert (entry.status, entry.rating, entry.finished, entry.paths) == ("read", 4, "", [str(book.path)])
    assert reading.completed(tracker.entries) == [entry]
    assert book.path.read_bytes() == original
    assert lib.status_of(book) == "none"

    win.tabs.setCurrentIndex(2)
    add = next(button for button in tracker.findChildren(QPushButton) if button.text() == "Добавить книгу…")

    def select_suggestion():
        dialog = QApplication.activeModalWidget()
        dialog.title.setText("робот")
        item = dialog.suggestions.item(0)
        assert item.text() == "Я, робот  ·  Айзек Азимов"
        dialog.suggestions.itemActivated.emit(item)
        assert dialog.author.text() == "Айзек Азимов"
        assert dialog.rating.currentData() == 4
        dialog.save_button.click()

    QTimer.singleShot(0, select_suggestion)
    add.click()
    assert tracker.store.all() == [entry]

    def add_manually():
        dialog = QApplication.activeModalWidget()
        dialog.title.setText("Вне библиотеки")
        dialog.author.setText("Другой автор")
        assert not dialog.suggestions.isVisible()
        dialog.save_button.click()

    QTimer.singleShot(0, add_manually)
    add.click()
    manual = tracker.store.get(reading.identity("Вне библиотеки", "Другой автор"))
    assert manual and not manual.paths


def test_cycle_order_overrides_and_conversion(window):
    from fixtures import fb2
    from fb2kindle import library
    from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QSpinBox

    app, win = window
    lib = win.library_tab
    folder = Path(lib.s.library_root) / "Мьевилль Чайна"
    first = folder / "Первая книга.fb2"
    first.write_bytes(fb2("Первая книга", "Чайна", "Мьевилль", series="Fantasy World", num=1))
    for filename, number in (("Последняя книга", 10), ("Без номера", "3?")):
        (folder / f"{filename}.fb2").write_bytes(fb2(filename, "Чайна", "Мьевилль", series="Бас-Лаг", num=number))
    original = first.read_bytes()
    lib.rescan()
    assert wait(app, lambda: not lib.scanning)
    lib.group_mode.setCurrentIndex(1)
    lib.show_cycle("fantasy world")
    assert lib.current_book.path == first

    def edit():
        dialog = QApplication.activeModalWidget()
        dialog.findChild(QLineEdit).setText("Бас-Лаг")
        dialog.findChild(QSpinBox).setValue(1)
        next(button for button in dialog.findChildren(QPushButton) if button.text() == "Сохранить").click()

    QTimer.singleShot(0, edit)
    lib.btn_cycle.click()
    assert lib.lbl_author.text() == "Бас-Лаг"
    assert library.CycleOverrides().for_book(lib.current_book) == ("Бас-Лаг", 1, True)
    assert first.read_bytes() == original
    assert [row.book.title for row in lib.book_rows.values()] == ["Первая книга", "Шрам", "Последняя книга", "Без номера"]
    assert lib.book_rows[str(folder / "Без номера.fb2")].sub.text().startswith("Номер неизвестен")
    if core.fbc_path():
        lib.book_rows[str(first)].action.click()
        assert wait(app, lambda: lib.status_of(lib.current_book) in ("done", "error"))
        assert lib.status_of(lib.current_book) == "done", lib.errors
        expected = Path(lib.s.kindle_root) / "Чайна Мьевилль" / "Первая книга.kfx"
        assert lib.outputs[str(first)] == expected
        assert expected.stat().st_size > 0
    lib.group_mode.setCurrentIndex(0)
    assert lib.lbl_author.text() == "Айзек Азимов"
    assert lib.filter_buttons["all"].text() == "Все · 2"
    author = next(g for g in lib.groups if g.name == "Чайна Мьевилль")
    other = next(g for g in lib.groups if g.name == "Айзек Азимов")
    lib.show_author(author.key)
    assert not lib.btn_author_cycles.isChecked()
    assert lib.lst_books.count() == len(author.books)
    assert lib.filter_buttons["all"].text() == f"Все · {len(author.books)}"
    original_order = list(lib.book_rows)

    lib.btn_author_cycles.click()
    assert lib.lst_books.item(0).text() == "Бас-Лаг"
    assert not lib.lst_books.item(0).flags() & Qt.ItemFlag.ItemIsSelectable
    assert [row.book.title for row in list(lib.book_rows.values())[:4]] == [
        "Первая книга", "Шрам", "Последняя книга", "Без номера"]
    assert [row.title.text() for row in list(lib.book_rows.values())[:4]] == [
        "1) Первая книга", "2) Шрам", "10) Последняя книга", "Без номера"]
    assert lib.lst_books.item(5).text() == "Без цикла"
    assert len(lib.book_rows) == len(author.books)
    assert lib.filter_buttons["all"].text() == f"Все · {len(author.books)}"
    lib.btn_author_cycles.click()
    assert lib.lst_books.count() == len(author.books)
    assert list(lib.book_rows) == original_order

    lib.btn_author_cycles.click()
    lib.show_author(other.key)
    assert not lib.btn_author_cycles.isChecked()
    assert lib.filter_buttons["all"].text() == f"Все · {len(other.books)}"


def test_author_cycle_search_matches_books_and_keeps_manual_edits(window, monkeypatch):
    import json
    from urllib.parse import parse_qs, urlsplit
    from fixtures import fb2

    app, win = window
    lib = win.library_tab
    author = next(g for g in lib.groups if g.name == "Чайна Мьевилль")
    first = Path(lib.s.library_root) / "Мьевилль Чайна" / "Первая книга.fb2"
    original = fb2("Первая книга", "Чайна", "Мьевилль", series="Fantasy World", num=5)
    first.write_bytes(original)
    lib.rescan()
    assert wait(app, lambda: not lib.scanning)
    lib.show_author(author.key)

    def response(url, **_):
        query = parse_qs(urlsplit(url).query)["query"][0]
        assert "Чайна Мьевилль" in query
        assert "Первая книга" not in query
        records = [
            dict(author="Q1", book="Q2", title="Первая книга", cycle="Q3", cycleLabel="Бас-Лаг", position="1"),
            dict(author="Q1", book="Q4", title="Шрам", cycle="Q3", cycleLabel="Бас-Лаг", position="2"),
            dict(author="Q1", book="Q5", title="Кракен", cycle="Q7", cycleLabel="Другой цикл"),
            dict(author="Q1", book="Q6", title="Кракен", cycle="Q8", cycleLabel="Ещё один цикл"),
        ]
        return json.dumps({"results": {"bindings": [
            {key: {"value": value} for key, value in record.items()} for record in records
        ]}}).encode()

    monkeypatch.setattr(core, "http_get", response)
    kraken = next(b for b in lib.by_key[author.key].books if b.title == "Кракен")
    scar = next(b for b in lib.by_key[author.key].books if b.title == "Шрам")
    lib.cycle_overrides.save(scar, "Бас-Лаг", 7)
    lib.btn_author_cycles.click()
    lib.btn_cycle_search.click()
    assert wait(app, lambda: not lib.cycle_searches)
    assert lib.lst_books.item(0).text() == "Бас-Лаг"
    assert [row.book.title for row in list(lib.book_rows.values())[:2]] == ["Первая книга", "Шрам"]
    assert lib.cycle_info(lib.book_rows[str(first)].book) == ("Бас-Лаг", 1, "Викиданные")
    assert lib.cycle_info(scar) == ("Бас-Лаг", 7, "Вручную")
    assert lib.cycle_info(kraken) == ("", 0, "Из FB2")
    assert first.read_bytes() == original


def test_full_library_imports_two_selected_editions(window, tmp_path):
    from test_archive_catalog import archive_fixture

    app, win = window
    source, _, values = archive_fixture(tmp_path)
    win.s.archive_index = str(source)
    win.s.archive_root = str(tmp_path)
    win.tabs.setCurrentIndex(3)
    tab = win.archive_tab
    assert win.tabs.tabText(3) == "Полная библиотека"
    assert wait(app, lambda: tab.loaded and not tab.busy and tab.authors.count() == 2)
    tab.search.setText("Два перевода")
    assert wait(app, lambda: not tab.busy and tab.authors.count() == 1)
    work = tab.books.topLevelItem(0)
    assert work.text(0) == "Два перевода"
    assert work.childCount() == 2
    work.setExpanded(True)
    tab.inspect_button.click()
    assert wait(app, lambda: not tab.busy and len(tab.details) == 2)
    work = tab.books.topLevelItem(0)
    assert "Иванов" in work.child(0).text(2)
    assert "Петров" in work.child(1).text(2)
    tab.select_all.click()
    assert not tab.checked
    for index in range(2):
        work = tab.books.topLevelItem(0)
        work.child(index).setCheckState(0, Qt.CheckState.Checked)
    assert len(tab.checked) == 2
    tab.add.click()

    def imported():
        group = next((g for g in win.library_tab.groups if g.name == "Стивен Кинг"), None)
        return group and len(group.books) == 2 and len(tab.present) == 2 and not tab.busy

    assert wait(app, imported)
    folder = Path(win.s.library_root) / "Кинг Стивен"
    assert {p.name for p in folder.glob("*.fb2")} == {"Два перевода.fb2", "Два перевода (вариант 2).fb2"}
    assert sorted(p.read_bytes() for p in folder.glob("*.fb2")) == sorted(values.values())
    tab.filter.setCurrentIndex(2)
    assert tab.books.topLevelItemCount() == 0
    tab.filter.setCurrentIndex(1)
    tab.books.setCurrentItem(tab.books.topLevelItem(0).child(0))
    assert tab.open_button.isEnabled()


def test_full_library_author_prefix_language_and_cover(window, tmp_path):
    from test_archive_catalog import archive_fixture

    app, win = window
    source, _, _ = archive_fixture(tmp_path, cover=True, second_language="en")
    win.s.archive_index = str(source)
    win.s.archive_root = str(tmp_path)
    tab = win.archive_tab
    tab.search.setText("сти кин")
    win.tabs.setCurrentIndex(3)
    assert wait(app, lambda: tab.loaded and not tab.busy and tab.authors.count() == 1)
    assert tab.authors.item(0).text() == "Стивен Кинг"
    assert tab.books.topLevelItem(0).childCount() == 2
    assert wait(app, lambda: not tab.cover.pixmap().isNull())

    tab.language.setCurrentIndex(tab.language.findData("en"))
    assert tab.books.topLevelItemCount() == 1
    assert tab.books.topLevelItem(0).text(0) == "Два перевода"
    assert tab.current_key()[1] == "2.fb2"
    assert wait(app, lambda: not tab.cover.pixmap().isNull())

    tab.language.setCurrentIndex(tab.language.findData("ru"))
    assert tab.current_key()[1] == "1.fb2"
    assert wait(app, lambda: not tab.cover.pixmap().isNull())
