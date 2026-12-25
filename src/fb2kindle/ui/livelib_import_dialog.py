"""Предпросмотр импорта книг из публичной полки LiveLib."""
from threading import Event, Thread

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHeaderView, QHBoxLayout, QLineEdit, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout,
)

from .. import editorial, livelib_import, reading
from .common import button, ui_call
from .reading_dialogs import plain, setup_dialog


class LiveLibImportDialog(QDialog):
    def __init__(self, store: reading.ReadingStore, parent=None):
        super().__init__(parent)
        setup_dialog(self, "Импорт из LiveLib")
        self.resize(780, 500)
        self.store = store
        self.books = []
        self.plan = []
        self.import_counts = (0, 0)
        self.cancel = Event()
        layout = QVBoxLayout(self)
        layout.addWidget(plain("Скопируйте ссылку на публичную полку «Прочитано» в LiveLib."))
        row = QHBoxLayout()
        self.link = QLineEdit()
        self.link.setAccessibleName("Ссылка на полку LiveLib")
        self.link.setPlaceholderText("https://www.livelib.ru/users/…/books/read")
        row.addWidget(self.link, 1)
        self.load_button = button("Загрузить список", slot=self.load)
        self.load_button.setAutoDefault(False)
        row.addWidget(self.load_button)
        layout.addLayout(row)
        self.message = plain("")
        layout.addWidget(self.message)
        self.preview = QTreeWidget()
        self.preview.setRootIsDecorated(False)
        self.preview.setHeaderLabels(["Название", "Автор", "При импорте"])
        header = self.preview.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.preview.setColumnWidth(1, 180)
        self.preview.setColumnWidth(2, 175)
        layout.addWidget(self.preview, 1)
        buttons = QDialogButtonBox()
        self.import_button = buttons.addButton("Импортировать", QDialogButtonBox.ButtonRole.AcceptRole)
        self.import_button.setProperty("primary", True)
        self.import_button.setAutoDefault(False)
        self.import_button.setEnabled(False)
        buttons.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        self.import_button.clicked.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.link.textChanged.connect(self.clear_preview)
        self.link.returnPressed.connect(self.load)
        self.clear_preview()

    def clear_preview(self):
        self.books = []
        self.plan = []
        self.preview.clear()
        self.import_button.setEnabled(False)
        self.load_button.setEnabled(bool(self.link.text().strip()) and self.link.isEnabled())
        self.message.clear()

    def load(self):
        if not self.load_button.isEnabled():
            return
        self.clear_preview()
        try:
            link = livelib_import.shelf_url(self.link.text())
        except editorial.SourceError as error:
            self.message.setText(str(error))
            return
        self.link.setEnabled(False)
        self.load_button.setEnabled(False)
        self.message.setText("Загружаем список LiveLib…")
        cancel = self.cancel

        def post(callback, *args):
            def deliver():
                if not cancel.is_set():
                    callback(*args)

            if not cancel.is_set():
                ui_call(deliver)

        def work():
            try:
                books = livelib_import.load(link, cancel, lambda n, total: post(self.progress, n, total))
            except editorial.SourceError as error:
                post(self.loaded, [], str(error))
            except Exception:
                post(self.loaded, [], "Не удалось загрузить список LiveLib.")
            else:
                post(self.loaded, books)

        Thread(target=work, daemon=True, name="LiveLib-reading-import").start()

    def progress(self, count, total):
        self.message.setText(f"Загружено книг: {count} из {total}…")

    def loaded(self, books, error=""):
        self.clear_preview()
        self.link.setEnabled(True)
        self.load_button.setEnabled(True)
        if error:
            self.message.setText(error)
            return
        try:
            plan = reading.plan_livelib_import(books, self.store.all())
        except Exception:
            self.message.setText("Не удалось прочитать локальную историю.")
            return
        labels = {"new": "Добавить", "update": "Отметить прочитанной", "already": "Уже прочитана",
                  "conflict": "Неоднозначное совпадение", "duplicate": "Повтор в списке"}
        self.preview.addTopLevelItems([
            QTreeWidgetItem([entry.title, entry.author, labels[action]]) for entry, action in plan
        ])
        self.books = books
        self.plan = plan
        additions = sum(action == "new" for _, action in plan)
        updates = sum(action == "update" for _, action in plan)
        self.import_button.setEnabled(additions + updates > 0)
        if not books:
            self.message.setText("На полке нет прочитанных книг.")
        elif not (additions or updates):
            self.message.setText("В списке нет книг, которые можно добавить или отметить прочитанными.")
        else:
            self.message.setText(f"Добавить: {additions}. Отметить прочитанными: {updates}. "
                                 "Дата и личная оценка из LiveLib не переносятся.")

    def accept(self):
        if not self.import_button.isEnabled():
            return
        try:
            self.import_counts = self.store.import_livelib(self.books, self.plan)
        except reading.ImportPreviewChanged as error:
            self.loaded(self.books)
            self.message.setText(str(error))
            return
        except Exception:
            self.message.setText("Не удалось сохранить импорт LiveLib. Попробуйте ещё раз.")
            return
        super().accept()

    def done(self, result):
        self.cancel.set()
        super().done(result)
