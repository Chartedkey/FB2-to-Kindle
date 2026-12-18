import os
import struct
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Event, Lock, get_ident

import pytest
from PySide6.QtCore import QBuffer, QIODevice, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QPainter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_covers as covers, comics_index, comics_locations, core
from fb2kindle.comics_catalog import ROOT, Availability
from fb2kindle.comics_metadata_store import MetadataStore
from fb2kindle.ui import comics_cover_loader
from fb2kindle.ui.comics_tab import COVER_ROLE
from fb2kindle.ui.main_window import MainWindow
from test_comics import app, capture, click_card, wait_for, wait_for_events


def picture(color="red", format="PNG", size=(400, 600)):
    image = QImage(*size, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    output = QBuffer()
    output.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(output, format)
    return bytes(output.data())


def archive(path, members):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as output:
        for name, data in members:
            output.writestr(name, data)


def color(image):
    if image.isNull():
        return None
    point = image.pixelColor(image.width() // 2, image.height() // 2)
    return min(("red", "lime", "blue"),
               key=lambda name: sum((a - b)**2 for a, b in zip(point.getRgb(), QColor(name).getRgb())))


def xml(index):
    return f'<ComicInfo><Pages><Page Image="{index}" Type="FrontCover"/></Pages></ComicInfo>'.encode()


@pytest.mark.parametrize(("members", "expected"), [
    ([("10.png", "blue"), ("2.png", "lime"), ("1.png", "red")], "red"),
    ([("Pics/10.png", "blue"), ("Pics/2.png", "lime"), ("ComicInfo.xml", xml(1))], "blue"),
    ([("01.png", "red"), ("FRONT-COVER.png", "lime"), ("ComicInfo.xml", xml(0))], "red"),
    ([("01.png", "red"), ("Extras/Обложка.PNG", "lime"), ("ComicInfo.xml", xml(99))], "lime"),
    ([("01.png", "red"), ("Extras/Front_Cover.PNG", "lime"), ("ComicInfo.xml", b"<ComicInfo>")], "lime"),
    ([("01.png", "red"), ("Uncovered.png", "lime"), ("02.png", "blue")], "red"),
    ([("00-back_cover.png", "red"), ("credits/01.png", "red"), ("Extras/logo01.png", "red"),
      ("Extras/02.png", "lime"), ("__MACOSX/00.png", "red")], "lime"),
    ([("1.png", b"broken"), ("10.png", "blue"), ("2.png", "lime"), ("ComicInfo.xml", xml(0))], "lime"),
    ([("01.png", "red"), ("02.png", "lime"),
      ("ComicInfo.xml", b'<ComicInfo><Pages><Page Image="0" Type="BackCover"/></Pages></ComicInfo>')], "lime"),
    ([("logo.png", "red"), ("broken.png", b"broken"), ("credit.txt", b"nothing")], None),
    ([("../1.png", "red"), ("/2.png", "red"), ("C:/3.png", "red"),
      ("dir/../4.png", "red"), ("dir/5.png", "lime")], "lime"),
    ([("01.png", "red"), ("02.png", "lime"),
      ("ComicInfo.xml", b'<!DOCTYPE ComicInfo SYSTEM "file:///unused"><ComicInfo><Pages>'
                        b'<Page Image="1" Type="FrontCover"/></Pages></ComicInfo>')], "red"),
])
def test_cover_selection(app, tmp_path, members, expected):
    path = tmp_path / "test.cbz"
    archive(path, [(name, picture(data) if isinstance(data, str) else data) for name, data in members])
    with path.open("rb") as stream:
        assert color(covers.extract(stream, path.stat().st_size, Event())) == expected


@pytest.mark.parametrize(("suffix", "format", "size"), [
    ("jpg", "JPEG", (600, 900)), ("jpeg", "JPEG", (950, 240)),
    ("png", "PNG", (180, 1100)), ("webp", "WEBP", (600, 600)),
])
def test_image_formats_preserve_proportions(app, tmp_path, suffix, format, size):
    path = tmp_path / "test.cbz"
    archive(path, [("Pictures/1." + suffix, picture("blue", format, size))])
    with path.open("rb") as stream:
        cover = covers.extract(stream, path.stat().st_size, Event())
    assert color(cover) == "blue"
    assert 0 < cover.width() <= 256 and 0 < cover.height() <= 384
    scale = min(256 / size[0], 384 / size[1])
    assert abs(cover.width() - size[0] * scale) <= 1
    assert abs(cover.height() - size[1] * scale) <= 1


def test_limits_for_metadata_dimensions_and_zip_directory(app, tmp_path, monkeypatch):
    path = tmp_path / "test.cbz"
    archive(path, [("1.png", picture("red", size=(600, 600))), ("2.png", picture("lime", size=(30, 45))),
                   ("ComicInfo.xml", xml(0) + b" " * 2048)])
    with monkeypatch.context() as patch:
        patch.setattr(covers, "MAX_XML_BYTES", 256)
        patch.setattr(covers, "MAX_PIXELS", 10_000)
        with path.open("rb") as stream:
            assert color(covers.extract(stream, path.stat().st_size, Event())) == "lime"
    with monkeypatch.context() as patch:
        patch.setattr(covers, "MAX_MEMBERS", 2)
        with path.open("rb") as stream:
            assert covers.extract(stream, path.stat().st_size, Event()).isNull()
    with monkeypatch.context() as patch:
        patch.setattr(covers, "MAX_ARCHIVE_BYTES", 30)
        with path.open("rb") as stream:
            assert covers.extract(stream, path.stat().st_size, Event()).isNull()
    with monkeypatch.context() as patch:
        patch.setattr(covers, "MAX_DIRECTORY_BYTES", 30)
        with path.open("rb") as stream:
            assert covers.extract(stream, path.stat().st_size, Event()).isNull()

    archive(path, [("front.png", b"x" * 100_000), ("2.png", picture("lime"))])
    with path.open("rb") as stream:
        assert color(covers.extract(stream, path.stat().st_size, Event())) == "lime"


def test_corrupt_encrypted_and_unsupported_members(app, tmp_path):
    path = tmp_path / "test.cbz"
    path.write_bytes(b"broken")
    with path.open("rb") as stream:
        assert covers.extract(stream, path.stat().st_size, Event()).isNull()
    with zipfile.ZipFile(path, "w") as output:
        output.writestr("1.png", picture("red"), compress_type=zipfile.ZIP_STORED)
        output.writestr("2.png", picture("red"), compress_type=zipfile.ZIP_BZIP2)
        output.writestr("3.png", picture("lime"), compress_type=zipfile.ZIP_STORED)
    data = bytearray(path.read_bytes())
    # Mark the first synthetic member encrypted. The reader must skip it without opening it.
    struct.pack_into("<H", data, 6, 1)
    struct.pack_into("<H", data, data.index(b"PK\x01\x02") + 8, 1)
    assert color(covers.extract(BytesIO(data), len(data), Event())) == "lime"


@pytest.fixture
def cached_source(app, tmp_path):
    root = tmp_path / "Коллекция"
    root.mkdir()
    path = root / "Issue.cbz"
    archive(path, [("1.png", picture("red"))])
    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(root), Event()).source
    snapshot = index.refresh(source, Event())
    request = covers.Request(snapshot.source, snapshot.catalog.folders[ROOT][0])
    return index, path, request, covers.CoverCache(tmp_path / "covers")


def test_cache_restart_offline_update_and_corruption(cached_source, monkeypatch):
    index, path, request, cache = cached_source
    original = path.read_bytes()
    assert color(cache.load(request, Event()).image) == "red"
    assert path.read_bytes() == original
    thumbnail = cache.path / (request.key + ".png")
    assert thumbnail.exists()
    with monkeypatch.context() as patch:
        def unexpected(*_):
            pytest.fail("A valid disk thumbnail must avoid reopening the archive")
        patch.setattr(covers, "_open_local_archive", unexpected)
        restarted = covers.CoverCache(cache.path)
        offline = replace(request, source=replace(request.source, verification="offline"),
                          entry=replace(request.entry, availability=Availability.LAST_KNOWN))
        assert color(restarted.load(offline, Event()).image) == "red"

    thumbnail.write_bytes(b"invalid")
    assert color(cache.load(request, Event()).image) == "red"
    assert thumbnail.read_bytes().startswith(b"\x89PNG")
    archive(path, [("1.png", picture("blue")), ("other.txt", b"changed")])
    snapshot = index.refresh(request.source, Event())
    updated = covers.Request(snapshot.source, snapshot.catalog.folders[ROOT][0])
    assert updated.entry.id == request.entry.id and updated.key != request.key
    assert color(cache.load(updated, Event()).image) == "blue"


def test_bad_archive_retry_is_limited_and_refresh_retries(cached_source, monkeypatch):
    index, path, request, cache = cached_source
    path.write_bytes(b"broken CBZ")
    snapshot = index.refresh(request.source, Event())
    request = covers.Request(snapshot.source, snapshot.catalog.folders[ROOT][0])
    open_local = covers._open_local_archive
    calls = []

    def track(item):
        calls.append(item.key)
        return open_local(item)

    monkeypatch.setattr(covers, "_open_local_archive", track)
    assert cache.load(request, Event()).image.isNull()
    miss = cache.path / (request.key + ".miss")
    assert covers.CoverCache(cache.path).load(request, Event()).image.isNull()
    assert calls == [request.key]
    assert cache.load(request, Event(), retry_since=miss.stat().st_mtime_ns + 1).image.isNull()
    assert calls == [request.key, request.key]


def test_disk_miss_reports_original_deadline(cached_source, monkeypatch):
    _, _, request, cache = cached_source
    now = 0
    monkeypatch.setattr(covers, "time_ns", lambda: now)
    cache.path.mkdir()
    miss = cache.path / (request.key + ".miss")
    miss.touch()
    os.utime(miss, (1_700_000_000, 1_700_000_000))
    retry_at = miss.stat().st_mtime_ns + covers.RETRY_NS

    now = retry_at - 1
    result = cache.load(request, Event())
    assert result.image.isNull()
    assert result.retry_at_ns == retry_at

    now = retry_at
    assert color(cache.load(request, Event()).image) == "red"


def test_cache_prunes_old_automatic_files(cached_source, monkeypatch):
    _, _, request, cache = cached_source
    cache.path.mkdir()
    old = cache.path / ("a" * 64 + ".png")
    old.write_bytes(b"synthetic old cache")
    os.utime(old, (10, 10))
    outside_policy = cache.path / "manual.png"
    outside_policy.write_bytes(b"do not touch")
    monkeypatch.setattr(covers, "CACHE_FILES", 1)
    monkeypatch.setattr(covers, "CACHE_PRUNE_BATCH", 1)
    assert color(cache.load(request, Event()).image) == "red"
    assert not old.exists()
    assert outside_policy.read_bytes() == b"do not touch"


@pytest.mark.parametrize("problem", ["unverified", "changed", "outside", "reparse"])
def test_verify_source_and_reject_unsafe_local_paths(cached_source, tmp_path, monkeypatch, problem):
    _, path, request, cache = cached_source
    alias = None
    if problem == "unverified":
        request = replace(request, source=replace(request.source, verification="confirmation"))
    elif problem == "changed":
        monkeypatch.setattr(comics_locations, "locate",
                            lambda _: comics_locations.Location("", "", "another-volume"))
    elif problem == "outside":
        request = replace(request, entry=replace(request.entry, path=Path("..", "Issue.cbz")))
    else:
        external = tmp_path / "External"
        external.mkdir()
        target = external / path.name
        target.write_bytes(path.read_bytes())
        alias = path.parent / "Redirected"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(external)], check=True)
        else:
            alias.symlink_to(external, target_is_directory=True)
        request = replace(request, entry=replace(request.entry, path=Path(alias.name, path.name),
                                                 modified_ns=target.stat().st_mtime_ns))

    def unexpected(*_):
        pytest.fail("Archive bytes must not be read from an unverified location")

    monkeypatch.setattr(covers, "extract", unexpected)
    try:
        assert cache.load(request, Event()).image.isNull()
    finally:
        if alias is not None:
            alias.rmdir() if os.name == "nt" else alias.unlink()


