# SPDX-License-Identifier: GPL-3.0-only
"""Index existing HTML files in meeting folders without moving or parsing them."""

import datetime
import pathlib

from PySide6.QtCore import QThreadPool, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from knotes import catalog, failures, system, video_guide
from knotes.language import tr
from knotes.ui import style
from knotes.ui.background import run_in_background


def scan(root: pathlib.Path, meetings: list[catalog.Meeting] | None = None) -> list[tuple]:
    found = []
    for meeting in catalog.list_(root) if meetings is None else meetings:
        folder = meeting.folder
        if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
            continue
        for name in (video_guide.FILE, video_guide.COMBINED):
            path = folder / name
            try:
                if path.is_file() and not path.is_symlink():
                    found.append((path.stat().st_mtime, path, meeting.display_title, meeting.project))
            except OSError:
                continue
    return sorted(found, reverse=True)


class Library(QWidget):
    open_meeting = Signal(object)

    def __init__(self, root: pathlib.Path):
        super().__init__()
        self.root = root
        self.entries: list[tuple] = []
        self.paths: list[pathlib.Path] = []
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.setPlaceholderText(tr("Find by meeting or project"))
        self.query.textChanged.connect(self.filter)
        controls.addWidget(self.query, 1)
        self.project = QComboBox()
        self.project.currentIndexChanged.connect(self.filter)
        controls.addWidget(self.project)
        self.refresh = QPushButton(tr("Refresh"))
        self.refresh.clicked.connect(self.reload)
        controls.addWidget(self.refresh)
        layout.addLayout(controls)
        self.listing = QTreeWidget()
        self.listing.setRootIsDecorated(False)
        self.listing.setUniformRowHeights(True)
        self.listing.setObjectName("список_раздела")
        self.listing.setHeaderLabels([tr("Video guide"), tr("Project"), tr("Guide type"), tr("Modified")])
        header = self.listing.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.listing.itemDoubleClicked.connect(self._open)
        layout.addWidget(self.listing, 1)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        self.source = QPushButton(tr("Open meeting"))
        self.source.clicked.connect(self._source)
        self.view = QPushButton(tr("Open guide"))
        self.view.clicked.connect(self._open)
        actions.addStretch()
        actions.addWidget(self.source)
        actions.addWidget(self.view)
        layout.addLayout(actions)
        self.filter()

    def reload(self) -> None:
        self.refresh.setEnabled(False)
        root = self.root
        run_in_background(QThreadPool.globalInstance(), lambda: scan(root), self._loaded)

    def _loaded(self, result: object) -> None:
        self.refresh.setEnabled(True)
        if isinstance(result, Exception):
            style.ask(self, tr("Guides"), failures.text(result), warning=True)
            return
        if result == self.entries and self.project.count():
            return
        previous_path = self.paths[self.listing.indexOfTopLevelItem(self.listing.currentItem())] if self.paths else None
        self.entries = result
        previous = self.project.currentData()
        self.project.clear()
        self.project.addItem(tr("All projects"), None)
        for name in sorted({r[3] for r in self.entries}):
            self.project.addItem(name or tr(catalog.NO_PROJECT), name)
        self.project.setCurrentIndex(max(0, self.project.findData(previous)))
        self.filter()
        if previous_path in self.paths:
            self.listing.setCurrentItem(self.listing.topLevelItem(self.paths.index(previous_path)))

    def filter(self) -> None:
        self.listing.clear()
        self.paths.clear()
        query = self.query.text().casefold().strip()
        project = self.project.currentData()
        for stamp, path, title, group in self.entries:
            if project is not None and project != group:
                continue
            if query not in (title + " " + group).casefold():
                continue
            source = tr("Video series") if path.name == video_guide.COMBINED else tr("One video")
            when = datetime.datetime.fromtimestamp(stamp, datetime.UTC).astimezone().strftime("%d.%m.%Y %H:%M")
            item = QTreeWidgetItem(self.listing, [title, group or tr(catalog.NO_PROJECT), source, when])
            item.setToolTip(0, style.plain_tooltip(str(path)))
            self.paths.append(path)
        if self.paths:
            self.listing.setCurrentItem(self.listing.topLevelItem(0))
        self.view.setEnabled(bool(self.paths))
        self.source.setEnabled(bool(self.paths))
        self.hint.setText(
            ""
            if self.paths
            else tr("No matches")
            if self.entries
            else tr("Select videos in Meetings, right-click and create a video guide.")
        )

    def _selected(self) -> pathlib.Path | None:
        row = self.listing.indexOfTopLevelItem(self.listing.currentItem())
        if row >= 0:
            path = self.paths[row]
            if path.is_file() and not path.is_symlink() and path.resolve().parent.parent == self.root.resolve():
                return path
            self.reload()
            style.ask(self, tr("Guides"), tr("File not found. The list has been refreshed."), warning=True)
        return None

    def _open(self) -> None:
        if path := self._selected():
            system.open_view(path)

    def _source(self) -> None:
        if path := self._selected():
            self.open_meeting.emit(path.parent)
