import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QFileDialog

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fb2kindle import comics_covers as covers, comics_folder_covers as folders, comics_index, comics_locations
from fb2kindle.comics_catalog import ROOT
from fb2kindle.ui.comics_folder_cover_dialog import FolderCoverDialog
from fb2kindle.ui.comics_tab import COVER_ROLE
from fb2kindle.ui.main_window import MainWindow
from test_comics import app, capture, click_card, wait_for
from test_comics_covers import archive, color, illustrated_cover, load_window, picture


def issue(path, shade):
    path.parent.mkdir(parents=True, exist_ok=True)
    if shade:
        archive(path, [("1.png", picture(shade))])
    else:
        path.write_bytes(b"damaged CBZ")
    return path


@pytest.fixture
def library(app, tmp_path):
    root = tmp_path / "Collection"
    root.mkdir()
    index = comics_index.ComicsIndex(tmp_path / "index.sqlite3")
    index.initialize("", Event())
    source = index.add(str(root), Event()).source
    cache = covers.CoverCache(tmp_path / "automatic")
    store = folders.UserCovers(tmp_path / "manual")
    return root, index, source, cache, store, folders.FolderCovers(cache, store)


def request(snapshot, path="Series"):
    entry = next(entry for entry in snapshot.catalog.folders[ROOT] if entry.title == path)
    return folders.FolderRequest(snapshot.source, entry, snapshot.catalog)


@pytest.mark.parametrize(("files", "expected"), [
    ([("10.cbz", "blue")], "blue"),
    ([("10.cbz", "blue"), ("2.cbz", "red"), ("1.cbz", None)], "red"),
    ([("1/set 10/1.cbz", "blue"), ("1/set 2/volume 1/5.cbz", "lime")], "lime"),
    ([("1/1.cbz", "red"), ("20.cbz", "blue")], "blue"),
    ([], None),
])
def test_automatic_cover_from_index(library, files, expected):
    root, index, source, _, _, resolver = library
    folder = root / "Series"
    folder.mkdir()
    (folder / "vacation.png").write_bytes(picture("blue"))
    for name, shade in files:
        issue(folder / name, shade)
    shot = index.refresh(source, Event())
    result = resolver.load(request(shot), Event()).image
    if expected is None:
        assert result.isNull()
    else:
        assert color(result) == expected


def test_local_priority_corruption_and_modified_image(library):
    root, index, source, _, _, resolver = library
    folder = root / "Series"
    issue(folder / "1.cbz", "blue")
    (folder / "CoVeR.jpeg").write_bytes(b"corrupt")
    (folder / "FrOnT-CoVeR.webp").write_bytes(picture("red", "WEBP"))
    fallback = folder / "FoLdEr.PNG"
    fallback.write_bytes(picture("lime"))
    shot = index.refresh(source, Event())
    assert color(resolver.load(request(shot), Event()).image) == "lime"
    fallback.unlink()
    assert color(resolver.load(request(shot), Event()).image) == "red"
    cover = folder / "CoVeR.jpeg"
    data = picture("blue", "JPEG")
    cover.write_bytes(data)
    assert color(resolver.load(request(shot), Event()).image) == "blue"
    assert cover.read_bytes() == data


def test_folder_reuses_thumbnail_and_keeps_offline_cover(library, monkeypatch):
    root, index, source, cache, _, resolver = library
    original = issue(root / "Series" / "2.cbz", "red")
    original_data = original.read_bytes()
    shot = index.refresh(source, Event())
    folder = request(shot)
    child = next(folders.indexed_issues(shot.catalog, folder.entry.path))
    issue_request = covers.Request(shot.source, child)
    assert color(cache.load(issue_request, Event()).image) == "red"

    def forbid(*_):
        pytest.fail("A valid thumbnail does not open the archive")

    monkeypatch.setattr(covers, "_open_local_archive", forbid)
    assert color(resolver.load(folder, Event()).image) == "red"
    assert len(list(cache.path.glob("*.png"))) == 1
    assert len(list(cache.path.glob("*.ref"))) == 1
    root.rename(root.with_name("Offline"))
    unavailable = request(index.refresh(shot.source, Event()))
    assert not unavailable.entry.available
    assert color(resolver.load(unavailable, Event()).image) == "red"
    assert (root.with_name("Offline") / original.relative_to(root)).read_bytes() == original_data


