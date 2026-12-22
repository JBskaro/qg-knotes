# SPDX-License-Identifier: GPL-3.0-only
"""Search across projects, including items outside the current view."""

import dataclasses
import pathlib

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from knotes import catalog, notebook, tasks, video_guide
from knotes.language import tr
from knotes.ui import style
from knotes.ui.background import run_in_background
from knotes.ui.guide_library import scan


@dataclasses.dataclass(frozen=True)
class Target:
    kind: str
    key: str
    title: str
    group: str = ""

    @property
    def token(self) -> str:
        return f"{self.kind}:{self.key}"


def targets(root: pathlib.Path, projects: list[str], recent: list[str]) -> list[Target]:
    meetings = catalog.list_(root)
    result = [
        Target("meeting", m.folder.name, m.display_title, m.project)
        for m in meetings
        if m.folder.is_dir() and not m.folder.is_symlink() and not m.folder.is_junction()
    ]
    for note in notebook.list_(root):
        if not note.archived:
            title = note.title or note.text.strip().split("\n", 1)[0][:80] or tr("Untitled note")
            result.append(Target("note", note.id, title, note.project))
    result.extend(
        Target("task", task.key, task.text, task.project)
        for task in tasks.tasks(root, None, meetings)
        if not task.archive
    )
    result.extend(Target("project", name, name) for name in catalog.projects(meetings, projects))
    for _, path, title, project in scan(root, meetings):
        kind = "series" if path.name == video_guide.COMBINED else "guide"
        result.append(Target(kind, path.parent.name, title, project))
    rank = {key: i for i, key in enumerate(recent)}
    return sorted(result, key=lambda row: rank.get(row.token, len(recent)))


class QuickOpen(QDialog):
    chosen = Signal(object, bool)

    def __init__(self, parent: QWidget, root: pathlib.Path, projects: list[str], recent: list[str]):
        super().__init__(parent)
        self.setWindowTitle(tr("Quick open"))
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(660, 440)
        self.setObjectName("основа")
        self.setStyleSheet(style.window_style())
        self.query = QLineEdit()
        self.query.setPlaceholderText(tr("Find a meeting, note, task, project or guide"))
        self.query.setClearButtonEnabled(True)
        self.listing = QTreeWidget()
        self.listing.setObjectName("список_раздела")
        self.listing.setRootIsDecorated(False)
        self.listing.setUniformRowHeights(True)
        self.listing.setColumnCount(3)
        self.listing.setHeaderHidden(True)
        self.listing.setColumnWidth(0, 115)
        self.listing.setColumnWidth(1, 352)
        self.hint = QLabel(tr("Searching…"))
        self.hint.setObjectName("второй_текст")
        self.side = QPushButton(tr("Open beside"))
        self.side.setAutoDefault(False)
        self.side.setEnabled(False)
        self.side.setToolTip("Ctrl+Enter")
        self.side.clicked.connect(lambda: self._choose(True))
        layout = QVBoxLayout(self)
        layout.addWidget(self.query)
        layout.addWidget(self.listing)
        bottom = QHBoxLayout()
        bottom.addWidget(self.hint, 1)
        bottom.addWidget(self.side)
        layout.addLayout(bottom)
        self._data = []
        self._labels = dict(
            meeting=tr("Meeting"),
            note=tr("Note"),
            task=tr("Task"),
            project=tr("Project"),
            guide=tr("Video guide"),
            series=tr("Video series"),
        )
        self.query.textChanged.connect(self._filter)
        self.listing.currentItemChanged.connect(self._selection)
        self.listing.itemDoubleClicked.connect(lambda: self._choose(False))
        for key in ("Return", "Enter"):
            QShortcut(QKeySequence(key), self, lambda: self._choose(False))
            QShortcut(QKeySequence("Ctrl+" + key), self, lambda: self._choose(True))
        for key, step in (("Down", 1), ("Up", -1)):
            QShortcut(QKeySequence(key), self, lambda n=step: self._move(n))
        run_in_background(QThreadPool.globalInstance(), lambda: targets(root, projects, recent), self._loaded)

    def _loaded(self, result: object) -> None:
        if isinstance(result, Exception):
            self.hint.setText(tr("Could not read the list"))
            return
        self._data = [
            (item, catalog.for_search(f"{item.title} {item.group} {self._labels[item.kind]}")) for item in result
        ]
        self._filter()

    def _filter(self) -> None:
        words = catalog.for_search(self.query.text()).split()
        self.listing.clear()
        for row, text in self._data:
            if all(word in text for word in words):
                item = QTreeWidgetItem(self.listing, [self._labels[row.kind], row.title, row.group])
                item.setData(0, Qt.ItemDataRole.UserRole, row)
                if self.listing.topLevelItemCount() >= 60:
                    break
        self.listing.setCurrentItem(self.listing.topLevelItem(0))
        self.hint.setText(
            tr("Enter to open · Ctrl+Enter to open beside") if self.listing.currentItem() else tr("No matches")
        )

    def _move(self, step: int) -> None:
        index = self.listing.indexOfTopLevelItem(self.listing.currentItem()) + step
        if 0 <= index < self.listing.topLevelItemCount():
            self.listing.setCurrentItem(self.listing.topLevelItem(index))

    def _current(self):
        item = self.listing.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    def _selection(self) -> None:
        row = self._current()
        self.side.setEnabled(bool(row and row.kind in ("note", "meeting")))

    def _choose(self, beside: bool) -> None:
        row = self._current()
        if row and (not beside or self.side.isEnabled()):
            self.accept()
            self.chosen.emit(row, beside)
