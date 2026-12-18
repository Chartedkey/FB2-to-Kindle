"""The shared virtualized model and delegates for both comics catalog layouts."""

from dataclasses import dataclass
from html import escape
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QTextLayout, QTextOption
from PySide6.QtWidgets import QListView, QStyle, QStyledItemDelegate

from .. import comics_catalog, comics_index
from ..comics_catalog import Availability, ReleaseFacts
from .common import flags

COVER_ROLE = Qt.ItemDataRole.UserRole + 2
FOLDER_ROLE = Qt.ItemDataRole.UserRole + 3
DETAILS_ROLE = Qt.ItemDataRole.UserRole + 4
SECTION_ROLE = Qt.ItemDataRole.UserRole + 5
AVAILABILITY_ROLE = Qt.ItemDataRole.UserRole + 6

ACCENT = QColor("#005FB8")
INK = QColor("#1C2733")
SECONDARY = QColor("#46576A")
BORDER = QColor("#E1E5EA")
TILE_SIZE = QSize(176, 300)
LIST_HEIGHT = 84


def quantity(value, forms):
    count = value % 10
    form = 0 if count == 1 else 1 if 2 <= count <= 4 else 2
    if 11 <= value % 100 <= 14:
        form = 2
    return f"{value:,}".replace(",", " ") + " " + forms[form]


def issues_label(value):
    return quantity(value, ("выпуск", "выпуска", "выпусков"))


@dataclass(frozen=True)
class Card:
    entry: comics_catalog.Entry
    source: comics_index.Source
    caption: str = ""
    catalog: comics_catalog.Catalog | None = None

    @property
    def title(self):
        if self.entry.is_folder and self.entry.path == comics_catalog.ROOT:
            return self.source.name
        fallback = self.entry.title or Path(self.source.root).name
        if self.catalog and not self.entry.is_folder:
            return self.catalog.metadata_titles.get(self.entry.id, fallback)
        return fallback

    @property
    def summary(self):
        if self.catalog and self.entry.is_folder:
            return self.catalog.summaries.get(self.entry.path)
        return None

    @property
    def facts(self):
        if self.catalog and not self.entry.is_folder:
            return self.catalog.release_facts.get(self.entry.id, ReleaseFacts())
        return ReleaseFacts()

    @property
    def detail(self):
        if self.entry.is_folder:
            summary = self.summary
            if summary:
                languages = sorted(summary.languages)
                labels = [code.upper() for code in languages[:3]]
                if len(languages) > 3:
                    labels.append(f"+{len(languages) - 3}")
                return " · ".join((issues_label(summary.issues), *labels))
            return issues_label(0)
        facts = self.facts
        return " · ".join(value for value in (f"№ {facts.number}" if facts.number else "",
                                             facts.language.upper()) if value)

    @property
    def availability(self):
        if self.entry.availability is Availability.ABSENT:
            return "Папка отсутствует" if self.entry.is_folder else "Файл отсутствует"
        if self.source.scan_result == "unavailable":
            return "Источник недоступен"
        if not self.entry.available:
            return "Состояние не проверено"
        if self.summary and self.summary.unverified:
            return "Часть выпусков не проверена"
        return ""