def test_folder_candidate_changes_after_scan(library):
    root, index, source, _, _, resolver = library
    old = issue(root / "Series" / "2.cbz", "red")
    shot = index.refresh(source, Event())
    first = request(shot)
    assert color(resolver.load(first, Event()).image) == "red"
    earlier = issue(old.with_name("1.cbz"), "blue")
    shot = index.refresh(shot.source, Event())
    assert color(resolver.load(request(shot), Event()).image) == "blue"
    earlier.unlink()
    updated = request(index.refresh(shot.source, Event()))
    assert updated.entry.id == first.entry.id
    assert color(resolver.load(updated, Event()).image) == "red"


def test_concurrent_folder_and_issue_extract_once(library, monkeypatch):
    root, index, source, cache, _, resolver = library
    issue(root / "Series" / "2.cbz", "red")
    shot = index.refresh(source, Event())
    folder = request(shot)
    child = next(folders.indexed_issues(shot.catalog, folder.entry.path))
    raw_extract = covers.extract
    extracts = []

    def tracked(*args):
        extracts.append(True)
        return raw_extract(*args)

    monkeypatch.setattr(covers, "extract", tracked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(resolver.load, folder, Event())
        b = pool.submit(cache.load, covers.Request(shot.source, child), Event())
        assert color(a.result().image) == color(b.result().image) == "red"
    assert extracts == [True]


def test_manual_priority_survives_reload_disable_and_auto_cache_cleanup(library):
    root, index, source, cache, manual, resolver = library
    issue(root / "Series" / "2.cbz", "red")
    other = root.with_name("Other")
    issue(other / "Series" / "1.cbz", "lime")
    other_source = index.add(str(other), Event()).source
    other_folder = request(index.refresh(other_source, Event()))
    shot = index.refresh(source, Event())
    folder = request(shot)
    assert color(resolver.load(folder, Event()).image) == "red"
    external = root.with_name("input.png")
    external.write_bytes(picture("blue"))
    original = external.read_bytes()
    manual.save(folder.entry.id, folders.user_image(external))
    assert external.read_bytes() == original
    external.unlink()
    for path in cache.path.iterdir():
        path.unlink()
    reopened = comics_index.ComicsIndex(index.path)
    saved = request(reopened.read(source.id))
    assert saved.entry.id == folder.entry.id
    assert color(resolver.load(saved, Event()).image) == "blue"
    reopened.set_active(source.id, False, Event())
    assert color(manual.read(folder.entry.id)) == "blue"
    enabled = reopened.set_active(source.id, True, Event())
    current = request(reopened.refresh(enabled.source, Event()))
    assert current.entry.id == folder.entry.id
    assert color(resolver.load(current, Event()).image) == "blue"
    assert color(resolver.load(other_folder, Event()).image) == "lime"
    manual.remove(folder.entry.id)
    assert color(resolver.load(current, Event()).image) == "red"


def test_failed_manual_replacement_keeps_previous_cover(library, monkeypatch):
    root, index, source, _, manual, _ = library
    issue(root / "Series" / "1.cbz", "red")
    folder = request(index.refresh(source, Event()))
    original = covers._decode(picture("red"))
    manual.save(folder.entry.id, original)

    def fail(*_):
        raise OSError("disk write failed")

    with monkeypatch.context() as patch:
        patch.setattr(covers.os, "replace", fail)
        with pytest.raises(OSError):
            manual.save(folder.entry.id, covers._decode(picture("blue")))
    assert color(manual.read(folder.entry.id)) == "red"
    assert len(list(manual.path.iterdir())) == 1


def test_unverified_source_and_redirected_image_are_never_decoded(library, monkeypatch):
    root, index, source, _, _, resolver = library
    folder = root / "Series"
    folder.mkdir()
    external = root.with_name("other.png")
    external.write_bytes(picture("red"))
    shot = index.refresh(source, Event())
    known = request(shot)
    (folder / "folder.png").write_bytes(picture("red"))
    with monkeypatch.context() as patch:
        patch.setattr(comics_locations, "locate", lambda _: comics_locations.Location("", "", "another-volume"))
        assert resolver.load(known, Event()).image.isNull()
    (folder / "folder.png").unlink()
    link = folder / "cover.png"
    try:
        link.symlink_to(external)
    except OSError:
        # Windows runners may prohibit file symlinks. Exercise the same
        # reparse-point rejection by marking the candidate's metadata.
        link.write_bytes(external.read_bytes())
        real_is_link = covers._is_link
        inode = link.stat().st_ino
        monkeypatch.setattr(covers, "_is_link", lambda info: info.st_ino == inode or real_is_link(info))
    assert resolver.load(known, Event()).image.isNull()


def test_folder_auto_candidate_budget(library, monkeypatch):
    root, index, source, _, _, resolver = library
    for i in range(folders.MAX_ISSUES + 1):
        issue(root / "Series" / f"{i}.cbz", None)
    shot = index.refresh(source, Event())
    tried = []

    def no_cover(item, *_):
        tried.append(item.entry.title)
        return covers.CoverResult(QImage(), 1234)

    monkeypatch.setattr(resolver.cache, "load", no_cover)
    result = resolver.load(request(shot), Event())
    assert result.image.isNull() and result.retry_at_ns == 1234
    assert tried == [str(i) for i in range(folders.MAX_ISSUES)]


def test_folder_cover_picker_and_catalog(app, tmp_path, monkeypatch):
    root = tmp_path / "Атлас комиксов"
    series = root / "Северный ветер"
    palette = ("#183549", "#23546D", "#E1AD63")
    path = series / "Книга 1" / "01 - Открытие.cbz"
    path.parent.mkdir(parents=True)
    archive(path, [("1.png", illustrated_cover("Открытие", palette))])
    other = root / "Город фонарей"
    other.mkdir()
    (other / "folder.png").write_bytes(illustrated_cover("Город фонарей", ("#3B243E", "#693754", "#EE8767")))
    archive(root / "Тихая орбита.cbz",
            [("1.png", illustrated_cover("Тихая орбита", ("#252B53", "#495482", "#98C9D1")))])
    external = tmp_path / "Обложка.png"
    external.write_bytes(picture("red"))
    win = MainWindow()
    dialog = None
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for(lambda: sum(tab.model.index(i, 0).data(COVER_ROLE) is not None
                             for i in range(tab.model.rowCount())) == 3)
        capture(win, "18-comics-folder-covers.png")
        row = next(i for i, card in enumerate(tab.model.entries) if card.title == series.name)
        card = tab.model.entries[row]
        click_card(tab, row)
        wait_for(lambda: tab.model.index(0, 0).data(COVER_ROLE) is not None)
        capture(win, "19-comics-nested-folder-covers.png")
        tab.back.click()
        dialog = FolderCoverDialog(tab, tab.covers, card)
        dialog.show()
        assert dialog.list.count() == 1 and "Открытие" in dialog.list.item(0).text()
        dialog.list.setCurrentRow(0)
        wait_for(dialog.save.isEnabled)
        assert not dialog.preview.pixmap().isNull()
        capture(dialog, "20-comics-folder-cover-picker.png")
        dialog.save.click()
        manual = tab.covers.user_covers
        assert not manual.read(card.entry.id).isNull()
        dialog = FolderCoverDialog(tab, tab.covers, card)
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(external), ""))
        dialog._choose_file()
        wait_for(dialog.save.isEnabled)
        dialog.save.click()
        assert color(manual.read(card.entry.id)) == "red"
        dialog = FolderCoverDialog(tab, tab.covers, card)
        dialog._automatic()
        dialog.reject()
        assert color(manual.read(card.entry.id)) == "red"
        dialog = FolderCoverDialog(tab, tab.covers, card)
        dialog._automatic()
        dialog.save.click()
        assert manual.read(card.entry.id).isNull()
    finally:
        if dialog is not None:
            dialog.close()
        win.close()


