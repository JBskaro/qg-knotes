# SPDX-License-Identifier: GPL-3.0-only
"""Transcript excerpt for a hovered minutes timestamp."""

import pathlib

from PySide6.QtCore import QObject, QEvent, SignalInstance, QPoint, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QCursor, QEnterEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from knotes import catalog, transcript
from knotes.language import tr
from knotes.ui.background import run_in_background


def excerpt(folder: pathlib.Path, second: int) -> tuple[str, str, bool] | None:
    data = transcript.phrases(folder) or {}
    phrases = data.get("фразы", [])
    if not phrases:
        return None
    phrase = min(phrases, key=lambda p: max(p["начало"] - second, second - p["конец"], 0))
    speaker = phrase["кто"]
    name = transcript.names(folder).get(speaker) or speaker
    meeting = catalog.meeting(folder)
    return name, phrase["текст"][:420], bool(meeting and meeting.has_audio)


class Preview(QFrame):
    listen = Signal(float)
    jump = Signal(float)

    def __init__(self, parent: QWidget, folder: pathlib.Path):
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("слой")
        self.setFixedWidth(380)
        self.folder = folder
        self.second = None
        self._point = QPoint()
        self._wait = QTimer(self, interval=320, singleShot=True)
        self._wait.timeout.connect(self._load)
        self._leave = QTimer(self, interval=400, singleShot=True)
        self._leave.timeout.connect(self.dismiss)
        layout = QVBoxLayout(self)
        self.heading, self.text = QLabel(), QLabel()
        self.heading.setObjectName("второй_текст")
        for label in (self.heading, self.text):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(label)
        actions = QHBoxLayout()
        self.play = QPushButton(tr("Listen"))
        self.play.clicked.connect(lambda: self._choose(self.listen))
        actions.addWidget(self.play)
        link = QPushButton(tr("Open excerpt"))
        link.clicked.connect(lambda: self._choose(self.jump))
        actions.addWidget(link)
        layout.addLayout(actions)
        parent.installEventFilter(self)

    def eventFilter(self, _subject: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
            self.dismiss()
        return False

    def _choose(self, signal: SignalInstance) -> None:
        second = self.second
        self.dismiss()
        if second is not None:
            signal.emit(second)

    def hover(self, address: str) -> None:
        stamp = address.removeprefix("#")
        if not stamp.isdecimal() or len(stamp) > 8:
            if not self.underMouse():
                self._leave.start()
            return
        self._leave.stop()
        if self.second != int(stamp):
            self.hide()
            self.second = int(stamp)
            self._point = QCursor.pos()
            self._wait.start()

    def dismiss(self) -> None:
        self._wait.stop()
        self._leave.stop()
        self.second = None
        self.hide()

    def enterEvent(self, event: QEnterEvent) -> None:
        self._leave.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._leave.start()
        super().leaveEvent(event)

    def _load(self):
        second, folder = self.second, self.folder
        run_in_background(
            QThreadPool.globalInstance(),
            lambda: excerpt(folder, second),
            lambda result: self._show(second, result) if self.folder == folder else None,
        )

    def _show(self, second: int, result: object) -> None:
        if not isinstance(result, tuple) or self.second != second or not self.parentWidget().isVisible():
            return
        name, text, can_play = result
        self.heading.setText(f"{transcript.time(second)}  ·  {name}")
        self.text.setText(text)
        self.play.setEnabled(can_play)
        self.adjustSize()
        area = self.parentWidget().screen().availableGeometry()
        x = max(area.left(), min(self._point.x() - 24, area.right() - self.width()))
        y = self._point.y() + 10
        if y + self.height() > area.bottom():
            y = self._point.y() - 10 - self.height()
        self.move(x, max(area.top(), y))
        self.show()
