"""Management dialog for the folders that make up the comics collection."""

from __future__ import annotations

from PySide6.QtCore import QDateTime, Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QHBoxLayout, QHeaderView, QLineEdit, QMessageBox, QTableWidget,
                               QTableWidgetItem, QVBoxLayout)

from ..comics_index import SOURCE_TYPES, Source
from .common import button, muted


def source_status(source: Source) -> str:
    if source.verification == "mismatch":
        return "Обнаружен другой носитель"
    if source.verification == "confirmation":
        return "Нужно подтвердить носитель"
    if source.verification == "offline" or source.scan_result == "unavailable" and source.verification == "verified":
        return "Недоступен"
    if source.verification == "unverified":
        return "Носитель не подтверждён"
    return {"never": "Не сканировался", "complete": "Доступен", "partial": "Частично доступен"}[source.scan_result]


class SourcesDialog(QDialog):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.setWindowTitle("Папки коллекции")
        self.resize(1060, 420)
        self.sources: list[Source] = []
        self.pending = set()
        self.scanning = set()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        self.table = QTableWidget(0, 6)
        self.table.setStyleSheet("""
            QTableWidget { background: #FFFFFF; border: 1px solid #E1E5EA; gridline-color: #E5E5E5;
                           selection-background-color: #E3EFFB; selection-color: #1B1B1B; }
        """)
        self.table.setHorizontalHeaderLabels(("Название", "Путь", "Тип", "Выпусков", "Состояние", "Последняя проверка"))
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._actions)
        layout.addWidget(self.table)
        self.message = muted()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

        actions = QHBoxLayout()
        self.add = button("Добавить папку", primary=True, slot=tab.choose_folder)
        self.edit = button("Изменить…", slot=self._edit)
        self.toggle = button("Отключить", slot=self._toggle)
        self.confirm = button("Подтвердить носитель…", slot=self._confirm)
        self.refresh = button("Обновить папку", slot=self._refresh)
        self.refresh_all = button("Обновить все", slot=tab._start_scan)
        for action in (self.add, self.edit, self.toggle, self.confirm, self.refresh, self.refresh_all):
            actions.addWidget(action)
        actions.addStretch()
        actions.addWidget(button("Закрыть", slot=self.close))
        layout.addLayout(actions)

    def set_sources(self, sources, pending, scanning, message):
        selected = self._selected()
        self.sources = list(sources)
        self.pending = pending
        self.scanning = scanning
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.sources))
        row_to_select = 0
        for row, source in enumerate(self.sources):
            if selected and selected.id == source.id:
                row_to_select = row
            status = "Выполняется…" if source.id in pending else source_status(source)
            if not source.active:
                status = f"Отключён · {status}"
            timestamp = (QDateTime.fromMSecsSinceEpoch(source.scanned_at_ns // 1_000_000)
                         .toString("dd.MM.yyyy HH:mm") if source.scanned_at_ns else "—")
            values = (source.name, source.root, SOURCE_TYPES[source.kind], str(source.file_count), status, timestamp)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(row, column, item)
        if self.sources:
            self.table.selectRow(row_to_select)
        self.table.blockSignals(False)
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self._actions()

    def _selected(self) -> Source | None:
        row = self.table.currentRow()
        return self.sources[row] if 0 <= row < len(self.sources) else None

    def _actions(self):
        source = self._selected()
        checking = bool(source and source.id in self.pending)
        self.add.setEnabled(None not in self.pending)
        self.edit.setEnabled(bool(source and not checking))
        self.toggle.setEnabled(bool(source and (source.active or source.identity_key) and
                                    (not checking or source.id in self.scanning)))
        self.toggle.setText("Включить" if source and not source.active else "Отключить")
        self.confirm.setVisible(bool(source and not source.identity_key))
        self.confirm.setEnabled(not checking)
        self.refresh.setEnabled(bool(source and source.active and not checking))
        self.refresh_all.setEnabled(any(source.active and source.id not in self.pending for source in self.sources))

    def _edit(self):
        source = self._selected()
        if source is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Свойства папки")
        form = QFormLayout(dialog)
        name = QLineEdit(source.name)
        kind = QComboBox()
        for value, label in SOURCE_TYPES.items():
            kind.addItem(label, value)
        kind.setCurrentIndex(kind.findData(source.kind))
        form.addRow("Название", name)
        form.addRow("Тип", kind)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(bool(name.text().strip()))
        name.textChanged.connect(lambda value: buttons.button(QDialogButtonBox.StandardButton.Save)
                                 .setEnabled(bool(value.strip())))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.tab.edit_source(source.id, name.text(), kind.currentData())

    def _toggle(self):
        source = self._selected()
        if source:
            self.tab.set_source_active(source.id, not source.active)

    def _refresh(self):
        source = self._selected()
        if source:
            self.tab.refresh_source(source.id)

    def _confirm(self):
        source = self._selected()
        if source and QMessageBox.question(
            self, "Подтвердить носитель",
            "Убедитесь, что подключена прежняя коллекция. Сохранённые записи будут связаны с текущей папкой.",
        ) == QMessageBox.StandardButton.Yes:
            self.tab.confirm_source(source.id)