class CatalogModel(QAbstractListModel):
    def __init__(self, view, covers):
        super().__init__(view)
        self.covers = covers
        self.entries = []
        self.rows_by_id = {}
        self.folder_rows = {}
        self.sections = {}
        self.folder_icon = view.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        self.issue_icon = view.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        covers.changed.connect(self.cover_changed)

    def replace(self, entries):
        self.beginResetModel()
        self.entries = entries
        self.rows_by_id = {card.entry.id: row for row, card in enumerate(entries)}
        self.folder_rows = {(card.source.id, card.entry.path): row for row, card in enumerate(entries)
                            if card.entry.is_folder}
        split = next((row for row, card in enumerate(entries) if not card.entry.is_folder), len(entries))
        self.sections = {0: "Коллекции", split + 1: "Отдельные произведения"} if 0 < split < len(entries) else {}
        self.section_split = split
        self.endResetModel()

    def card_index(self, row):
        if self.sections:
            row += 1 if row < self.section_split else 2
        return self.index(row, 0)

    def card_row(self, index):
        if not index.isValid() or index.row() in self.sections:
            return None
        row = index.row()
        return row - (1 if row <= self.section_split else 2) if self.sections else row

    def card(self, index):
        row = self.card_row(index)
        return None if row is None else self.entries[row]

    def metadata_changed(self, source_id, entry_id, parents):
        rows = [self.rows_by_id.get(entry_id)]
        rows.extend(self.folder_rows.get((source_id, path)) for path in parents)
        for row in rows:
            if row is not None:
                index = self.card_index(row)
                self.dataChanged.emit(index, index, [Qt.ItemDataRole.DisplayRole, DETAILS_ROLE,
                                                     Qt.ItemDataRole.AccessibleDescriptionRole])

    def cover_changed(self, row):
        index = self.card_index(row)
        if index.isValid():
            self.dataChanged.emit(index, index, [COVER_ROLE])

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries) + len(self.sections)

    def flags(self, index):
        if index.row() in self.sections:
            return Qt.ItemFlag.ItemIsEnabled
        return super().flags(index)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if index.row() in self.sections:
            return self.sections[index.row()] if role in (SECTION_ROLE, Qt.ItemDataRole.DisplayRole) else None
        row = self.card_row(index)
        item = self.entries[row]
        entry = item.entry
        if role == Qt.ItemDataRole.DisplayRole:
            return item.title
        if role == COVER_ROLE:
            return self.covers.pixmap(row)
        if role == FOLDER_ROLE:
            return entry.is_folder
        if role == DETAILS_ROLE:
            return item.detail
        if role == AVAILABILITY_ROLE:
            return item.availability
        if role == Qt.ItemDataRole.DecorationRole:
            return self.folder_icon if entry.is_folder else self.issue_icon
        if role == Qt.ItemDataRole.UserRole:
            return entry.available
        if role == Qt.ItemDataRole.UserRole + 1:
            return item.caption
        if role in (Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.AccessibleDescriptionRole):
            facts = item.facts
            summary = item.summary
            descriptions = [item.title, item.caption, item.detail, item.availability]
            if item.title != entry.path.name and not entry.is_folder:
                descriptions.insert(1, entry.path.name)
            if facts.language:
                descriptions.append(f"Язык по ComicInfo.xml — {facts.language}")
            if summary and summary.languages:
                descriptions.append("Языки по ComicInfo.xml — " + ", ".join(sorted(summary.languages)))
            if entry.availability is Availability.LAST_KNOWN:
                descriptions.append("Показан сохранённый каталог, состояние не проверено.")
            descriptions = list(dict.fromkeys(value for value in descriptions if value))
            if role == Qt.ItemDataRole.ToolTipRole:
                return "<qt>" + "<br>".join(escape(value) for value in descriptions) + "</qt>"
            return "\n".join(descriptions)
        return None


class CatalogView(QListView):
    def dataChanged(self, top_left, bottom_right, roles=()):
        # All card sizes are independent of their covers and metadata. Qt's
        # default handler can restart batched layout and clamp the scroll value.
        paint_only = {COVER_ROLE, DETAILS_ROLE, Qt.ItemDataRole.DisplayRole,
                      Qt.ItemDataRole.AccessibleDescriptionRole}
        if roles and set(roles) <= paint_only:
            if top_left == bottom_right:
                self.viewport().update(self.visualRect(top_left))
            else:
                self.viewport().update()
            return
        super().dataChanged(top_left, bottom_right, roles)


