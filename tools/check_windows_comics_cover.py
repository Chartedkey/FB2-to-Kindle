"""Verify that the bundled Windows build extracts a solid RAR4 cover."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtGui import QImage

from fb2kindle import comics_catalog, comics_covers, comics_index, core


def main(exe, screenshot):
    with TemporaryDirectory(prefix="cover-check-") as directory:
        work = Path(directory)
        os.environ["APPDATA"] = str(work / "profile")
        collection = work / "Comics"
        collection.mkdir()
        shutil.copyfile(ROOT / "tests" / "data" / "solid-rar4.cbr", collection / "Volume 1.cbr")
        core.Settings(last_tab=4, wiki_enabled=False).save()
        index = comics_index.ComicsIndex(core.data_dir() / "comics.sqlite3")
        index.initialize("", Event())
        snapshot = index.refresh(index.add(str(collection), Event()).source, Event())
        entry, = snapshot.catalog.folders[comics_catalog.ROOT]
        key = comics_covers.Request(snapshot.source, entry).key
        thumbnail = core.data_dir() / "comics-covers" / (key + ".png")
        env = dict(os.environ)
        env.pop("LIBARCHIVE", None)
        env.pop("ARCHIVE_RUNTIME", None)
        for _ in range(2):
            subprocess.run([str(exe), "--screenshot", str(screenshot)], check=True,
                           env=env, cwd=exe.parent, timeout=90)
            image = QImage(str(thumbnail))
            if not image.isNull() and image.pixelColor(0, 0).name() == "#ff0000":
                assert screenshot.is_file()
                print("PASS: packaged EXE extracted the solid RAR4 cover")
                return
        raise AssertionError("The packaged EXE did not extract the expected solid RAR4 cover")


if __name__ == "__main__":
    main(*(Path(argument).resolve() for argument in sys.argv[1:]))
