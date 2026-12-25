"""Обновление опубликованной версии с уже частично загруженным каталогом."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from threading import Event

from check_windows_upgrade import extract, digest, running, stop, screenshot, read_entry
from fb2kindle import comics_index, core, editorial, reading, __version__
from fixtures import make_library


def verify_conversion(installed, work):
    source = make_library(work / 'Книги') / 'Азимов Айзек' / 'Я, робот.fb2'
    before = digest(source)
    book = core.read_metadata(source)
    settings = core.Settings(output_dir=str(work / 'Kindle'), output_format='kfx')
    destination, = core.plan_outputs([book], settings)
    job = core.Job(book, destination)
    done = Event()
    core.Converter([job], settings, installed / 'fbc/fbc.exe', lambda _: None, done.set).start()
    assert done.wait(90), 'Конвертация не завершилась'
    assert job.status == 'done', (job.message, job.details)
    assert destination.suffix == '.kfx' and destination.stat().st_size > 1000
    assert digest(source) == before


def main():
    parser = argparse.ArgumentParser()
    for name in ('old-zip', 'new-zip', 'work-dir', 'report'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--old-version', default='2.2.0')
    parser.add_argument('--same-converter', action='store_true')
    parser.add_argument('--from-comics-tab', action='store_true')
    args = parser.parse_args()
    if os.name != 'nt':
        raise SystemExit('Требуется Windows')
    work = args.work_dir.resolve()
    assert not work.exists()
    work.mkdir(parents=True)
    report_path = args.report.resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    old_version = args.old_version
    report = {'source_version': old_version, 'target_version': __version__, 'success': False}
    installed_exe = None
    try:
        old_app = extract(args.old_zip.resolve(), work / 'Старая версия')
        new_app = extract(args.new_zip.resolve(), work / __version__)
        if args.same_converter:
            converter = digest(old_app / 'fbc/fbc.exe')
            assert converter == digest(new_app / 'fbc/fbc.exe'), 'В новой сборке изменился fb2cng'
            report['converter_sha256'] = converter
        installed = work / 'Программа с каталогом'
        shutil.copytree(old_app, installed)
        installed_exe = installed / 'FB2 Kindle.exe'
        appdata, temp = work / 'Данные', work / 'Временные файлы'
        appdata.mkdir(); temp.mkdir()
        env = {**os.environ, 'APPDATA': str(appdata), 'TEMP': str(temp), 'TMP': str(temp), 'QT_QPA_PLATFORM': 'offscreen'}
        os.environ['APPDATA'] = str(appdata)
        data = core.data_dir()
        settings = core.Settings(wiki_enabled=False, last_tab=2)
        if args.from_comics_tab:
            collection = work / 'Комиксы'
            collection.mkdir()
            comics_path = data / 'comics.sqlite3'
            index = comics_index.ComicsIndex(comics_path)
            index.initialize('', Event())
            source = index.add(str(collection), Event()).source
            index.refresh(source, Event())
            settings.last_tab = 4
            settings.comics_root = str(collection)
        settings.save()
        history = reading.ReadingStore()
        entry = reading.Entry('Сохранённая запись', 'Автор', status='read', rating=5)
        history.save(entry)
        legacy = {'id': 'collection:123', 'kind': 'collection', 'title': 'Уже начатая подборка',
                  'url': 'https://www.livelib.ru/selection/123', 'complete': False, 'page': 2,
                  'expected': 100, 'books': [], 'staged': {}}
        for i in range(20):
            legacy['staged'][f'book:{i}'] = {'ref': f'book:{i}', 'title': f'Полученная книга {i}',
                'author': 'Тестовый автор', 'genres': [], 'url': f'https://www.livelib.ru/book/{i}'}
        db = sqlite3.connect(data / 'editorial.sqlite3')
        with db:
            db.execute('CREATE TABLE documents (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE state (key TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('INSERT INTO documents VALUES (?,?)', (legacy['id'], json.dumps(legacy, ensure_ascii=False)))
            for key, value in [('collection_index', 2), ('article_index', 1), ('enabled', False), ('weekly', False)]:
                db.execute('INSERT INTO state VALUES (?,?)', (key, json.dumps(value)))
        db.close()
        screenshot(installed_exe, report_path.parent / f'18-old-{old_version}-partial-catalog.png', env)
        if args.from_comics_tab:
            comics_before = digest(comics_path)
        before_history = read_entry(history.path, entry.key)
        result = subprocess.run([str(installed_exe), '--apply-update', str(args.new_zip.resolve())], env=env,
                                cwd=installed, timeout=90)
        assert result.returncode == 0
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                replaced = digest(installed_exe) == digest(new_app / 'FB2 Kindle.exe')
            except OSError:
                replaced = False
            if replaced and running(installed_exe):
                break
            time.sleep(1)
        else:
            raise AssertionError(f'Обновление с {old_version} не перезапустилось')
        stop(installed_exe)
        if args.same_converter:
            assert converter == digest(installed / 'fbc/fbc.exe')
        screenshot(installed_exe, report_path.parent / f'19-upgraded-from-{old_version}-partial-catalog.png', env)
        if args.from_comics_tab:
            assert digest(comics_path) == comics_before
            assert core.Settings.load().comics_root == str(collection)
            report["comics_data_preserved"] = True
            print('PASS: индекс комиксов сохранён', flush=True)
        if args.same_converter or args.from_comics_tab:
            verify_conversion(installed, work)
            report["bundled_kfx_conversion"] = True
            print('PASS: установленный конвертер создал KFX', flush=True)
        catalog = editorial.Catalog(data / 'editorial.sqlite3')
        assert catalog.documents() == [legacy], 'Промежуточные страницы были изменены при запуске'
        candidates = catalog.candidates()
        assert len(candidates) == 20
        assert all(c['sources'][0]['partial'] for c in candidates)
        assert read_entry(history.path, entry.key) == before_history, 'Обновление изменило историю'
        catalog.request_refresh()
        assert catalog.documents() == [legacy], 'Проверить сейчас сбросило прогресс'
        report.update(success=True, restored_candidates=len(candidates), preserved_next_page=2,
                      history_preserved=True, check_now_preserves_progress=True)
        print(f'PASS: {old_version} → {__version__} сохраняет 20 книг, страницу продолжения и историю; кандидаты сразу доступны', flush=True)
    except Exception as e:
        report['error'] = str(e)
        raise
    finally:
        if installed_exe:
            try:
                stop(installed_exe)
            except Exception as cleanup_error:
                report['cleanup_error'] = str(cleanup_error)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