def test_source_change_after_read_does_not_publish_cover(cached_source, monkeypatch):
    _, _, request, cache = cached_source
    extract = covers.extract
    calls = []

    def changes_after_extract(*args):
        image = extract(*args)
        calls.append(color(image))
        monkeypatch.setattr(comics_locations, "locate",
                            lambda _: comics_locations.Location("", "", "replacement"))
        return image

    monkeypatch.setattr(covers, "extract", changes_after_extract)
    assert cache.load(request, Event()).image.isNull()
    assert calls == ["red"]
    assert not cache.path.exists()


def test_archive_replaced_after_read_is_not_cached(cached_source, monkeypatch):
    _, path, request, cache = cached_source
    open_archive = covers._open_local_archive
    opened = []

    @contextmanager
    def replace_before_recheck(item):
        with open_archive(item) as stream:
            opened.append(stream)
            yield stream
        if len(opened) == 1:
            archive(path, [("2.png", picture("blue")), ("additional.txt", b"new")])

    monkeypatch.setattr(covers, "_open_local_archive", replace_before_recheck)
    assert cache.load(request, Event()).image.isNull()
    assert not cache.path.exists()


def illustrated_cover(title, palette):
    image = QImage(320, 480, QImage.Format.Format_RGB32)
    image.fill(QColor(palette[0]))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.fillRect(QRect(24, 24, 272, 430), QColor(palette[1]))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(palette[2]))
    painter.drawEllipse(QRect(58, 140, 204, 204))
    painter.setBrush(QColor(palette[0]))
    painter.drawEllipse(QRect(100, 182, 120, 120))
    painter.fillRect(QRect(25, 310, 270, 104), QColor(palette[0]))
    painter.setPen(QColor("#FFFFFF"))
    font = QFont("Sans Serif", 22)
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(QRect(38, 40, 244, 82), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, title)
    painter.setFont(QFont("Sans Serif", 10))
    painter.drawText(QRect(35, 405, 250, 32), Qt.AlignmentFlag.AlignCenter, "ТЕСТОВОЕ ИЗДАНИЕ")
    painter.end()
    saved = QBuffer()
    saved.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(saved, "PNG")
    return bytes(saved.data())


