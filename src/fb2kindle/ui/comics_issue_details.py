"""Read-only, plain-text view of embedded metadata and file details."""

from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QLabel, QScrollArea,
                               QVBoxLayout, QWidget)

from ..comics_metadata import LABELS
from .common import bold


def _plain(text):
    label = QLabel(str(text))
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


class IssueDetails(QDialog):
    def __init__(self, parent, store, card):
        super().__init__(parent)
        self.setWindowTitle("Сведения о выпуске")
        self.resize(690, 540)
        self.store = store
        self.card = card
        self.results = SimpleQueue()
        self.pending = False
        self.reload = False
        self.poll = QTimer(self, interval=35)
        self.poll.timeout.connect(self._receive)

        layout = QVBoxLayout(self)
        self.title = bold(card.title, 16)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setWordWrap(True)
        layout.addWidget(self.title)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        layout.addWidget(self.scroll, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("Закрыть")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.render(None)
        self.read()

    def read(self):
        if self.pending:
            self.reload = True
            return
        self.pending = True
        self.poll.start()

        def run():
            try:
                record = self.store.details(self.card.entry.id)
            except Exception:
                record = None
            self.results.put(record)

        try:
            Thread(target=run, daemon=True).start()
        except RuntimeError:
            self.results.put(None)

    def _receive(self):
        try:
            record = self.results.get_nowait()
        except Empty:
            return
        self.poll.stop()
        self.pending = False
        self.render(record)
        if self.reload:
            self.reload = False
            self.read()

    def render(self, record):
        self.title.setText(self.card.title)
        content = QWidget()
        form = QFormLayout(content)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        entry = self.card.entry
        form.addRow(bold("Файл"))
        form.addRow("Имя", _plain(entry.path.name or self.card.title))
        form.addRow("Путь", _plain(Path(self.card.source.root) / entry.path))
        form.addRow("Формат", _plain("Папка страниц" if entry.format == "pages" else entry.format.upper()))
        if entry.size is not None:
            form.addRow("Размер", _plain(f"{entry.size:,}".replace(",", " ") + " байт"))
        if not entry.available:
            form.addRow("Доступность", _plain("Показаны сохранённые сведения о файле"))
        values = []
        if record:
            for field, label in LABELS.items():
                value = record.fields.get(field)
                if field == "LanguageISO" and value:
                    if value["status"] == "unknown":
                        continue
                    if value["status"] == "declared":
                        code, raw = value["code"], value["raw"]
                        value = code if code == raw else f"{code} ({raw})"
                    else:
                        value = value["raw"] + " (код не распознан однозначно)"
                if value is not None:
                    values.append((label, value))
            if record.fields.get("reading_direction") == "rtl":
                values.append(("Заявленное направление", "Справа налево"))
        if values:
            form.addRow(bold("Из ComicInfo.xml" if record.current else "Последние сохранённые сведения"))
            if record.member:
                form.addRow("Источник", _plain(record.member))
            if not record.current:
                form.addRow(_plain("Эти поля не подтверждены для текущего состояния архива."))
            for label, value in values:
                form.addRow(label, _plain(value))
        self.scroll.setWidget(content)