def test_removed_candidate_does_not_return_as_offline_cover(library):
    root, index, source, _, _, resolver = library
    path = issue(root / "Series" / "1.cbz", "red")
    shot = index.refresh(source, Event())
    assert color(resolver.load(request(shot), Event()).image) == "red"
    path.unlink()
    shot = index.refresh(shot.source, Event())
    assert resolver.load(request(shot), Event()).image.isNull()
    root.rename(root.with_name("Offline"))
    assert resolver.load(request(index.refresh(shot.source, Event())), Event()).image.isNull()


def test_picker_paginates_without_loading_unselected_covers(app, tmp_path, monkeypatch):
    root = tmp_path / "Collection"
    folder = root / "Series"
    folder.mkdir(parents=True)
    for i in range(50):
        (folder / f"Issue {i + 1}.cbz").touch()
    win = MainWindow()
    dialog = None
    try:
        tab = load_window(win, root, monkeypatch)
        wait_for(lambda: not tab.covers.timer.isActive())

        def unexpected(*_):
            pytest.fail("A page of titles should not decode covers before selection")

        monkeypatch.setattr(tab.covers, "start_preview", unexpected)
        dialog = FolderCoverDialog(tab, tab.covers, tab.model.entries[0])
        assert dialog.list.count() == 24 and not dialog.back.isEnabled()
        dialog.forward.click()
        assert dialog.list.item(0).text() == "Issue 25"
        dialog.forward.click()
        assert dialog.list.count() == 2 and not dialog.forward.isEnabled()
        dialog.back.click()
        assert dialog.list.item(0).text() == "Issue 25"
    finally:
        if dialog is not None:
            dialog.close()
        win.close()
