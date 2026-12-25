import sqlite3
import sys
from pathlib import Path
from threading import Event
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import editorial, livelib_import, reading


LINK = "https://www.livelib.ru/users/123/books/read"


def shelf_html(books, count=None, first=1):
    count = len(books) if count is None else count
    cards = []
    for book_id, title, author in books:
        cards.append(f"""<article>
            <a class="abc_BookCardTitleLink" href="/book/{book_id}"><p class="abc_BookCardTitle">{title}</p></a>
            <p class="abc_BookCardAuthor">{author}</p><p class="abc_BookCardRatingValue">4,9</p>
        </article>""")
    span = f'<span class="abc_PaginatorRangeText">Показаны <span>книги</span> {first}<!-- -->–<!-- -->{first+len(books)-1} из {count}</span>' if count else ""
    return f"""<!doctype html><html><h1 class="abc_CollectionHeaderTitle">Прочитано</h1>
    <p class="abc_CollectionHeaderCount">{count} книг</p>{''.join(cards)}{span}</html>"""


@pytest.mark.parametrize("link", [
    "https://livelib.ru.example.com/users/123/books/read",
    "https://www.livelib.ru@localhost/users/123/books/read",
    "https://www.livelib.ru:443/users/123/books/read",
    "http://www.livelib.ru/users/123/books/read",
    "https://www.livelib.ru/users/123/books/wish",
])
def test_shelf_only_accepts_livelib_public_read_urls(link):
    with pytest.raises(editorial.SourceError):
        livelib_import.shelf_url(link)


