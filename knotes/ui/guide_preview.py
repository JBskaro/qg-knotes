# SPDX-License-Identifier: GPL-3.0-only
"""Review the exact images before a multimodal request."""

import pathlib
import threading

from PySide6.QtCore import QSize, Qt, Signal, QSignalBlocker, QThreadPool, QTimer
from PySide6.QtGui import QIcon, QPixmap, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QProgressDialog,
    QVBoxLayout,
    QWidget,
    QSizePolicy,
)

from knotes import catalog, transcript, video_guide
from knotes.language import tr
from knotes.ui import frame_edit
from knotes.ui.background import run_in_background
from knotes import privacy, screen_privacy, failures


def order(parent: QWidget, folders: list[pathlib.Path]) -> list[pathlib.Path]:
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("One guide from selected videos…"))
    dialog.resize(560, 420)
    layout = QVBoxLayout(dialog)
    intro = QLabel(tr("Drag videos into training order. The combined guide will be saved with the first video."))
    intro.setWordWrap(True)
    layout.addWidget(intro)
    listing = QListWidget()
    listing.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
    for i, folder in enumerate(folders):
        item = QListWidgetItem(catalog.display_title(folder))
        item.setData(Qt.ItemDataRole.UserRole, i)
        listing.addItem(item)
    layout.addWidget(listing)
    buttons = QHBoxLayout()
    buttons.addStretch()
    cancel = QPushButton(tr("Cancel"))
    cancel.clicked.connect(dialog.reject)
    buttons.addWidget(cancel)
    start = QPushButton(tr("Prepare screenshots"))
    start.clicked.connect(dialog.accept)
    buttons.addWidget(start)
    layout.addLayout(buttons)
    accepted = dialog.exec()
    dialog.deleteLater()
    if not accepted:
        return []
    return [folders[listing.item(i).data(Qt.ItemDataRole.UserRole)] for i in range(listing.count())]


class Preparation(QProgressDialog):
    progress = Signal(int)

    def __init__(self, parent: QWidget, folders: list[pathlib.Path]):
        super().__init__(tr("Preparing screenshots…"), tr("Cancel"), 0, len(folders), parent)
        self.setWindowTitle(tr("Video guide"))
        self.setAutoClose(False)
        self.setAutoReset(False)
        self.setMinimumDuration(500)
        self.setMinimumWidth(360)
        self.folders = folders
        self.expected = ""
        self.resume: dict = {}
        self.stopped = threading.Event()
        self.canceled.connect(self.stopped.set)
        self.progress.connect(self._progress)
        self.setValue(0)

    def _progress(self, index: int) -> None:
        if not self.stopped.is_set():
            self.setLabelText(tr("Preparing video {index} of {total}…", index=index + 1, total=len(self.folders)))
            self.setValue(index)

    def prepare(self) -> list[video_guide.Frame]:
        frames = []
        for i, folder in enumerate(self.folders):
            if self.stopped.is_set():
                break
            self.progress.emit(i)
            if self.resume.get("frames"):
                frames.extend(frame_edit.resume(folder, self.resume["frames"], self.stopped))
            else:
                frames.extend(video_guide.prepare(folder, self.stopped))
        if not self.stopped.is_set():
            name = video_guide.COMBINED if len(self.folders) > 1 else video_guide.FILE
            self.expected = video_guide.version(self.folders[0] / name)
        return frames


