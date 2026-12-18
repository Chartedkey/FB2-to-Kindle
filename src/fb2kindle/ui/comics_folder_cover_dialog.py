"""Preview and save a manual cover for one indexed folder."""

from itertools import islice
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QMessageBox, QVBoxLayout)

from ..comics_covers import Request
from ..comics_folder_covers import indexed_issues, user_image
from .common import bold, button

PAGE_SIZE = 24


class FolderCoverDialog(QDialog):
    def __init__(self, parent, loader, card):
        super().__init__(parent)
        self.setWindowTitle("Изменить обложку")
        self.resize(690, 480)
        self.loader = loader
        self.card = card
        self.issues = indexed_issues(card.catalog, card.entry.path)
        self.pages = []
        self.page = -1
        self.next_issue = next(self.issues, None)
        self.image = QImage()
        self.automatic = False
        self.cancelled = Event()
        self.results = SimpleQueue()
        self.pending = False
        self.operation = None
        self.timer = QTimer(self, interval=35)
        self.timer.timeout.connect(self._poll)
        self.finished.connect(self._stop)

        layout = QVBoxLayout(self)
        heading = bold(card.title, 16)
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        layout.addWidget(heading)
        body = QHBoxLayout()
        listing = QVBoxLayout()
        listing.addWidget(QLabel("Обложка выпуска"))
        self.list = QListWidget()
        self.list.setStyleSheet("QListWidget::item:selected { background: #E1EDF9; color: #172B3E; }")
        self.list.currentRowChanged.connect(self._select_issue)
        listing.addWidget(self.list, 1)
        paging = QHBoxLayout()
        self.back = button("Назад", slot=lambda: self._show_page(self.page - 1))
        self.forward = button("Далее", slot=lambda: self._show_page(self.page + 1))
        self.page_number = QLabel()
        paging.addWidget(self.back)
        paging.addWidget(self.page_number, 1, Qt.AlignmentFlag.AlignCenter)
        paging.addWidget(self.forward)
        listing.addLayout(paging)
        body.addLayout(listing, 1)

        self.preview = QLabel("Выберите выпуск или изображение")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setFixedSize(220, 312)
        self.preview.setStyleSheet("background: #F1F2F4; color: #333; border-radius: 6px; padding: 8px;")
        body.addWidget(self.preview)
        layout.addLayout(body, 1)

        actions = QHBoxLayout()
        actions.addWidget(button("Загрузить изображение…", slot=self._choose_file))
        actions.addWidget(button("Вернуть автоматическую обложку", slot=self._automatic))
        actions.addStretch()
        layout.addLayout(actions)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                        QDialogButtonBox.StandardButton.Cancel)
        self.save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save.setText("Сохранить")
        self.save.setEnabled(False)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._show_page(0)

    def _show_page(self, page):
        if page < 0:
            return
        if page == len(self.pages):
            batch = [] if self.next_issue is None else [self.next_issue, *islice(self.issues, PAGE_SIZE - 1)]
            self.pages.append(batch)
            self.next_issue = next(self.issues, None) if batch else None
        self.page = page
        self.list.clear()
        self.cancelled.set()
        self.operation = None
        self.automatic = False
        self.image = QImage()
        self.save.setEnabled(False)
        self.preview.setText("Выберите выпуск или изображение")
        for issue in self.pages[page]:
            relative = issue.path.relative_to(self.card.entry.path)
            label = relative.with_suffix("").as_posix() if relative.name else Path(self.card.source.root).name
            item = QListWidgetItem(label)
            item.setToolTip(item.text())
            self.list.addItem(item)
        self.page_number.setText(str(page + 1) if self.pages[page] else "Нет выпусков")
        self.back.setEnabled(page > 0)
        self.forward.setEnabled(page + 1 < len(self.pages) or self.next_issue is not None)

    def _select_issue(self, row):
        if row >= 0:
            request = Request(self.card.source, self.pages[self.page][row])
            retry_since = self.loader.retry_dates.get(request.source.id, 0)
            self._schedule(lambda cancelled: self.loader.cache.load(request, cancelled, retry_since).image)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Выбрать обложку", "",
                                             "Изображения (*.jpg *.jpeg *.png *.webp)")
        if path:
            self.list.setCurrentRow(-1)
            self._schedule(lambda _: user_image(Path(path)))

    def _automatic(self):
        self.list.setCurrentRow(-1)
        self.cancelled.set()
        self.operation = None
        self.automatic = True
        self.image = QImage()
        self.preview.setText("Будет использована автоматическая обложка")
        self.save.setEnabled(True)

    def _schedule(self, operation):
        self.cancelled.set()
        self.cancelled = Event()
        self.automatic = False
        self.image = QImage()
        self.save.setEnabled(False)
        self.preview.setText("Загрузка обложки…")
        self.operation = operation
        self.timer.start()
        self._poll()

    def _poll(self):
        if self.pending:
            try:
                cancelled, image = self.results.get_nowait()
            except Empty:
                return
            self.pending = False
            if not cancelled.is_set():
                self.image = image
                self.save.setEnabled(not image.isNull())
                if image.isNull():
                    self.preview.setText("Обложка недоступна")
                else:
                    pixmap = QPixmap.fromImage(image)
                    self.preview.setPixmap(pixmap.scaled(200, 290, Qt.AspectRatioMode.KeepAspectRatio,
                                                         Qt.TransformationMode.SmoothTransformation))
        if self.operation is None:
            self.timer.stop()
            return
        operation, cancelled = self.operation, self.cancelled

        def work():
            try:
                image = operation(cancelled) if not cancelled.is_set() else QImage()
            except Exception:
                image = QImage()
            self.results.put((cancelled, image))

        if self.loader.start_preview(work):
            self.pending = True
            self.operation = None

    def _stop(self):
        self.cancelled.set()
        self.operation = None
        self.timer.stop()

    def accept(self):
        try:
            if self.automatic:
                self.loader.user_covers.remove(self.card.entry.id)
            elif not self.image.isNull():
                self.loader.user_covers.save(self.card.entry.id, self.image)
            else:
                return
        except (OSError, ValueError):
            QMessageBox.warning(self, "Обложка папки", "Не удалось изменить обложку папки.")
            return
        super().accept()
