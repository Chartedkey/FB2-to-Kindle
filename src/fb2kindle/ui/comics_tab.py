"""Вкладка локального каталога комиксов."""

from __future__ import annotations

from collections import Counter, deque
from html import escape
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import QModelIndex, QPoint, QPersistentModelIndex, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QListView, QMenu, QVBoxLayout, QWidget)

from .. import comics_catalog, comics_index, core
from ..comics_catalog import Availability
from .common import bold, button, muted
from .comics_catalog_view import COVER_ROLE, Card, CatalogCard, CatalogModel, CatalogView, issues_label, quantity
from .comics_cover_loader import CoverLoader
from .comics_folder_cover_dialog import FolderCoverDialog
from .comics_issue_details import IssueDetails
from .comics_metadata_loader import MetadataLoader
from .comics_sources import SourcesDialog, source_status

def _index_task(operation, cancelled, result):
    try:
        index = comics_index.ComicsIndex(core.data_dir() / "comics.sqlite3")
        result.put((operation(index, cancelled), ""))
    except Exception as error:
        result.put(([], str(error) or type(error).__name__))


class ComicsTab(QWidget):
    def __init__(self, settings: core.Settings):
        super().__init__()
        self.setObjectName("comicsCatalog")
        self.setStyleSheet("""
            QWidget#comicsCatalog { background: #F3F3F3; }
            QLabel#comicsTitle { color: #1C2733; font-size: 23px; font-weight: 600; }
            QLabel#comicsEmptyTitle { color: #1C2733; font-size: 19px; font-weight: 600; }
            QPushButton[viewSwitch="true"] { min-width: 62px; padding: 5px 9px; }
            QPushButton[viewSwitch="true"]:checked {
                background: #E8F2FC; color: #005FB8; border: 1px solid #91B9DE; font-weight: 600;
            }
            QWidget#comicsEmpty { background: #FFFFFF; border: 1px solid #E1E5EA; border-radius: 12px; }
        """)
        self.settings = settings
        self.folder = comics_catalog.ROOT
        self.source_id: str | None = None
        self.snapshots: dict[str, comics_index.Snapshot] = {}
        self.loaded = False
        self.error = ""
        self.jobs: dict[str | None, tuple[SimpleQueue, Event, str]] = {}
        self.scan_queue: deque[str] = deque()
        self.dialog: SourcesDialog | None = None
        self.cover_dialog: FolderCoverDialog | None = None
        self.issue_dialog: IssueDetails | None = None
        self.poll = QTimer(self, interval=40)
        self.poll.timeout.connect(self._receive)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.setSpacing(8)
        names = QVBoxLayout()
        names.setSpacing(3)
        heading = bold("Комиксы и манга")
        heading.setObjectName("comicsTitle")
        heading.setAccessibleName("Комиксы и манга")
        names.addWidget(heading)
        self.summary = muted()
        self.summary.setWordWrap(True)
        names.addWidget(self.summary)
        header.addLayout(names, 1)
        self.add = button("Добавить папку", primary=True, slot=self.choose_folder)
        self.refresh = button("Обновить все", slot=self._start_scan)
        self.folders = button("Папки", slot=self.show_sources)
        for control in (self.add, self.refresh, self.folders):
            header.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header)

        self.toolbar = QWidget()
        actions = QHBoxLayout(self.toolbar)
        actions.setContentsMargins(0, 0, 0, 0)
        self.back = button("Назад", slot=self._go_back)
        actions.addWidget(self.back)
        self.breadcrumbs = QLabel()
        self.breadcrumbs.setTextFormat(Qt.TextFormat.RichText)
        self.breadcrumbs.setWordWrap(True)
        self.breadcrumbs.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.breadcrumbs.linkActivated.connect(self._follow_breadcrumb)
        actions.addWidget(self.breadcrumbs, 1)
        self.view_modes = QButtonGroup(self)
        self.tiles = button("Плитка", slot=lambda: self._set_view_mode(QListView.ViewMode.IconMode))
        self.list_mode = button("Список", slot=lambda: self._set_view_mode(QListView.ViewMode.ListMode))
        for control in (self.tiles, self.list_mode):
            control.setProperty("viewSwitch", True)
            control.setCheckable(True)
            self.view_modes.addButton(control)
            actions.addWidget(control)
        self.tiles.setChecked(True)
        layout.addWidget(self.toolbar)

        self.message = muted()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

        self.grid = CatalogView()
        self.grid.setAccessibleName("Папки и выпуски")
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setLayoutMode(QListView.LayoutMode.Batched)
        self.grid.setUniformItemSizes(True)
        self.grid.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.grid.setSpacing(6)
        self.grid.setMouseTracking(True)
        self.grid.setStyleSheet("background: transparent; border: 0; outline: 0;")
        self.covers = CoverLoader(self.grid)
        self.metadata = MetadataLoader(self.grid, self.covers)
        self.metadata.changed.connect(self._metadata_changed)
        self.model = CatalogModel(self.grid, self.covers)
        self.grid.setModel(self.model)
        self.grid.setItemDelegate(CatalogCard(self.grid, self.covers, self.metadata))
        self.grid.clicked.connect(self._open)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._card_menu)
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), self.grid)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(lambda: self._open(self.grid.currentIndex()))
        layout.addWidget(self.grid, 1)

        self.empty = QWidget()
        self.empty.setObjectName("comicsEmpty")
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setSpacing(10)
        empty_layout.addStretch()
        empty_heading = bold("Добавьте папку с комиксами")
        empty_heading.setObjectName("comicsEmptyTitle")
        for label in (empty_heading,
                      muted("Здесь появятся выпуски, тома и вложенные коллекции."),
                      muted("Исходные файлы останутся на своих местах.")):
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_layout.addWidget(label)
        empty_layout.addStretch()
        layout.addWidget(self.empty, 1)
        self._show_folder()

    def _set_view_mode(self, mode):
        if self.grid.viewMode() == mode:
            return
        bar = self.grid.verticalScrollBar()
        at_start = bar.value() == bar.minimum()
        selected = self.grid.currentIndex()
        anchor = selected if self.grid.visualRect(selected).intersects(self.grid.viewport().rect()) else None
        if anchor is None and not at_start:
            for y in (1, 8, 24, 48, 80):
                candidate = self.grid.indexAt(QPoint(self.grid.spacing() + 2, y))
                if self.model.card_row(candidate) is not None:
                    anchor = candidate
                    break
        anchor = QPersistentModelIndex(anchor) if anchor is not None else QPersistentModelIndex()
        tile = mode == QListView.ViewMode.IconMode
        self.grid.setViewMode(mode)
        self.grid.setFlow(QListView.Flow.LeftToRight if tile else QListView.Flow.TopToBottom)
        self.grid.setWrapping(tile)
        self.grid.doItemsLayout()
        if at_start:
            self.grid.scrollToTop()
        elif anchor.isValid():
            self.grid.scrollTo(QModelIndex(anchor), QAbstractItemView.ScrollHint.PositionAtTop)

    def ensure_loaded(self):
        if not self.loaded and None not in self.jobs:
            legacy = self.settings.comics_root
            self._submit(None, lambda index, cancelled: index.initialize(legacy, cancelled), "load")

    def show_sources(self):
        if self.dialog is None:
            self.dialog = SourcesDialog(self)
        self._update_dialog()
        self.dialog.show()
        self.dialog.raise_()

    def _card_menu(self, point):
        index = self.grid.indexAt(point)
        if not index.isValid():
            return
        card = self.model.card(index)
        if card is None or not card.entry.id or card.source.id in self._disabling_sources():
            return
        menu = QMenu(self.grid)
        if card.entry.is_folder:
            menu.addAction("Изменить обложку", lambda: self._edit_cover(card))
        else:
            menu.addAction("Сведения о выпуске", lambda: self._show_issue(card))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.grid.viewport().mapToGlobal(point))

    def _show_issue(self, card):
        self.issue_dialog = IssueDetails(self, self.metadata.store, card)
        try:
            self.issue_dialog.exec()
        finally:
            self.issue_dialog.deleteLater()
            self.issue_dialog = None

    def _metadata_changed(self, source, entry_id, path, title, facts):
        snapshot = self.snapshots.get(source.id)
        if (snapshot is None or not snapshot.source.active or source.id in self._disabling_sources()
                or snapshot.source.scanned_at_ns != source.scanned_at_ns
                or snapshot.source.verification != source.verification):
            return
        parents = snapshot.catalog.apply_metadata(entry_id, path, title, facts)
        self.model.metadata_changed(source.id, entry_id, parents)
        if self.issue_dialog and self.issue_dialog.card.entry.id == entry_id:
            self.issue_dialog.read()

    def _edit_cover(self, folder):
        snapshot = self.snapshots.get(folder.source.id)
        if (self.cover_dialog or snapshot is None or snapshot.catalog is not folder.catalog
                or folder.source.id in self._disabling_sources()):
            return
        dialog = FolderCoverDialog(self, self.covers, folder)
        self.cover_dialog = dialog
        self.covers.editing = True
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.covers.cover_edited(folder.entry.id)
        finally:
            self.cover_dialog = None
            self.covers.editing = False
            dialog.deleteLater()

    def choose_folder(self):
        if None in self.jobs or not self.loaded:
            return
        folder = QFileDialog.getExistingDirectory(self, "Папка с комиксами")
        if folder:
            def add(index, cancelled):
                snapshot = index.add(folder, cancelled)
                return [snapshot] if snapshot else []

            self._submit(None, add, "add")

    def edit_source(self, source_id, name, kind):
        self._submit(source_id, lambda index, cancelled: [
            index.update(source_id, name=name, kind=kind, cancelled=cancelled)
        ], "manage")

    def set_source_active(self, source_id, active):
        if not active:
            if source_id in self.scan_queue:
                self.scan_queue.remove(source_id)
            job = self.jobs.get(source_id)
            if job and job[2] == "scan":
                job[1].set()
                del self.jobs[source_id]
        self._submit(source_id, lambda index, cancelled: [
            index.set_active(source_id, active, cancelled)
        ], "enable" if active else "disable")
        if not active:
            self.covers.reset(self.model.entries, self._disabling_sources())

    def _disabling_sources(self):
        return {source_id for source_id, job in self.jobs.items() if job[2] == "disable"}

    def confirm_source(self, source_id):
        self._submit(source_id, lambda index, cancelled: [index.confirm(source_id, cancelled)], "confirm")

    def _start_scan(self):
        self.error = ""
        for snapshot in self.snapshots.values():
            if snapshot.source.active:
                self.covers.retry(snapshot.source.id)
                self.refresh_source(snapshot.source.id, start=False)
        self._dispatch_scans()

    def refresh_source(self, source_id, *, start=True):
        if source_id not in self.jobs and source_id not in self.scan_queue:
            self.scan_queue.append(source_id)
        if start:
            self.covers.retry(source_id)
            self.error = ""
            self._dispatch_scans()

    def _dispatch_scans(self):
        # A slow filesystem cannot hold up every other source.
        active = sum(job[2] == "scan" for job in self.jobs.values())
        while self.scan_queue and active < 3:
            source_id = self.scan_queue.popleft()
            snapshot = self.snapshots.get(source_id)
            if source_id not in self.jobs and snapshot and snapshot.source.active:
                source = snapshot.source
                self._submit(source_id, lambda index, cancelled, source=source: [
                    index.refresh(source, cancelled)
                ], "scan")
                active += 1

    def _submit(self, key, operation, kind):
        if key in self.jobs:
            return
        if kind != "scan":
            self.error = ""
        result, cancelled = SimpleQueue(), Event()
        self.jobs[key] = (result, cancelled, kind)
        if kind in ("scan", "disable"):
            self._schedule_metadata()
        try:
            Thread(target=_index_task, args=(operation, cancelled, result), daemon=True).start()
        except RuntimeError as error:
            result.put(([], str(error)))
        self.poll.start()
        self._update_status()

    def _receive(self):
        changed = False
        for key, (result, _, kind) in list(self.jobs.items()):
            try:
                snapshots, error = result.get_nowait()
            except Empty:
                continue
            del self.jobs[key]
            if error:
                self.error = f"Индекс комиксов недоступен. {error}" if kind == "load" else error
            else:
                self.loaded = True
                for snapshot in snapshots:
                    source = snapshot.source
                    if self.cover_dialog and self.cover_dialog.card.source.id == source.id:
                        self.cover_dialog.reject()
                    if self.issue_dialog and self.issue_dialog.card.source.id == source.id:
                        self.issue_dialog.reject()
                    self.snapshots[source.id] = snapshot
                    if source.active and (kind in ("add", "enable", "confirm") or
                                          kind == "load" and source.scan_result == "never"):
                        self.refresh_source(source.id, start=False)
                # Keep the old single-root setting for older versions.
                active = [snapshot.source.root for snapshot in self.snapshots.values() if snapshot.source.active]
                if active and self.settings.comics_root not in active:
                    self.settings.comics_root = active[0]
                    self.settings.save()
            changed = True
        if changed:
            self._show_folder()
            self._dispatch_scans()
        if not self.jobs:
            self.poll.stop()

    def shutdown(self):
        if self.cover_dialog:
            self.cover_dialog.reject()
        if self.issue_dialog:
            self.issue_dialog.reject()
        self.metadata.shutdown()
        self.covers.shutdown()
        for _, cancelled, _ in self.jobs.values():
            cancelled.set()
        self.poll.stop()
        self.jobs.clear()
        self.scan_queue.clear()

    def _open(self, index):
        item = self.model.card(index)
        if item and item.entry.is_folder:
            self.source_id, self.folder = item.source.id, item.entry.path
            self._show_folder()

    def _go_back(self):
        if self.folder == comics_catalog.ROOT:
            self.source_id = None
        else:
            self.folder = self.folder.parent
        self._show_folder()

    def _follow_breadcrumb(self, depth: str):
        level = int(depth)
        if level == 0:
            self.source_id = None
            self.folder = comics_catalog.ROOT
        else:
            self.folder = Path(*self.folder.parts[:level - 1])
        self._show_folder()

    def _show_folder(self):
        snapshot = self.snapshots.get(self.source_id)
        if snapshot is not None and not snapshot.source.active:
            self.source_id, self.folder = None, comics_catalog.ROOT
            snapshot = None
        active = [item for item in self.snapshots.values() if item.source.active]
        self.empty.setVisible(not active)
        self.grid.setVisible(bool(active))
        self.toolbar.setVisible(bool(active))
        self.back.setEnabled(snapshot is not None)
        if snapshot:
            while self.folder not in snapshot.catalog.folders and self.folder != comics_catalog.ROOT:
                self.folder = self.folder.parent
            children = snapshot.catalog.folders.get(self.folder, [])
            cards = [Card(entry, snapshot.source, catalog=snapshot.catalog) for entry in children]
            parts = [snapshot.source.name, *self.folder.parts]
        else:
            names = Counter(item.source.name.casefold() for item in active)
            cards = []
            for item in active:
                source = item.source
                available = source.verification == "verified" and source.scan_result in ("complete", "partial")
                entry = comics_catalog.Entry(comics_catalog.ROOT, True, id=source.id,
                                             availability=Availability.PRESENT if available else Availability.LAST_KNOWN)
                caption = source.root if names[source.name.casefold()] > 1 else ""
                cards.append(Card(entry, source, caption, item.catalog))
            cards.sort(key=lambda card: (comics_catalog.natural_title_key(card.title), card.source.root))
            parts = []
        self.covers.reset(cards, self._disabling_sources())
        self.model.replace(cards)
        self.grid.setUniformItemSizes(not self.model.sections)
        self._schedule_metadata()
        self.grid.scrollToTop()

        labels = ["Каталог", *(escape(part) for part in parts)]
        links = [f'<a href="{depth}" style="color:#005FB8;">{label}</a>'
                 for depth, label in enumerate(labels[:-1])]
        self.breadcrumbs.setText(" &nbsp;›&nbsp; ".join([*links, labels[-1]]))
        self.breadcrumbs.setToolTip(f"<qt>{escape(str(Path(snapshot.source.root) / self.folder))}</qt>" if snapshot else "")
        self._show_summary(active, snapshot)
        self._update_status()

    def _show_summary(self, active, snapshot):
        scoped = [(snapshot, self.folder)] if snapshot else [(item, comics_catalog.ROOT) for item in active]
        summaries = [item.catalog.summaries.get(path) for item, path in scoped]
        collections = sum(card.entry.is_folder and card.entry.last_known_present
                          and card.entry.availability is not Availability.ABSENT for card in self.model.entries)
        issues = sum(summary.issues for summary in summaries if summary)
        saved = any(item.source.verification != "verified" or item.source.scan_result == "unavailable"
                    for item, _ in scoped) or any(summary.unverified for summary in summaries if summary)
        count = " · ".join((quantity(collections, ("коллекция", "коллекции", "коллекций")), issues_label(issues)))
        self.summary.setText(count + (" · по сохранённым данным" if saved else ""))

    def _schedule_metadata(self):
        blocked = {key for key, job in self.jobs.items() if job[2] in ("scan", "disable")}
        eligible = any(snapshot.source.active and snapshot.source.verification == "verified"
                       and source_id not in blocked for source_id, snapshot in self.snapshots.items())
        self.metadata.reset(self.model.entries, blocked, eligible)

    def _update_status(self):
        active = [item.source for item in self.snapshots.values() if item.source.active]
        self.refresh.setEnabled(any(source.id not in self.jobs and source.id not in self.scan_queue for source in active))
        self.add.setEnabled(self.loaded and None not in self.jobs)
        message = self.error
        if not message and self.jobs:
            message = "Обновление каталога…" if any(job[2] == "scan" for job in self.jobs.values()) else "Загрузка каталога…"
        if not message:
            snapshot = self.snapshots.get(self.source_id)
            if snapshot and (snapshot.source.scan_result == "unavailable" or
                             snapshot.source.verification == "confirmation"):
                message = f"{source_status(snapshot.source)}. Показан сохранённый каталог."
            else:
                warnings = [f"{source.name} — {source_status(source)}" for source in active
                            if source.scan_result in ("unavailable", "partial") or
                            source.verification == "confirmation"]
                if warnings:
                    message = " · ".join(warnings[:2])
                    if len(warnings) > 2:
                        message += " · Остальные источники в окне «Папки»."
            if not message and any(not item.entry.available for item in self.model.entries):
                message = "Некоторые записи отсутствуют или их состояние не проверено."
            elif not message and active and not self.model.entries:
                message = "В этой папке пока нет выпусков или вложенных папок."
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self._update_dialog()

    def _update_dialog(self):
        if self.dialog:
            scanning = set(self.scan_queue) | {source_id for source_id, job in self.jobs.items() if job[2] == "scan"}
            self.dialog.set_sources([snapshot.source for snapshot in self.snapshots.values()],
                                    (set(self.jobs) | scanning) if self.loaded else {None}, scanning, self.error)
