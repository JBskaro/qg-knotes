# SPDX-License-Identifier: GPL-3.0-only
"""A small queue indicator and its anchored list. The history is available even when idle."""

from PySide6.QtGui import QResizeEvent
from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget

from knotes import activity
from knotes.language import tr
from knotes.ui import style
from knotes.ui.activity_page import ActivityPage
from knotes.ui.taskbar_progress import Taskbar


class ActivityButton(QPushButton):
    retry = Signal(object)
    open_result = Signal(object)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("очередь")
        self.setAccessibleName(tr("Processing"))
        self.setMinimumSize(44, 32)
        self.history = None
        self._taskbar = Taskbar()
        self.popup = None
        self.bar = QProgressBar(self)
        self.bar.setTextVisible(False)
        self.bar.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.bar.hide()
        self._timer = QTimer(self, interval=150, singleShot=True)
        self._timer.timeout.connect(self.refresh)
        self.clicked.connect(self.toggle)
        self.hide()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.bar.setGeometry(6, self.height() - 4, self.width() - 12, 3)

    def bind(self, history: activity.Activity) -> None:
        if self.history is not None:
            self.history.changed.disconnect(self._schedule)
        if self.popup:
            self.popup.close()
            self.popup.deleteLater()
            self.popup = None
        self.history = history
        history.changed.connect(self._schedule)
        self.refresh()

    def _schedule(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def refresh(self) -> None:
        if self.history is None:
            return
        active = [r for r in self.history.items if r.state in activity.ACTIVE]
        issues = [r for r in self.history.items if r.state in ("failed", "paused")]
        warning = bool(issues or self.history.problem)
        self.setVisible(bool(active or warning))
        row = next((r for r in active if r.state == "running"), None)
        progress = self.history.progress.get(row.key) if row else None
        label = self.history.problem or (tr(activity.STATES[issues[0].state]) if issues else tr("Processing"))
        count = len(active) + len(issues)
        self.setIcon(style.icon(style.LATER_SPAN, style.accent()))
        self.setText(("! " if warning else "") + (str(count) if count > 1 else ""))
        self.bar.setVisible(bool(active))
        percent = None
        if progress and progress.total:
            percent = max(0, min(100, round(100 * progress.done_count / progress.total)))
            self.bar.setRange(0, 100)
            self.bar.setValue(percent)
            if not warning:
                label = f"{tr(activity.LABELS[row.kind])} · {percent}%  {progress.remaining()}".strip()
        else:
            self.bar.setRange(0, 0 if active else 100)
        self.setToolTip(style.plain_tooltip(f"{label}  ·  Ctrl+J"))
        self.setAccessibleName(label)
        self._taskbar.update(self.window(), percent, bool(active), warning)

    def toggle(self) -> None:
        if self.history is None:
            return
        if self.popup and self.popup.isVisible():
            self.popup.hide()
            return
        if self.popup is None:
            self._build_popup()
        anchor = self if self.isVisible() else self.window()
        corner = anchor.mapToGlobal(QPoint(anchor.width(), self.height() + 6))
        area = anchor.screen().availableGeometry()
        width, height = min(660, area.width()), min(390, area.height())
        self.popup.setGeometry(
            max(area.left(), min(corner.x(), area.right() + 1) - width),
            max(area.top(), min(corner.y(), area.bottom() - height + 1)),
            width,
            height,
        )
        self.page.refresh()
        self.popup.show()
        self.page.listing.setFocus()

    def _build_popup(self) -> None:
        self.popup = QFrame(self.window(), Qt.WindowType.Popup)
        self.popup.setObjectName("слой")
        layout = QVBoxLayout(self.popup)
        header = QHBoxLayout()
        heading = QLabel(tr("Processing"))
        heading.setObjectName("тема")
        header.addWidget(heading, 1)
        header.addWidget(style.icon_button(style.CLOSE, tr("Close  Esc"), self.popup.hide))
        layout.addLayout(header)
        self.page = ActivityPage(self.history)
        self.page.retry.connect(self._retry)
        self.page.open_result.connect(self._open)
        layout.addWidget(self.page)

    def _retry(self, row: activity.Item) -> None:
        self.popup.hide()
        self.retry.emit(row)

    def _open(self, row: activity.Item) -> None:
        self.popup.hide()
        self.open_result.emit(row)
