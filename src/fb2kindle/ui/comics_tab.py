"""Вкладка локального каталога комиксов."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import QAbstractListModel, QModelIndex, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QLabel, QListView, QStyle,
                               QStyledItemDelegate, QVBoxLayout, QWidget)

from .. import comics_catalog, comics_index, core
from ..comics_catalog import Availability
from .common import bold, button, card, muted


class CatalogModel(QAbstractListModel):
    def __init__(self, view: QListView):
        super().__init__(view)
        self.entries: list[comics_catalog.Entry] = []
        self.folder_icon = view.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.issue_icon = view.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)

    def replace(self, entries: list[comics_catalog.Entry]):
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        entry = self.entries[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return entry.title
        if role == Qt.ItemDataRole.DecorationRole:
            return self.folder_icon if entry.is_folder else self.issue_icon
        if role == Qt.ItemDataRole.UserRole:
            return entry.available
        if role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.AccessibleDescriptionRole):
            if entry.availability is Availability.ABSENT:
                return f"{entry.path.name} — отсутствие подтверждено"
            if entry.availability is Availability.LAST_KNOWN:
                last = "подтверждалось наличие" if entry.last_known_present else "подтверждалось отсутствие"
                return f"{entry.path.name} — состояние не проверено. Последняя проверка: {last}."
            return entry.path.name
        return None


class CatalogCard(QStyledItemDelegate):
    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        bounds = option.rect.adjusted(0, 0, -1, -1)
        selected = option.state & QStyle.StateFlag.State_Selected
        hovered = option.state & QStyle.StateFlag.State_MouseOver
        painter.setPen(QColor("#005FB8" if selected else "#E5E5E5"))
        painter.setBrush(QColor("#EEF5FC" if selected or hovered else "#FFFFFF"))
        painter.drawRoundedRect(bounds, 10, 10)

        placeholder = bounds.adjusted(12, 12, -12, -44)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#F1F2F4"))
        painter.drawRoundedRect(placeholder, 6, 6)
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        size = 40
        center = placeholder.center()
        icon.paint(painter, center.x() - size // 2, center.y() - size // 2, size, size)

        title_bounds = bounds.adjusted(12, bounds.height() - 39, -12, -5)
        title = option.fontMetrics.elidedText(index.data(), Qt.TextElideMode.ElideRight, title_bounds.width())
        painter.setFont(option.font)
        painter.setPen(QColor("#1B1B1B" if index.data(Qt.ItemDataRole.UserRole) else "#6A6A6A"))
        painter.drawText(title_bounds, Qt.AlignmentFlag.AlignCenter, title)
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(166, 157)


@dataclass(frozen=True)
class IndexResponse:
    snapshot: comics_index.Snapshot | None = None
    error: str = ""


def _index_task(legacy_root: str, folder: str | None, source: comics_index.Source | None,
                cancelled: Event, result: SimpleQueue):
    try:
        index = comics_index.ComicsIndex(core.data_dir() / "comics.sqlite3")
        if source is None:
            snapshot = index.select(legacy_root, folder, cancelled)
        else:
            generation = index.start_scan(source, cancelled)
            if generation is not None:
                try:
                    catalog = comics_catalog.scan(Path(source.root), cancelled)
                except (OSError, ValueError):
                    catalog = comics_catalog.Catalog(inaccessible={comics_catalog.ROOT})
                index.finish_scan(source, generation, catalog, cancelled)
            snapshot = index.read()
        result.put(IndexResponse(snapshot))
    except Exception as error:
        result.put(IndexResponse(error=str(error) or type(error).__name__))


class ComicsTab(QWidget):
    def __init__(self, settings: core.Settings):
        super().__init__()
        self.setObjectName("page")
        self.settings = settings
        self.folder = comics_catalog.ROOT
        self.catalog: comics_catalog.Catalog | None = None
        self.source: comics_index.Source | None = None
        self.loaded = False
        self.error = ""
        self.scanning = False
        self.result: SimpleQueue | None = None
        self.cancelled = Event()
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
        self.refresh = button("Обновить", slot=self._start_scan)
        actions.addWidget(self.refresh)
        actions.addWidget(button("Сменить папку", slot=self.choose_folder))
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
        self.model = CatalogModel(self.grid)
        self.grid.setModel(self.model)
        self.grid.setItemDelegate(CatalogCard(self.grid))
        self.grid.clicked.connect(self._open)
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
        if not self.loaded and self.result is None:
            self._request()

    def choose_folder(self):
        # A saved network path may be unavailable, so start the chooser at its default location.
        folder = QFileDialog.getExistingDirectory(self, "Папка с комиксами")
        if folder:
            self._request(folder=folder)

    def _start_scan(self):
        self._request(source=self.source)

    def _request(self, *, folder=None, source=None):
        self.cancelled.set()
        self.cancelled = Event()
        self.result = SimpleQueue()
        self.scanning = source is not None
        self.error = ""
        self._show_folder()
        try:
            Thread(target=_index_task, args=(self.settings.comics_root, folder, source, self.cancelled,
                                             self.result), daemon=True).start()
        except RuntimeError as error:
            self.result.put(IndexResponse(error=str(error)))
        self.poll.start()

    def _receive(self):
        if self.result is None:
            return
        try:
            response = self.result.get_nowait()
        except Empty:
            return
        self.result = None
        self.poll.stop()
        self.error = response.error
        if response.snapshot is not None:
            snapshot = response.snapshot
            if (self.source and self.source.id) != (snapshot.source and snapshot.source.id):
                self.folder = comics_catalog.ROOT
            self.source, self.catalog = snapshot.source, snapshot.catalog
            self.loaded = True
            if self.source and self.settings.comics_root != self.source.root:
                self.settings.comics_root = self.source.root
                self.settings.save()
            while self.folder != comics_catalog.ROOT and self.folder not in self.catalog.folders:
                self.folder = self.folder.parent
            if self.source and self.source.scan_result == "never" and not self.scanning:
                self._start_scan()
                return
        self._show_folder()

    def shutdown(self):
        self.cancelled.set()
        self.poll.stop()
        self.result = None

    def _open(self, index):
        if index.isValid():
            entry = self.model.entries[index.row()]
            if entry.is_folder:
                self.folder = entry.path
                self._show_folder()

    def _go_back(self):
        self.folder = self.folder.parent
        self._show_folder()

    def _follow_breadcrumb(self, depth: str):
        self.folder = Path(*self.folder.parts[:int(depth)])
        self._show_folder()

    def _show_folder(self):
        root = self.source.root if self.source else self.settings.comics_root
        connected = bool(root)
        self.empty.setVisible(not connected)
        self.toolbar.setVisible(connected)
        self.refresh.setEnabled(self.result is None)
        self.back.setEnabled(self.folder != comics_catalog.ROOT)
        children = self.catalog.folders.get(self.folder, []) if self.catalog else []
        self.model.replace(children)
        self.grid.setVisible(connected)
        self.grid.scrollToTop()

        root_name = Path(root).name or root
        labels = [escape(root_name), *(escape(part) for part in self.folder.parts)]
        links = [f'<a href="{depth}" style="color:#005FB8;">{label}</a>'
                 for depth, label in enumerate(labels[:-1])]
        self.breadcrumbs.setText(" &nbsp;›&nbsp; ".join([*links, labels[-1]]))
        self.breadcrumbs.setToolTip(escape(str(Path(root) / self.folder)))

        message = ""
        if self.error:
            message = "Индекс комиксов недоступен. " + self.error
        elif self.result is not None:
            message = "Сканирование папки…" if self.scanning else "Загрузка каталога…"
        elif self.catalog and connected:
            errors = self.catalog.inaccessible
            unavailable_folder = any(entry.path == self.folder and not entry.available
                                     for entry in self.catalog.folders.get(self.folder.parent, []))
            if self.source and self.source.scan_result == "unavailable":
                message = "Папка недоступна. Показан сохранённый каталог."
            elif self.folder in errors or unavailable_folder:
                message = "Папка проверена не полностью. Для непроверенных записей сохранено последнее состояние."
            elif errors:
                message = "Некоторые файлы или папки недоступны. Показан сохранённый каталог."
            elif children and any(not entry.available for entry in children):
                message = "Некоторые записи отсутствуют или их состояние не проверено."
            elif not children:
                message = "В этой папке пока нет файлов CBZ или вложенных папок."
        self.message.setText(message)
        self.message.setVisible(bool(message))
