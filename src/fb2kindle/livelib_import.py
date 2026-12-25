"""Загрузка публичной полки LiveLib для ручного импорта истории."""
from __future__ import annotations

import re
from threading import Event
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import core, editorial
from .reading import Entry

PAGE_LIMIT = 250
PAGE_BYTES = 2_000_000
PAGE_INTERVAL = 2  # секунды между страницами одной полки


def shelf_url(link: str) -> str:
    try:
        url = urlsplit(link.strip())
    except ValueError:
        url = urlsplit("")
    path = re.fullmatch(r"/users/([0-9]{1,18})/books/read/?", url.path)
    if url.scheme != "https" or url.netloc.lower() not in ("livelib.ru", "www.livelib.ru") or not path:
        raise editorial.SourceError("Вставьте ссылку на полку «Прочитано» с сайта LiveLib.")
    return f"{editorial.BASE}/users/{path[1]}/books/read"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_page(url: str) -> str:
    request = Request(url, headers={"User-Agent": core.USER_AGENT, "Accept": "text/html"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            data = response.read(PAGE_BYTES + 1)
    except HTTPError as error:
        if error.code in (403, 429):
            raise editorial.SitePaused("LiveLib временно ограничил доступ. Повторите позже.") from error
        if error.code in (404, 410) or 300 <= error.code < 400:
            raise editorial.SourceError("Полка LiveLib недоступна. Проверьте ссылку и публичность списка.") from error
        raise editorial.SourceError(f"LiveLib ответил HTTP {error.code}. Повторите позже.") from error
    except OSError as error:
        raise editorial.SourceError("Не удалось загрузить список LiveLib. Проверьте подключение к интернету.") from error
    if len(data) > PAGE_BYTES:
        raise editorial.SourceError("Страница LiveLib превышает допустимый размер.")
    return data.decode("utf-8", "replace")


def widget(node: editorial.Node, name: str):
    # Префиксы CSS-модулей меняются при сборке сайта.
    return next((child for child in node.all()
                 if any(cls.endswith("_" + name) for cls in child.attrs.get("class", "").split())), None)


def widget_text(node: editorial.Node, name: str) -> str:
    child = widget(node, name)
    return " ".join(child.text().split()) if child is not None else ""


def parse_page(html: str, page: int, offset: int) -> tuple[list[Entry], int]:
    try:
        editorial.check_page(html)
    except editorial.SitePaused as error:
        raise editorial.SitePaused("LiveLib просит проверку или ограничил доступ. Повторите позже.") from error
    root = editorial.Document(html).root
    invalid = editorial.SourceError(f"Не удалось распознать полку «Прочитано» на странице {page}.")
    total = re.fullmatch(r"([0-9][0-9 ]{0,8}) книг(?:а|и)?", widget_text(root, "CollectionHeaderCount"))
    if not total or widget_text(root, "CollectionHeaderTitle") != "Прочитано":
        raise invalid
    count = int(total[1].replace(" ", ""))
    books = []
    for card in root.all("article"):
        link = widget(card, "BookCardTitleLink")
        if link is None:
            continue
        book_id = re.fullmatch(r"/book/([0-9]{1,18})(?:-[^/?#]+)?", link.attrs.get("href", ""))
        title = widget_text(card, "BookCardTitle")
        author = widget_text(card, "BookCardAuthor")
        if not book_id or not title or not author:
            raise invalid
        books.append(Entry(title, author, status="read", refs=[f"book:{book_id[1]}"]))

    range_text = widget_text(root, "PaginatorRangeText")
    if range_text:
        span = re.fullmatch(r"Показаны (?:книги )?([0-9 ]+)\s*[–—-]\s*([0-9 ]+) из ([0-9 ]+)", range_text)
        if not span or tuple(int(part.replace(" ", "")) for part in span.groups()) != (
            offset + 1, offset + len(books), count
        ):
            raise invalid
    elif page != 1 or len(books) != count:
        raise invalid
    if offset + len(books) > count or (not books and count):
        raise invalid
    return books, count


def load(link: str, cancel: Event, progress) -> list[Entry]:
    url = shelf_url(link)
    total = None
    offset = 0
    seen_refs = set()
    by_key: dict[str, Entry] = {}
    for page in range(1, PAGE_LIMIT + 1):
        if cancel.is_set():
            return []
        address = f"{url}?page={page}" if page > 1 else url
        books, count = parse_page(fetch_page(address), page, offset)
        if total is not None and count != total:
            raise editorial.SourceError("Список LiveLib изменился во время загрузки. Загрузите его ещё раз.")
        total = count
        for book in books:
            ref, = book.refs
            if ref in seen_refs:
                raise editorial.SourceError("Страницы LiveLib повторяются. Загрузите список ещё раз.")
            seen_refs.add(ref)
            if book.key in by_key:
                by_key[book.key].refs.append(ref)
            else:
                by_key[book.key] = book
        offset += len(books)
        if cancel.is_set():
            return []
        progress(offset, total)
        if offset == total:
            return list(by_key.values())
        if cancel.wait(PAGE_INTERVAL):
            return []
    raise editorial.SourceError("Слишком много страниц на полке LiveLib.")
