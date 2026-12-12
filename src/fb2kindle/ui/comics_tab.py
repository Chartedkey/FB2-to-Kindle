"""Вкладка локального каталога комиксов."""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from html import escape
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import QAbstractListModel, QModelIndex, QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QListView, QMenu, QStyle,
                               QStyledItemDelegate, QVBoxLayout, QWidget)

from .. import comics_catalog, comics_index, core
from ..comics_catalog import Availability
from .common import bold, button, card, muted
from .comics_cover_loader import CoverLoader
from .comics_folder_cover_dialog import FolderCoverDialog
from .comics_issue_details import IssueDetails
from .comics_metadata_loader import MetadataLoader
from .comics_sources import SourcesDialog, source_status

COVER_ROLE = Qt.ItemDataRole.UserRole + 2
FOLDER_ROLE = Qt.ItemDataRole.UserRole + 3


@dataclass(frozen=True)
class Card:
    entry: comics_catalog.Entry
    source: comics_index.Source
    caption: str = ""
    catalog: comics_catalog.Catalog | None = None

    @property
    def title(self) -> str:
        if self.catalog and not self.entry.is_folder:
            return self.catalog.metadata_titles.get(self.entry.id, self.entry.title)
        return self.entry.title


class CatalogModel(QAbstractListModel):
    def __init__(self, view: QListView, covers: CoverLoader):
        super().__init__(view)
        self.covers = covers
        self.covers.changed.connect(self.cover_changed)
        self.entries: list[Card] = []
        self.rows_by_id = {}
        self.folder_icon = view.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.issue_icon = view.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)

    def replace(self, entries: list[Card]):
        self.beginResetModel()
        self.entries = entries
        self.rows_by_id = {card.entry.id: row for row, card in enumerate(entries)}
        self.endResetModel()

    def metadata_changed(self, entry_id):
        row = self.rows_by_id.get(entry_id)
        if row is not None:
            index = self.index(row, 0)
            self.dataChanged.emit(index, index, [Qt.ItemDataRole.DisplayRole])

    def cover_changed(self, row):
        index = self.index(row, 0)
        if index.isValid():
            self.dataChanged.emit(index, index, [COVER_ROLE])

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        item = self.entries[index.row()]
        entry = item.entry
        if role == Qt.ItemDataRole.DisplayRole:
            return item.title
        if role == COVER_ROLE:
            return self.covers.pixmap(index.row())
        if role == FOLDER_ROLE:
            return entry.is_folder
        if role == Qt.ItemDataRole.DecorationRole:
            return self.folder_icon if entry.is_folder else self.issue_icon
        if role == Qt.ItemDataRole.UserRole:
            return entry.available
        if role == Qt.ItemDataRole.UserRole + 1:
            return item.caption
        if role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.AccessibleDescriptionRole):
            title = entry.path.name if not item.caption else f"{entry.path.name} · {item.caption}"
            if entry.availability is Availability.ABSENT:
                title += " — отсутствие подтверждено"
            if entry.availability is Availability.LAST_KNOWN:
                last = "подтверждалось наличие" if entry.last_known_present else "подтверждалось отсутствие"
                title += f" — состояние не проверено. Последняя проверка: {last}."
            return title if role == Qt.ItemDataRole.AccessibleDescriptionRole else f"<qt>{escape(title)}</qt>"
        return None