def load_window(win, root, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(root))
    win.show()
    win.tabs.setCurrentIndex(4)
    tab = win.comics_tab
    wait_for_events(lambda: tab.loaded)
    tab.add.click()
    wait_for_events(lambda: not tab.jobs and len(tab.model.entries) == 1)
    click_card(tab, 0)
    return tab


def test_real_covers_are_displayed_and_cached(app, tmp_path, monkeypatch):
    root = tmp_path / "Иллюстрации"
    root.mkdir()
    samples = [
        ("Атлас неба 1", ("#183549", "#23546D", "#E1AD63")),
        ("Город фонарей 2", ("#3B243E", "#693754", "#EE8767")),
        ("Дальний берег 3", ("#133B38", "#2B6760", "#E0AA58")),
        ("Тихая орбита 4", ("#252B53", "#495482", "#98C9D1")),
    ]
    for i, (name, palette) in enumerate(samples):
        art = illustrated_cover(name, palette)
        members = [("1.png", art)]
        if i == 1:
            members = [("1.png", picture("red")), ("2.png", art), ("ComicInfo.xml", xml(1))]
        elif i == 2:
            members = [("1.png", picture("red")), ("Bonus/front_cover.png", art)]
        archive(root / (name + ".cbz"), members)
    (root / "Без обложки.cbz").write_bytes(b"damaged")
    (root / "Серии").mkdir()
    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for(lambda: sum(tab.model.index(i, 0).data(COVER_ROLE) is not None
                             for i in range(tab.model.rowCount())) == 4)
        assert tab.model.card_index(0).data(COVER_ROLE) is None
        capture(win, "16-comics-cbz-covers.png")
        wait_for(lambda: not tab.covers.timer.isActive())
        wait_for_events(lambda: tab.metadata.timer.interval() == 60_000 and not tab.metadata.pending)
        root.rename(tmp_path / "Недоступная коллекция")
        tab.refresh.click()
        wait_for(lambda: not tab.jobs)
        assert "Недоступен" in tab.message.text()
        assert sum(tab.model.index(i, 0).data(COVER_ROLE) is not None for i in range(tab.model.rowCount())) == 4
        capture(win, "17-comics-cbz-offline.png")
    finally:
        win.close()