class Preview(QDialog):
    scanned = Signal(int)
    checkpoint = Signal(dict)

    def __init__(self, parent: QWidget, frames: list[video_guide.Frame], server: str, model: str, exists: bool):
        super().__init__(parent)
        self.assistant = not server
        self.frames = frames
        self.pending = QTimer(self, interval=650, singleShot=True)
        self.pending.timeout.connect(self._checkpoint)
        self.trusted_names: tuple[str, ...] = ()
        self.scanning: threading.Event | None = None
        self.finished.connect(self._stop_scan)
        self.sources = list(dict.fromkeys(f.folder for f in frames))
        self.setWindowTitle(tr("Video guide"))
        self.resize(900, 625)
        layout = QVBoxLayout(self)
        layout.addLayout(self._controls(model))
        layout.addLayout(self._selection_controls())
        row = QHBoxLayout()
        self.listing = QListWidget()
        self.listing.setIconSize(QSize(124, 76))
        self.listing.setFixedWidth(275)
        self.picture = QLabel()
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.picture.setMinimumSize(240, 160)
        self.picture.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        row.addWidget(self.listing)
        row.addWidget(self.picture, 1)
        layout.addLayout(row, 1)
        self.titles = {f: catalog.display_title(f) for f in self.sources}
        for i in range(len(frames)):
            self.listing.addItem(self._item(i, True))
        self._edit_controls(layout)
        self._verification(layout, server, exists)
        self._buttons(layout)
        self.listing.currentRowChanged.connect(self.refresh_image)
        self.listing.itemChanged.connect(self.refresh_action)
        self.model.textChanged.connect(self.refresh_action)
        self.listing.setCurrentRow(0)
        self.review.toggled.connect(self._schedule)
        self.kind.currentIndexChanged.connect(self._schedule)
        self.refresh_action()

    def _schedule(self) -> None:
        if not self.assistant:
            self.pending.start()

    def _checkpoint(self) -> None:
        if self.send.isEnabled() and self.isVisible():
            self.checkpoint.emit(self.options())

    def _item(self, index: int, checked: bool) -> QListWidgetItem:
        frame = self.frames[index]
        pixmap = QPixmap()
        pixmap.loadFromData(frame.jpeg)
        stamp = transcript.time(frame.second)
        if len(self.sources) > 1:
            stamp = f"{self.sources.index(frame.folder) + 1} · {stamp}"
        item = QListWidgetItem(QIcon(pixmap.scaledToWidth(124)), stamp)
        item.setToolTip(self.titles[frame.folder])
        item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        return item

    def _edit_controls(self, layout: QVBoxLayout) -> None:
        controls = QHBoxLayout()
        self.edit = QPushButton(tr("Edit frame"))
        self.edit.clicked.connect(self._edit)
        self.listing.itemDoubleClicked.connect(self._edit)
        self.auto = QPushButton(tr("Mask personal data"))
        self.auto.clicked.connect(self._scan)
        self.scanned.connect(self._scanned)
        self.info = QLabel()
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setWordWrap(True)
        controls.addWidget(self.edit)
        controls.addWidget(self.auto)
        controls.addWidget(self.info, 1)
        layout.addLayout(controls)

    def restore_options(self, options: dict) -> None:
        self.review.setChecked(bool(options.get("review")))
        self.kind.setCurrentIndex(int(bool(options.get("digest"))))
        if isinstance(options.get("model"), str):
            self.model.setText(options["model"])
        if options.get("frames"):
            self.info.setText(tr("Restored your selected frames. Review them before sending."))

    def options(self) -> dict:
        frames: dict[str, list] = {}
        for frame in self.selected():
            frames.setdefault(frame.folder.name, []).append(frame_edit.snapshot(frame))
        return dict(
            frames=frames,
            digest=self.kind.currentIndex() == 1,
            review=self.review.isChecked(),
            model=self.model.text().strip(),
            assistant=self.assistant,
        )

    def _edit(self) -> None:
        index = self.listing.currentRow()
        if index < 0 or self.scanning:
            return
        dialog = frame_edit.Editor(self, self.frames[index])
        try:
            if dialog.exec():
                self._apply(index, dialog.output(), dialog.append)
        finally:
            dialog.deleteLater()

    def _apply(self, index: int, frame: video_guide.Frame, append: bool) -> None:
        others = [f for i, f in enumerate(self.frames) if f.folder == frame.folder and (append or index != i)]
        if any(abs(f.second - frame.second) < 0.001 for f in others):
            self.info.setText(tr("This time is already in the list."))
            return
        with QSignalBlocker(self.listing):
            checked = append or self.listing.item(index).checkState() == Qt.CheckState.Checked
            if not append:
                self.frames.pop(index)
                self.listing.takeItem(index)
            group = self.sources.index(frame.folder)
            pos = sum((self.sources.index(f.folder), f.second) < (group, frame.second) for f in self.frames)
            self.frames.insert(pos, frame)
            self.listing.insertItem(pos, self._item(pos, checked))
            self.listing.setCurrentRow(pos)
        self.info.clear()
        self.refresh_image()
        self.refresh_action()

    def _stop_scan(self) -> None:
        if self.scanning:
            self.scanning.set()

    def _scanned(self, n: int) -> None:
        if self.scanning:
            self.info.setText(tr("Scanning on this computer… {count}", count=n))

    def _scan(self) -> None:
        if self.scanning:
            self.scanning.set()
            return
        selected = self.selected()
        if not selected:
            return
        stop = self.scanning = threading.Event()
        self.edit.setEnabled(False)
        self.listing.setEnabled(False)
        self.auto.setText(tr("Stop scanning"))
        self._scanned(0)
        self.refresh_action()
        names = self.trusted_names
        advance = self.scanned.emit

        def work() -> dict:
            people = (
                tuple(name for f in dict.fromkeys(s.folder for s in selected) for name in privacy.people(f, "", ()))
                + names
            )
            found = screen_privacy.scan([f.jpeg for f in selected], people, stop, advance)
            return {id(f): frame_edit.masked(f, boxes) for f, boxes in zip(selected, found, strict=True) if boxes}

        run_in_background(QThreadPool.globalInstance(), work, self._scan_done)

    def _scan_done(self, result: object) -> None:
        cancelled = self.scanning.is_set()
        self.scanning = None
        self.edit.setEnabled(True)
        self.listing.setEnabled(True)
        self.auto.setText(tr("Mask personal data"))
        if cancelled or isinstance(result, Exception):
            self.info.setText(tr("Cancelled") if cancelled else failures.text(result))
        else:
            current = self.listing.currentRow()
            with QSignalBlocker(self.listing):
                for i, frame in enumerate(self.frames):
                    if id(frame) in result:
                        self.frames[i] = result[id(frame)]
                        self.listing.takeItem(i)
                        self.listing.insertItem(i, self._item(i, True))
                self.listing.setCurrentRow(current)
            self.info.setText(tr("Frames masked: {count}. Check for missed details.", count=len(result)))
            self.refresh_image()
        self.refresh_action()

    def _selection_controls(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(QLabel(tr("Uncheck frames to exclude them. Select a frame to enlarge it.")), 1)
        for label, state in (
            (tr("Select all"), Qt.CheckState.Checked),
            (tr("Clear selection"), Qt.CheckState.Unchecked),
        ):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, value=state: self._select(value))
            row.addWidget(button)
        return row

    def _select(self, state: Qt.CheckState) -> None:
        if self.scanning:
            return
        with QSignalBlocker(self.listing):
            for i in range(self.listing.count()):
                self.listing.item(i).setCheckState(state)
        self.refresh_action()

    def _verification(self, layout: QVBoxLayout, server: str, exists: bool) -> None:
        self.review = QCheckBox(tr("Check draft against screenshots again"))
        self.review.setVisible(not self.assistant)
        layout.addWidget(self.review)
        self.warning = QLabel(self._notice(server, exists))
        self.warning.setTextFormat(Qt.TextFormat.PlainText)
        self.warning.setWordWrap(True)
        layout.addWidget(self.warning)
        self.review.toggled.connect(lambda _: self.warning.setText(self._notice(server, exists)))

    def _buttons(self, layout: QVBoxLayout) -> None:
        buttons = QHBoxLayout()
        self.count = QLabel()
        buttons.addWidget(self.count, 1)
        cancel = QPushButton(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        cancel.setDefault(True)
        buttons.addWidget(cancel)
        self.send = QPushButton(tr("Share with assistant") if self.assistant else tr("Send and create"))
        self.send.setAutoDefault(False)
        self.send.clicked.connect(self.accept)
        buttons.addWidget(self.send)
        layout.addLayout(buttons)

    def _notice(self, server: str, exists: bool) -> str:
        notice = tr(
            "The transcript and checked frames will be sent to {server}. Check for sensitive data before sending. "
            "Your provider may charge for this request.",
            server=server,
        )
        if self.assistant:
            notice = tr(
                "Share the transcript and checked images with the connected assistant? "
                "Check for sensitive data before sending. "
                "The assistant can save the guide here. No request to the minutes provider."
            )
        else:
            notice += "\n" + tr(
                "Up to {count} requests. Keep at least one frame per video.",
                count=len(self.sources) * (1 + self.review.isChecked()) + int(len(self.sources) > 1),
            )
        if exists:
            notice += "\n" + tr("This will replace the previous guide.")
        return notice

    def _controls(self, model: str) -> QHBoxLayout:
        controls = QHBoxLayout()
        self.kind = QComboBox()
        self.kind.addItems([tr("Step-by-step guide"), tr("Illustrated summary")])
        self.model = QLineEdit(model)
        self.model.setPlaceholderText(tr("Model ID with image support"))
        controls.addWidget(self.kind)
        if self.assistant:
            self.model.hide()
            controls.addStretch()
            return controls
        controls.addWidget(QLabel(tr("Vision model")))
        controls.addWidget(self.model, 1)
        return controls

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.refresh_image()

    def refresh_image(self) -> None:
        index = self.listing.currentRow()
        if index >= 0:
            pixmap = QPixmap()
            pixmap.loadFromData(self.frames[index].jpeg)
            self.picture.setPixmap(
                pixmap.scaled(
                    self.picture.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )

    def selected(self) -> list[video_guide.Frame]:
        return [f for i, f in enumerate(self.frames) if self.listing.item(i).checkState() == Qt.CheckState.Checked]

    def refresh_action(self) -> None:
        self._schedule()
        selected = self.selected()
        included = {f.folder for f in selected}
        missing = next((i for i, f in enumerate(self.sources, 1) if f not in included), None)
        if missing:
            text = tr("Select at least one frame from video {number}.", number=missing)
        elif not self.assistant and not self.model.text().strip():
            text = tr("Enter a vision model ID.")
        else:
            text = tr("Selected frames: {count} of {total}", count=len(selected), total=len(self.frames))
        self.count.setText(text)
        over = any(sum(s.folder == f for s in selected) > video_guide.LIMIT for f in included)
        if over:
            self.count.setText(tr("Select up to {count} frames per video.", count=video_guide.LIMIT))
        self.send.setEnabled(
            bool(not self.scanning and not over and not missing and (self.assistant or self.model.text().strip()))
        )
