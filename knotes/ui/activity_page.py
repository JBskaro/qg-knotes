# SPDX-License-Identifier: GPL-3.0-only
"""Processing queue and recent outcomes, shared by every project."""

import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from knotes import activity
from knotes.language import tr
from knotes.ui import style


class ActivityPage(QWidget):
    retry = Signal(object)
    open_result = Signal(object)

    def __init__(self, history: activity.Activity):
        super().__init__()
        self.history = history
        self.rows: list[activity.Item] = []
        layout = QVBoxLayout(self)
        self.caption = QLabel()
        layout.addWidget(self.caption)
        self.listing = QTreeWidget()
        self.listing.setRootIsDecorated(False)
        self.listing.setUniformRowHeights(True)
        self.listing.setObjectName("список_раздела")
        self.listing.setHeaderLabels([tr("Operation"), tr("Meeting or model"), tr("Status"), tr("Time")])
        header = self.listing.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.listing.currentItemChanged.connect(self._selection)
        self.listing.itemDoubleClicked.connect(self._open)
        layout.addWidget(self.listing, 1)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.message)
        bottom = QHBoxLayout()
        self.clear = QPushButton(tr("Clear history"))
        self.clear.clicked.connect(self._clear)
        bottom.addWidget(self.clear)
        bottom.addStretch()
        self.action = QPushButton()
        self.action.clicked.connect(self._act)
        bottom.addWidget(self.action)
        layout.addLayout(bottom)
        self.timer = QTimer(self, interval=250, singleShot=True)
        self.timer.timeout.connect(self.refresh)
        history.changed.connect(self._schedule)
        self.refresh()

    def _schedule(self) -> None:
        if self.isVisible() and not self.timer.isActive():
            self.timer.start()

    def current(self) -> activity.Item | None:
        index = self.listing.indexOfTopLevelItem(self.listing.currentItem())
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def _status(self, item: activity.Item) -> str:
        if item.state in activity.ACTIVE:
            stop = self.history.stops.get(item.key)
            if stop and stop.is_set():
                return tr("Stopping…")
            progress = self.history.progress.get(item.key)
            if progress and progress.total and progress.done_count:
                return f"{100 * progress.done_count / progress.total:.0f}%  {progress.remaining()}".strip()
        return tr(activity.STATES[item.state])

    def refresh(self) -> None:
        previous = self.current()
        self.rows = list(self.history.items)
        active = sum(row.state in activity.ACTIVE for row in self.rows)
        self.clear.setEnabled(len(self.rows) > active)
        self.caption.setText(
            self.history.problem
            or (
                tr("In progress and queued: {count}", count=active)
                if self.rows
                else tr("Transcripts, minutes, guides and downloads will appear here.")
            )
        )
        selected = 0
        for index, row in enumerate(self.rows):
            if previous is row:
                selected = index
            item = self.listing.topLevelItem(index) or QTreeWidgetItem(self.listing)
            stamp = datetime.datetime.fromtimestamp(row.created, datetime.UTC).astimezone()
            values = [tr(activity.LABELS[row.kind]), row.title, self._status(row), stamp.strftime("%d.%m %H:%M")]
            for column, value in enumerate(values):
                item.setText(column, value)
            item.setToolTip(1, style.plain_tooltip(row.title))
        while self.listing.topLevelItemCount() > len(self.rows):
            self.listing.takeTopLevelItem(len(self.rows))
        if self.rows:
            self.listing.setCurrentItem(self.listing.topLevelItem(selected))
        self._selection()

    def _selection(self) -> None:
        row = self.current()
        self.action.hide()
        self.message.clear()
        if row is None:
            return
        self.message.setText(row.detail)
        if row.kind == activity.ERROR:
            return
        if row.state in activity.ACTIVE:
            stop = self.history.stops.get(row.key)
            if not stop or stop.is_set():
                return
            label = tr("Cancel")
        elif row.state in activity.RETRY:
            label = tr("Resume") if row.state == "paused" else tr("Retry")
        else:
            label = tr("Open")
        self.action.setText(label)
        self.action.show()

    def _open(self) -> None:
        if (row := self.current()) and row.state == "done":
            self.open_result.emit(row)

    def _act(self) -> None:
        if not (row := self.current()):
            return
        if row.state in activity.RETRY:
            self.retry.emit(row)
        elif row.state == "done":
            self._open()
        elif (stop := self.history.stops.get(row.key)) and style.confirm(
            self, tr("Cancel processing?"), tr("A request already sent may still be charged."), tr("Cancel processing")
        ):
            stop.set()
            self.refresh()

    def _clear(self) -> None:
        if style.confirm(
            self, tr("Clear history"), tr("Remove past jobs and resume details? Saved files stay."), tr("Clear")
        ):
            self.history.clear()
            self.refresh()
