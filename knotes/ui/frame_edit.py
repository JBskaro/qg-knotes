# SPDX-License-Identifier: GPL-3.0-only
"""Edit only the copy sent to the model. Never modify the source video."""

import dataclasses
import hashlib
import math
import pathlib
import threading

from PySide6.QtCore import QBuffer, QIODevice, QPoint, QRect, Qt, QThreadPool
from PySide6.QtGui import QImage, QMouseEvent, QPainter, QResizeEvent, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRubberBand,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from knotes import video_guide as video, providers, failures
from knotes.language import tr
from knotes.ui import style
from knotes.ui.background import run_in_background


def masked(frame: video.Frame, boxes: list[tuple]) -> video.Frame:
    if not boxes:
        return frame
    image = QImage.fromData(frame.jpeg)
    if image.isNull():
        raise ValueError
    with QPainter(image) as painter:
        for box in boxes:
            rect = QRect(*box)
            if not rect.isValid() or not image.rect().intersects(rect):
                raise ValueError
            painter.fillRect(rect, Qt.GlobalColor.black)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "JPEG", 95):
        raise ValueError
    return dataclasses.replace(frame, jpeg=bytes(buffer.data()), masks=frame.masks + (tuple(boxes),))


def snapshot(frame: video.Frame) -> dict:
    return dict(time=frame.second, masks=frame.masks, digest=hashlib.sha256(frame.jpeg).hexdigest())


def at(folder: pathlib.Path, seconds: list[float], stop: threading.Event) -> list[video.Frame]:
    path = video.source(folder)
    if not path or not path.is_file():
        raise providers.ProviderError(tr("No video found for this meeting."))
    with video._input(folder, path) as inputs:
        images = video._frames(inputs, seconds, stop)
    if len(images) != len(seconds):
        raise providers.ProviderError(tr("No frame at this time. Try an earlier time."))
    return [video.Frame(folder, t, jpeg) for t, jpeg in zip(seconds, images, strict=True)]


def resume(folder: pathlib.Path, saved: dict, stop: threading.Event) -> list[video.Frame]:
    try:
        rows = saved[folder.name]
        if not isinstance(rows, list) or not 1 <= len(rows) <= video.LIMIT:
            raise ValueError
        times = [float(r["time"]) for r in rows]
        if any(not math.isfinite(t) or not 0 <= t < 1e6 for t in times):
            raise ValueError
        restored = []
        batch = at(folder, times, stop)
        for row, frame in zip(rows, batch, strict=True):
            for group in row["masks"]:
                frame = masked(frame, [tuple(box) for box in group])
            if hashlib.sha256(frame.jpeg).hexdigest() != row["digest"]:
                raise ValueError
            restored.append(frame)
        return restored
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise providers.ProviderError(tr("Saved frames changed. Start a new preview from the meeting.")) from error


class Canvas(QLabel):
    def __init__(self):
        super().__init__()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setMinimumSize(300, 180)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.band = QRubberBand(QRubberBand.Shape.Rectangle, self)
        self.origin = QPoint()
        self.image = QPixmap()
        self.boxes: list[tuple] = []

    def show_frame(self, frame: video.Frame) -> None:
        self.image.loadFromData(frame.jpeg)
        self.redraw()

    def redraw(self) -> None:
        self.setPixmap(
            self.image.scaled(
                self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if not self.image.isNull():
            self.redraw()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = event.position().toPoint()
            self.band.setGeometry(QRect(self.origin, self.origin))
            self.band.show()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.band.isVisible():
            self.band.setGeometry(QRect(self.origin, event.position().toPoint()).normalized())

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if not self.band.isVisible():
            return
        self.band.hide()
        pix = self.pixmap()
        display = pix.rect()
        display.moveCenter(self.rect().center())
        selected = QRect(self.origin, event.position().toPoint()).normalized().intersected(display)
        if selected.width() < 3 or selected.height() < 3:
            return
        dx, dy = self.image.width() / display.width(), self.image.height() / display.height()
        box = (
            max(0, int((selected.x() - display.x()) * dx) - 2),
            max(0, int((selected.y() - display.y()) * dy) - 2),
            math.ceil(selected.width() * dx) + 4,
            math.ceil(selected.height() * dy) + 4,
        )
        self.boxes.append(box)
        with QPainter(self.image) as painter:
            painter.fillRect(QRect(*box), Qt.GlobalColor.black)
        self.redraw()


class Editor(QDialog):
    def __init__(self, parent: QWidget, frame: video.Frame):
        super().__init__(parent)
        self.frame = frame
        self.append = False
        self.stop = threading.Event()
        self.finished.connect(lambda _: self.stop.set())
        self.setWindowTitle(tr("Edit frame"))
        self.resize(930, 610)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Drag over sensitive text to cover it. The original video stays unchanged.")))
        self.canvas = Canvas()
        self.canvas.show_frame(frame)
        layout.addWidget(self.canvas, 1)
        row = QHBoxLayout()
        self.seconds = QDoubleSpinBox()
        self.seconds.setRange(0, 359999)
        self.seconds.setDecimals(3)
        self.seconds.setValue(frame.second)
        row.addWidget(QLabel(tr("Time in seconds")))
        row.addWidget(self.seconds)
        self.load = QPushButton(tr("Show frame"))
        self.load.clicked.connect(self._fetch)
        row.addWidget(self.load)
        self.undo = QPushButton(tr("Undo mask"))
        self.undo.clicked.connect(self._undo)
        row.addWidget(self.undo)
        row.addStretch()
        self.add = QPushButton(tr("Add as new"))
        self.add.clicked.connect(self._append)
        row.addWidget(self.add)
        self.save = QPushButton(tr("Apply"))
        self.save.clicked.connect(self.accept)
        row.addWidget(self.save)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        self.seconds.valueChanged.connect(self._enable)
        layout.addLayout(row)
        self.load.setDefault(True)
        self._enable()

    def _enable(self) -> None:
        ready = self.load.isEnabled() and abs(self.seconds.value() - self.frame.second) < 0.00051
        self.save.setEnabled(ready)
        self.add.setEnabled(ready)

    def _fetch(self) -> None:
        if not self.load.isEnabled():
            return
        self.load.setEnabled(False)
        self.seconds.setEnabled(False)
        self.canvas.setEnabled(False)
        self._enable()
        folder, t, stop = self.frame.folder, self.seconds.value(), self.stop
        run_in_background(QThreadPool.globalInstance(), lambda: at(folder, [t], stop), self._loaded)

    def _loaded(self, result: object) -> None:
        if self.stop.is_set():
            return
        self.load.setEnabled(True)
        self.seconds.setEnabled(True)
        self.canvas.setEnabled(True)
        if isinstance(result, Exception):
            style.ask(self, tr("Edit frame"), failures.text(result), warning=True)
        else:
            self.frame = result[0]
            self.canvas.boxes.clear()
            self.canvas.show_frame(self.frame)
        self._enable()

    def _undo(self) -> None:
        if self.canvas.boxes:
            self.canvas.boxes.pop()
            self.canvas.show_frame(self.output())

    def output(self) -> video.Frame:
        return masked(self.frame, self.canvas.boxes)

    def _append(self) -> None:
        self.append = True
        self.accept()