def test_loader_bounds_threads_prioritizes_paint_and_discards_old_folder(app, tmp_path, monkeypatch):
    # This test observes the cover scheduler alone. The metadata tests exercise shared slots.
    monkeypatch.setattr(MetadataStore, "plan", lambda self, **options: [])
    root = tmp_path / "Коллекция"
    folder = root / "Подпапка"
    folder.mkdir(parents=True)
    for i in range(30):
        (root / f"Issue {i}.cbz").touch()
    (folder / "Next.cbz").touch()
    release = Event()
    lock = Lock()
    active, peak = 0, 0
    started, next_calls = [], []
    main_thread = get_ident()

    def slow_load(self, request, cancelled, retry_since):
        nonlocal active, peak
        assert get_ident() != main_thread
        if request.entry.title == "Next":
            next_calls.append(request.key)
        else:
            with lock:
                active += 1
                peak = max(active, peak)
                started.append(request)
            try:
                assert release.wait(timeout=10)
            finally:
                with lock:
                    active -= 1
        color = "lime" if request.entry.title == "Next" else "red"
        image = QImage(30, 45, QImage.Format.Format_RGB32)
        image.fill(QColor(color))
        return covers.CoverResult(image)

    monkeypatch.setattr(covers.CoverCache, "load", slow_load)
    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for(lambda: len(started) == 2)
        assert peak == len(tab.covers.pending) == 2
        visible = [card.entry.id for i, card in enumerate(tab.model.entries)
                   if tab.grid.visualRect(tab.model.card_index(i)).intersects(tab.grid.viewport().rect())]
        assert all(item.entry.id in visible for item in started)
        tick = Event()
        QTimer.singleShot(0, tick.set)
        wait_for(tick.is_set)
        click_card(tab, 0)
        assert tab.folder == Path("Подпапка")
        assert tab.model.index(0, 0).data(COVER_ROLE) is None
        release.set()
        wait_for(lambda: tab.model.index(0, 0).data(COVER_ROLE) is not None)
        assert color(tab.model.index(0, 0).data(COVER_ROLE).toImage()) == "lime"
        assert not any(item.key in tab.covers.images for item in started)
        # The mocked cache sees one request for the folder and one for the issue card.
        assert len(next_calls) == 2 and peak == 2
    finally:
        release.set()
        win.close()


