import os
from contextlib import nullcontext
from pathlib import Path
from threading import Event

import pytest

from test_comics import app
from test_comics_covers import archive, color, picture
from fb2kindle import comics_catalog, comics_covers, comics_index, comics_locations
from fb2kindle.comics_catalog import ROOT, Availability


@pytest.mark.parametrize("change", ["server", "file_id", "unavailable"])
def test_smb_path_and_file_identity_are_checked_before_reusing_entries(tmp_path, monkeypatch, change):
    share = r"\\?\UNC\NAS\Comics"
    ids = (42, 17)
    monkeypatch.setattr(comics_locations, "_windows_directory_handle",
                        lambda _path, *, read_attributes: nullcontext(1))
    monkeypatch.setattr(comics_locations, "windows_handle_path", lambda _handle, *, network: share)
    monkeypatch.setattr(comics_locations, "_windows_file_id", lambda _handle: ids)
    monkeypatch.setattr(comics_locations, "locate",
                        lambda root: comics_locations._windows_location(Path(root), r"\\NAS\Comics"))

    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(tmp_path), Event()).source
    assert source.volume_path == r"\\NAS\Comics"
    assert comics_locations.overlaps(source.volume_path, r"\\nas\comics\Volume 1")
    assert not comics_locations.overlaps(source.volume_path, r"\\nas\comics2")
    issue = comics_catalog.Entry(Path("Old.cbz"), False)
    catalog = comics_catalog.Catalog(folders={ROOT: [issue]}, root_accessible=True)
    index.finish_scan(source, index.start_scan(source, Event()), catalog, Event())
    previous, = index.read(source.id).catalog.folders[ROOT]

    if change == "server":
        share = r"\\?\UNC\OtherNAS\Comics"
    elif change == "file_id":
        ids = (42, 18)
    else:
        ids = (0, 0)
    refreshed = index.refresh(source, Event())
    old, = refreshed.catalog.folders[ROOT]
    assert old.id == previous.id and old.availability is Availability.LAST_KNOWN
    assert refreshed.source.verification == ("unverified" if change == "unavailable" else "mismatch")


@pytest.mark.skipif(not os.environ.get("COMICS_TEST_SMB_ROOT"), reason="Requires a Windows SMB test share")
def test_windows_smb_mapped_drive_and_unc_catalog(app, tmp_path):
    unc = Path(os.environ["COMICS_TEST_SMB_ROOT"])
    drive = Path(os.environ["COMICS_TEST_SMB_DRIVE"])
    series = unc / "Series"
    series.mkdir()
    (series / "cover.png").write_bytes(picture("blue"))
    archive(series / "Chapter 1.zip", [("2.png", picture("red"))])
    pages = unc / "Tom 01"
    pages.mkdir()
    (pages / "2.png").write_bytes(picture("lime"))

    index = comics_index.ComicsIndex(tmp_path / "comics.sqlite3")
    index.initialize("", Event())
    source = index.add(str(drive), Event()).source
    assert source.identity_key == comics_locations.locate(str(unc)).identity
    with pytest.raises(comics_index.SourceError, match="перекрывается"):
        index.add(str(series), Event())
    refreshed = index.refresh(source, Event())
    assert refreshed.source.verification == "verified"
    assert refreshed.source.scan_result == "complete"
    chapter, = refreshed.catalog.folders[Path("Series")]
    assert chapter.format == "zip"
    volume = next(entry for entry in refreshed.catalog.folders[ROOT] if entry.format == "pages")
    cache = comics_covers.CoverCache(tmp_path / "covers")
    assert color(cache.load(comics_covers.Request(refreshed.source, chapter), Event()).image) == "red"
    assert color(cache.load(comics_covers.Request(refreshed.source, volume), Event()).image) == "lime"