class CatalogCard(QStyledItemDelegate):
    def __init__(self, view, covers, metadata):
        super().__init__(view)
        self.view = view
        self.covers = covers
        self.metadata = metadata

    def sizeHint(self, option, index):
        if index.data(SECTION_ROLE):
            width = self.view.viewport().width() - 2 * self.view.spacing()
            return QSize(max(1, width), 34)
        if self.view.viewMode() == QListView.ViewMode.ListMode:
            return QSize(1, LIST_HEIGHT)
        return TILE_SIZE

    @staticmethod
    def _line(painter, rect, text, color=SECONDARY):
        painter.setPen(color)
        painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, rect.width()))

    @staticmethod
    def _title(painter, rect, text):
        font = painter.font()
        layout = QTextLayout(text, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        first = layout.createLine()
        if first.isValid():
            first.setLineWidth(rect.width())
            # Qt offsets count UTF-16 code units, including for titles with emoji.
            prefix = text.encode("utf-16-le", errors="replace")[:2 * first.textLength()].decode(
                "utf-16-le", errors="ignore")
            start = len(prefix)
            text_flags = flags(Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignTop, Qt.TextFlag.TextSingleLine)
            painter.drawText(rect, text_flags,
                             prefix.strip())
            if start < len(text):
                tail = rect.adjusted(0, QFontMetrics(font).lineSpacing(), 0, 0)
                final = QFontMetrics(font).elidedText(text[start:].strip(), Qt.TextElideMode.ElideRight, rect.width())
                painter.drawText(tail, text_flags, final)
        layout.endLayout()

    def paint(self, painter, option, index):
        heading = index.data(SECTION_ROLE)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(option.rect)
        font = QFont(option.font)
        font.setWeight(QFont.Weight.DemiBold)
        if heading:
            font.setPointSizeF(max(11, font.pointSizeF() + 1))
            painter.setFont(font)
            self._line(painter, option.rect.adjusted(4, 5, -4, 0), heading, INK)
            painter.restore()
            return

        row = index.model().card_row(index)
        self.metadata.prioritize(row)
        bounds = option.rect.adjusted(0, 0, -1, -1)
        selected = option.state & QStyle.StateFlag.State_Selected
        hovered = option.state & QStyle.StateFlag.State_MouseOver
        painter.setPen(ACCENT if selected else BORDER)
        painter.setBrush(QColor("#EAF3FC" if selected else "#F9FBFE" if hovered else "#FFFFFF"))
        painter.drawRoundedRect(bounds, 10, 10)

        is_list = self.view.viewMode() == QListView.ViewMode.ListMode
        folder = index.data(FOLDER_ROLE)
        face = QRect(0, 0, 44, 66) if is_list else QRect(0, 0, 128, 192)
        face.moveTopLeft(bounds.topLeft() + QPoint(14 if is_list else (bounds.width() - face.width()) // 2,
                                                  9 if is_list else 12))
        self._cover(painter, face, index, row, folder)
        detail = index.data(DETAILS_ROLE)
        caption = index.data(Qt.ItemDataRole.UserRole + 1)
        availability = index.data(AVAILABILITY_ROLE)
        title = index.data()
        x = bounds.left() + (80 if is_list else 14)
        width = bounds.right() - x - 12
        if is_list:
            painter.setFont(font)
            self._line(painter, QRect(x, bounds.top() + 8, width, 24), title, INK)
            painter.setFont(option.font)
            kind = "Коллекция" if folder else "Выпуск"
            facts = " · ".join(filter(None, (kind, detail)))
            self._line(painter, QRect(x, bounds.top() + 33, width, 20), facts)
            self._line(painter, QRect(x, bounds.top() + 54, width, 19),
                       " · ".join(filter(None, (availability, caption))))
        else:
            painter.setFont(font)
            painter.setPen(INK)
            self._title(painter, QRect(x, bounds.top() + 213, width, 34), title)
            painter.setFont(option.font)
            for line, text in enumerate(filter(None, (detail, caption, availability))):
                self._line(painter, QRect(x, bounds.top() + 248 + 16 * line, width, 16), text)
        painter.restore()

    def _cover(self, painter, face, index, row, folder):
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#EEF1F5"))
        painter.drawRoundedRect(face, 5, 5)
        image = index.data(COVER_ROLE)
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if image is None:
            size = 22 if face.width() < 60 else 36
            icon.paint(painter, face.center().x() - size // 2, face.center().y() - size // 2, size, size)
            self.covers.prioritize(row)
            return
        fitted = image.size().scaled(face.size(), Qt.AspectRatioMode.KeepAspectRatio)
        target = QRect(QPoint(), fitted.expandedTo(QSize(1, 1)))
        target.moveCenter(face.center())
        painter.save()
        if not index.data(Qt.ItemDataRole.UserRole):
            painter.setOpacity(0.65)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(target, image, image.rect())
        painter.restore()
        if folder:
            badge = QRect(face.left() + 4, face.top() + 4, 22, 21)
            painter.setBrush(QColor("#FFFFFF"))
            painter.drawRoundedRect(badge, 4, 4)
            icon.paint(painter, badge.adjusted(3, 2, -3, -2))