def test_cover_loader_retries_expired_miss_in_same_view(app, tmp_path, monkeypatch):
    root = tmp_path / "Коллекция"
    root.mkdir()
    (root / "Issue.cbz").touch()
    now = 10 * covers.RETRY_NS
    deadline = now + covers.RETRY_NS // 2
    calls = []

    def load(self, request, cancelled, retry_since):
        calls.append(retry_since)
        retry_at = deadline if len(calls) == 1 else now + covers.RETRY_NS
        return covers.CoverResult(QImage(), retry_at)

    monkeypatch.setattr(comics_cover_loader, "time_ns", lambda: now)
    monkeypatch.setattr(covers.CoverCache, "load", load)
    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        loader = tab.covers
        wait_for(lambda: len(loader.misses) == 1 and not loader.timer.isActive())
        shown = loader.cancelled
        assert loader._on_screen(0)

        def repaint():
            for _ in range(3):
                tab.grid.viewport().repaint()

        now = deadline - 1
        repaint()
        assert calls == [0] and not loader.timer.isActive()

        now = deadline
        repaint()
        wait_for(lambda: len(calls) == 2 and not loader.timer.isActive())
        assert loader.cancelled is shown
        repaint()
        assert calls == [0, 0] and not loader.timer.isActive()

        tab.refresh.click()
        wait_for(lambda: len(calls) >= 3 and not tab.jobs and not loader.timer.isActive())
        assert all(retry_since == now for retry_since in calls[2:])
    finally:
        win.close()


def test_loader_prefetches_offscreen_covers_without_keeping_their_pixmaps(app, tmp_path, monkeypatch):
    root = tmp_path / "Продолжение"
    root.mkdir()
    titles = {f"Issue {i}" for i in range(32)}
    for title in titles:
        (root / f"{title}.cbz").touch()
    requested = set()

    def load(self, request, cancelled, retry_since):
        requested.add(request.entry.title)
        image = QImage(30, 45, QImage.Format.Format_RGB32)
        image.fill(QColor("red"))
        return covers.CoverResult(image)

    monkeypatch.setattr(covers.CoverCache, "load", load)
    win = MainWindow()
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for(lambda: requested == titles and not tab.covers.pending)
        assert 0 < len(tab.covers.images) < len(titles)
    finally:
        win.close()