def test_pagination_normalizes_link_and_preserves_distinct_editions(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        if url == LINK:
            return shelf_html([(11, "Мир &amp; время", "Иван Петров"), (12, "Дорога", "Е. Соколова")], count=3)
        return shelf_html([(13, "Мир и время", "Петров Иван")], count=3, first=3)

    monkeypatch.setattr(livelib_import, "fetch_page", fetch)
    monkeypatch.setattr(livelib_import, "PAGE_INTERVAL", 0)
    updates = []
    books = livelib_import.load(" https://livelib.ru/users/123/books/read/?page=2#top ", Event(),
                                lambda n, total: updates.append((n, total)))
    assert calls == [LINK, LINK + "?page=2"]
    assert updates == [(2, 3), (3, 3)]
    assert [entry.title for entry in books] == ["Мир & время", "Дорога", "Мир и время"]
    assert all(entry.rating == 0 and entry.finished == "" and entry.precision == "unknown" for entry in books)

    def editions(url):
        if url == LINK:
            return shelf_html([(11, "Мир &amp; время", "Иван Петров")], count=2)
        return shelf_html([(13, "Мир &amp; время", "Петров Иван")], count=2, first=2)

    monkeypatch.setattr(livelib_import, "fetch_page", editions)
    one, = livelib_import.load(LINK, Event(), lambda *_: None)
    assert one.refs == ["book:11", "book:13"]


def test_private_empty_and_interrupted_shelves(monkeypatch):
    assert livelib_import.parse_page(shelf_html([]), 1, 0) == ([], 0)
    with pytest.raises(editorial.SourceError):
        livelib_import.parse_page("<!doctype html><html>Войдите на сайт</html>", 1, 0)
    with pytest.raises(editorial.SitePaused):
        livelib_import.parse_page("<!doctype html><html>Введите текст с картинки</html>", 1, 0)

    calls = []
    cancel = Event()

    def load_page(url):
        calls.append(url)
        return shelf_html([(11, "Мир", "Автор")], count=2)

    monkeypatch.setattr(livelib_import, "fetch_page", load_page)
    monkeypatch.setattr(livelib_import, "PAGE_INTERVAL", 0)
    assert livelib_import.load(LINK, cancel, lambda *_: cancel.set()) == []
    assert calls == [LINK]
    with pytest.raises(editorial.SourceError, match="странице 2"):
        livelib_import.load(LINK, Event(), lambda *_: None)

    def repeated_page(url):
        return shelf_html([(11, "Мир", "Автор")], count=2, first=2 if "?page=" in url else 1)

    monkeypatch.setattr(livelib_import, "fetch_page", repeated_page)
    with pytest.raises(editorial.SourceError, match="повторяются"):
        livelib_import.load(LINK, Event(), lambda *_: None)


def test_fetch_stops_on_rate_limit(monkeypatch):
    class Opener:
        def open(self, request, timeout):
            raise HTTPError(request.full_url, 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(livelib_import, "build_opener", lambda handler: Opener())
    with pytest.raises(editorial.SitePaused, match="ограничил доступ"):
        livelib_import.fetch_page(LINK)


def test_confirm_preserves_history_and_is_idempotent(tmp_path):
    store = reading.ReadingStore(tmp_path / "reading.sqlite3")
    finished = reading.Entry("Дорога", "Автор", status="read", rating=5, precision="day",
                             finished="2024-01-21", note="Перечитать")
    wish = reading.Entry("Лес", "Иван Петров", status="wish", rating=4, note="Заметка",
                         paths=["library/forest.fb2"], genres=["Фантастика"], refs=["work:80"])
    store.save_many([finished, wish])
    books = [
        reading.Entry("Дорога", "Автор", status="read", refs=["book:1"]),
        reading.Entry("ЛЕС", "Петров Иван", status="read", refs=["book:2"]),
        reading.Entry("Мир", "Автор", status="read", refs=["book:3"]),
    ]
    preview = reading.plan_livelib_import(books, store.all())
    assert [action for _, action in preview] == ["already", "update", "new"]
    assert store.import_livelib(books, preview) == (1, 1)
    store = reading.ReadingStore(store.path)
    assert store.get(finished.key) == finished
    updated = store.get(wish.key)
    assert updated.status == "read"
    assert (updated.title, updated.rating, updated.note, updated.paths, updated.genres) == (
        wish.title, wish.rating, wish.note, wish.paths, wish.genres
    )
    assert updated.refs == ["work:80", "book:2"]
    assert store.get(books[2].key) == books[2]
    renamed = reading.Entry("Переиздание", "Автор", status="read", refs=["book:3"])
    again = books[:2] + [renamed]
    assert store.import_livelib(again, reading.plan_livelib_import(again, store.all())) == (0, 0)
    assert len(store.all()) == 3


def test_conflicting_matches_and_changed_preview_are_safe(tmp_path):
    store = reading.ReadingStore(tmp_path / "reading.sqlite3")
    exact = reading.Entry("Книга", "Автор")
    ref = reading.Entry("Другая запись", "Автор", refs=["book:1"])
    fresh = reading.Entry("Новая книга", "Автор", status="read", refs=["book:2"])
    store.save_many([exact, ref])
    books = [reading.Entry("Книга", "Автор", status="read", refs=["book:1"]), fresh]
    preview = reading.plan_livelib_import(books, store.all())
    assert [action for _, action in preview] == ["conflict", "new"]
    store.save(reading.Entry(fresh.title, fresh.author, note="Изменено в другом окне"))
    with pytest.raises(reading.ImportPreviewChanged):
        store.import_livelib(books, preview)
    assert store.get(fresh.key).note == "Изменено в другом окне"
    assert store.get(exact.key).status == "wish"
    assert store.get(ref.key).status == "wish"


def test_import_commit_rolls_back_if_one_entry_fails(tmp_path):
    store = reading.ReadingStore(tmp_path / "reading.sqlite3")
    books = [reading.Entry(title, "Автор", status="read") for title in ("Одна", "Две")]
    with store.connect() as db:
        db.execute(f"""CREATE TRIGGER fail_second BEFORE INSERT ON entries WHEN NEW.key = '{books[1].key}'
            BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="write failed"):
        store.import_livelib(books, reading.plan_livelib_import(books, store.all()))
    assert store.all() == []