class CatalogCard(QStyledItemDelegate):
    def __init__(self, view, covers, metadata):
        super().__init__(view)
        self.covers = covers
        self.metadata = metadata

    def paint(self, painter, option, index):
        self.metadata.prioritize(index.row())
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        bounds = option.rect.adjusted(0, 0, -1, -1)
        selected = option.state & QStyle.StateFlag.State_Selected
        hovered = option.state & QStyle.StateFlag.State_MouseOver
        painter.setPen(QColor("#005FB8" if selected else "#E5E5E5"))
        painter.setBrush(QColor("#EEF5FC" if selected or hovered else "#FFFFFF"))
        painter.drawRoundedRect(bounds, 10, 10)

        placeholder = QRect(0, 0, 130, 195)
        placeholder.moveTopLeft(bounds.topLeft() + QPoint((bounds.width() - 130) // 2, 10))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#F1F2F4"))
        painter.drawRoundedRect(placeholder, 6, 6)
        center = placeholder.center()
        cover = index.data(COVER_ROLE)
        if cover is None:
            icon = index.data(Qt.ItemDataRole.DecorationRole)
            icon.paint(painter, center.x() - 20, center.y() - 20, 40, 40)
            self.covers.prioritize(index.row())
        else:
            fit = cover.size().scaled(placeholder.size(), Qt.AspectRatioMode.KeepAspectRatio)
            target = QRect(QPoint(), QSize(max(1, fit.width()), max(1, fit.height())))
            target.moveCenter(center)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            if not index.data(Qt.ItemDataRole.UserRole):
                painter.setOpacity(0.65)
            painter.drawPixmap(target, cover, cover.rect())
            painter.restore()
            if index.data(FOLDER_ROLE):
                icon = index.data(Qt.ItemDataRole.DecorationRole)
                painter.setBrush(QColor("#FFFFFF"))
                painter.drawRoundedRect(QRect(placeholder.left() + 4, placeholder.top() + 4, 25, 23), 4, 4)
                icon.paint(painter, placeholder.left() + 7, placeholder.top() + 6, 19, 19)

        caption = index.data(Qt.ItemDataRole.UserRole + 1)
        title_bounds = bounds.adjusted(12, bounds.height() - 43, -12, -5)
        if caption:
            title_bounds.setHeight(21)
        title = option.fontMetrics.elidedText(index.data(), Qt.TextElideMode.ElideRight, title_bounds.width())
        painter.setFont(option.font)
        painter.setPen(QColor("#1B1B1B" if index.data(Qt.ItemDataRole.UserRole) else "#6A6A6A"))
        painter.drawText(title_bounds, Qt.AlignmentFlag.AlignCenter, title)
        if caption:
            painter.setPen(QColor("#5F5F5F"))
            detail = title_bounds.translated(0, 19)
            caption = option.fontMetrics.elidedText(caption, Qt.TextElideMode.ElideRight, detail.width())
            painter.drawText(detail, Qt.AlignmentFlag.AlignCenter, caption)
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(166, 255)


def _index_task(operation, cancelled, result):
    try:
        index = comics_index.ComicsIndex(core.data_dir() / "comics.sqlite3")
        result.put((operation(index, cancelled), ""))
    except Exception as error:
        result.put(([], str(error) or type(error).__name__))


class ComicsTab(QWidget):
    def __init__(self, settings: core.Settings):
        super().__init__()
        self.setObjectName("page")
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
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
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
        self.refresh = button("Обновить все", slot=self._start_scan)
        actions.addWidget(self.refresh)
        self.folders = button("Папки", slot=self.show_sources)
        actions.addWidget(self.folders)
        layout.addWidget(self.toolbar)

        self.message = muted()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

        self.grid = QListView()
        self.grid.setAccessibleName("Папки и выпуски")
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setMovement(QListView.Movement.Static)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setLayoutMode(QListView.LayoutMode.Batched)
        self.grid.setUniformItemSizes(True)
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

        self.empty = card()
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setSpacing(12)
        empty_layout.addStretch()
        empty_layout.addWidget(bold("Добавьте папку с комиксами", 18), 0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addWidget(muted("Каталог покажет файлы CBZ из папки и её подпапок."),
                               0, Qt.AlignmentFlag.AlignHCenter)
        self.add = button("Добавить папку", primary=True, slot=self.choose_folder)
        empty_layout.addWidget(self.add, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch()
        layout.addWidget(self.empty, 1)
        self._show_folder()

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
        card = self.model.entries[index.row()]
        if not card.entry.id or card.source.id in self._disabling_sources():
            return
        menu = QMenu(self.grid)
        label = "Изменить обложку" if card.entry.is_folder else "Сведения о выпуске"
        action = menu.addAction(label)
        if menu.exec(self.grid.viewport().mapToGlobal(point)) == action:
            if card.entry.is_folder:
                self._edit_cover(card)
            else:
                self._show_issue(card)

    def _show_issue(self, card):
        self.issue_dialog = IssueDetails(self, self.metadata.store, card)
        try:
            self.issue_dialog.exec()
        finally:
            self.issue_dialog.deleteLater()
            self.issue_dialog = None

    def _metadata_changed(self, source, entry_id, title):
        snapshot = self.snapshots.get(source.id)
        if (snapshot is None or not snapshot.source.active or source.id in self._disabling_sources()
                or snapshot.source.scanned_at_ns != source.scanned_at_ns
                or snapshot.source.verification != source.verification):
            return
        if title:
            snapshot.catalog.metadata_titles[entry_id] = title
        else:
            snapshot.catalog.metadata_titles.pop(entry_id, None)
        self.model.metadata_changed(entry_id)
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
        if index.isValid():
            item = self.model.entries[index.row()]
            if item.entry.is_folder:
                self.source_id, self.folder = item.source.id, item.entry.path
                self._show_folder()

    def _go_back(self):
        self.folder = self.folder.parent
        if self.folder == comics_catalog.ROOT:
            self.source_id = None
        self._show_folder()

    def _follow_breadcrumb(self, depth: str):
        self.folder = Path(*self.folder.parts[:int(depth)])
        if self.folder == comics_catalog.ROOT:
            self.source_id = None
        self._show_folder()

    def _show_folder(self):
        snapshot = self.snapshots.get(self.source_id)
        if snapshot is not None and not snapshot.source.active:
            self.source_id, self.folder = None, comics_catalog.ROOT
            snapshot = None
        active = [item for item in self.snapshots.values() if item.source.active]
        self.empty.setVisible(not active)
        self.grid.setVisible(bool(active))
        self.back.setEnabled(snapshot is not None)
        if snapshot:
            while self.folder not in snapshot.catalog.folders and self.folder != comics_catalog.ROOT:
                self.folder = self.folder.parent
            children = snapshot.catalog.folders.get(self.folder, [])
            cards = [Card(entry, snapshot.source, catalog=snapshot.catalog) for entry in children]
            parts = list(self.folder.parts)
            if parts:
                parts[0] = f"{snapshot.source.name} · {parts[0]}"
        else:
            names = Counter(item.source.name.casefold() for item in active)
            cards = []
            for item in active:
                caption = item.source.name
                if names[caption.casefold()] > 1:
                    caption = item.source.root
                for entry in item.catalog.folders.get(comics_catalog.ROOT, []):
                    cards.append(Card(entry, item.source, caption if len(active) > 1 else "", item.catalog))
            cards.sort(key=lambda item: (comics_catalog.sort_key(item.entry), item.source.name.casefold(),
                                        item.source.root))
            parts = []
        self.covers.reset(cards, self._disabling_sources())
        self.model.replace(cards)
        self._schedule_metadata()
        self.grid.scrollToTop()

        labels = ["Каталог", *(escape(part) for part in parts)]
        links = [f'<a href="{depth}" style="color:#005FB8;">{label}</a>'
                 for depth, label in enumerate(labels[:-1])]
        self.breadcrumbs.setText(" &nbsp;›&nbsp; ".join([*links, labels[-1]]))
        self.breadcrumbs.setToolTip(f"<qt>{escape(str(Path(snapshot.source.root) / self.folder))}</qt>" if snapshot else "")
        self._update_status()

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
                message = "В этой папке пока нет файлов CBZ или вложенных папок."
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self._update_dialog()

    def _update_dialog(self):
        if self.dialog:
            scanning = set(self.scan_queue) | {source_id for source_id, job in self.jobs.items() if job[2] == "scan"}
            self.dialog.set_sources([snapshot.source for snapshot in self.snapshots.values()],
                                    (set(self.jobs) | scanning) if self.loaded else {None}, scanning, self.error)
