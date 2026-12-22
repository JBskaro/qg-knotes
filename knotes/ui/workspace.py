# SPDX-License-Identifier: GPL-3.0-only
"""Navigation and view state. Never reopen an arbitrary path stored in settings."""

import pathlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from knotes.app import App

from PySide6.QtCore import QObject, QThreadPool, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout

from knotes import catalog, minutes, system, transcript, video_guide
from knotes.language import tr
from knotes.ui import style
from knotes.ui.background import run_in_background
from knotes.ui.meeting_view import MINUTES, NOTES, TRANSCRIPT
from knotes.ui.quick_open import QuickOpen, Target


def _position(value: object) -> int:
    return value if type(value) is int and 0 <= value < 2**31 else 0


def _read_document(folder: pathlib.Path, name: str) -> str:
    file = folder / name
    if file.is_symlink() or not file.is_file():
        return tr("File not found.")
    return file.read_text("utf8")


class Workspace(QObject):
    def __init__(self, app: "App"):
        super().__init__(app)
        self.app, self.window = app, app.window
        self.side = None
        self.editor = None
        self._switcher = None
        self.window.quick_open.connect(self.quick)
        self.window.beside.connect(self.meeting_beside)
        self.window.saving_workspace.connect(self.save)
        self.reset()

    def reset(self) -> None:
        self.window.clear_cache()
        if self._switcher:
            self._switcher.reject()
        self.root = self.app.settings.recordings
        state = self.app.settings.window_layout.get("workspace")
        self.state = state if isinstance(state, dict) and state.get("root") == str(self.root) else {}
        recent = self.state.get("recent")
        self.recent = [s for s in recent if isinstance(s, str)][:20] if isinstance(recent, list) else []
        self.pending = bool(self.state)
        self.board = self.state.get("board")
        if not isinstance(self.board, dict):
            self.board = {}

    def remember(self, token: str) -> None:
        self.recent = [token, *(s for s in self.recent if s != token)][:20]

    def save(self) -> None:
        window = self.window
        section = window.section
        state = dict(
            root=str(self.root),
            section=section,
            project=window.project,
            recent=self.recent,
            scroll=window.list_.verticalScrollBar().value(),
        )
        view = window.meeting
        if view and hasattr(view, "folder") and hasattr(view, "minutes") and view.folder.parent == self.root:
            state.update(
                folder=view.folder.name,
                tab=view.tab(),
                minutes=view.minutes.scroll_position(),
                transcript=view.scroll_area.verticalScrollBar().value(),
                audio=int(view.player.position),
            )
        board = window.page if section == "задачи" else window.kept.get("задачи")
        state["board"] = board.view_state() if hasattr(board, "view_state") else self.board
        self.state = state
        self.pending = True
        try:
            self.app._save_layout(window.window_layout())
        except OSError as error:
            self.app.history.error(tr("Settings not saved"), str(error))

    def restore(self, meetings: list[catalog.Meeting]) -> None:
        if not self.pending or not self.window.isVisible():
            return
        self.pending = False
        if self.window.page or self.window.meeting or self.window.search.text():
            return
        state = self.state
        project = state.get("project")
        if project in ("", *catalog.projects(meetings, self.app.settings.projects)):
            self.window._pick_project(project)
        self.window.list_.verticalScrollBar().setValue(_position(state.get("scroll")))
        folder = next((m.folder for m in meetings if m.folder.name == state.get("folder")), None)
        if folder and folder.is_dir() and not folder.is_symlink() and not folder.is_junction():
            tab = state.get("tab")
            view = self.app.open_meeting(folder, tab if tab in (MINUTES, NOTES, TRANSCRIPT) else MINUTES)
            if view:
                view.restore_position(
                    _position(state.get("minutes")), _position(state.get("transcript")), _position(state.get("audio"))
                )
        section = state.get("section")
        if section in ("задачи", "блокнот", "инструкции"):
            self.window._section_chosen(section)

    def quick(self) -> None:
        if self._switcher:
            self._switcher.raise_()
            return
        dialog = QuickOpen(self.window, self.root, list(self.app.settings.projects), self.recent)
        self._switcher = dialog
        dialog.finished.connect(self._dismiss)
        dialog.chosen.connect(self.choose)
        dialog.open()
        dialog.query.setFocus()

    def _dismiss(self):
        self._switcher = None

    def choose(self, row: Target, beside: bool) -> None:
        self.remember(row.token)
        if row.kind == "project":
            self.window._pick_project(row.key)
        elif row.kind == "note":
            if beside:
                self.note_beside(row.key)
            else:
                self.app.open_notebook()
                if hasattr(self.window.page, "open_note"):
                    self.window.search.clear()
                    self.window.page.open_note(row.key)
        elif row.kind == "task":
            self.app.open_tasks(None)
            if hasattr(self.window.page, "locate"):
                self.window.page.locate(row.key)
        else:
            self._open_document(row, beside)

    def _open_document(self, row: Target, beside: bool) -> None:
        folder = self.root / row.key
        if (
            folder.parent != self.root
            or not folder.is_dir()
            or folder.is_symlink()
            or folder.is_junction()
            or folder.name in (".", "..")
        ):
            return
        if row.kind == "meeting":
            if beside:
                self.meeting_beside(folder)
            else:
                self.app.open_meeting(folder)
            return
        path = folder / (video_guide.COMBINED if row.kind == "series" else video_guide.FILE)
        if path.is_file() and not path.is_symlink():
            system.open_view(path)
        else:
            self.app.open_library()

    def close_side(self) -> bool:
        if self.editor is not None and not self.editor.save():
            return False
        if self.side is not None:
            self.side.hide()
            self.side.deleteLater()
            self.side = self.editor = None
            self.window.beside_open(False)
        return True

    def _pane(self, title: str):
        self.side = QFrame()
        self.side.setObjectName("слой")
        layout = QVBoxLayout(self.side)
        header = QHBoxLayout()
        label = QLabel(title)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        label.setWordWrap(True)
        header.addWidget(label, 1)
        header.addWidget(style.icon_button(style.CLOSE, tr("Close"), self.close_side))
        layout.addLayout(header)
        self.window.beside_open(True)
        split = self.window.workspace
        split.addWidget(self.side)
        size = max(340, split.width() // 3)
        split.setSizes([max(480, split.width() - size), size])
        return layout

    def note_beside(self, key: str = "") -> None:
        from knotes.ui.notebook_page import NotebookPage

        if not self.close_side():
            return
        if isinstance(self.window.page, NotebookPage):
            if not self.window.page.save():
                return
            note = self.window.page.note_by_id(key)
            if note:
                self._pane(note.title or tr("Note")).addWidget(QPlainTextEdit(note.text, readOnly=True))
            return
        editor = NotebookPage(self.root, self.app._projects(), self.app.settings.project_looks)
        editor.setProperty("beside", True)
        editor.list_panel.hide()
        if key:
            if not editor.note_by_id(key):
                editor.deleteLater()
                style.ask(self.window, tr("Notebook"), tr("File not found."), warning=True)
                return
            editor.open_note(key)
        else:
            editor.new_note()
        self.editor = editor
        self._pane(tr("Notebook")).addWidget(editor)
        editor.body.setFocus()

    def meeting_beside(self, folder: pathlib.Path) -> None:
        if folder.parent != self.root or folder.is_symlink() or folder.is_junction() or not self.close_side():
            return
        layout = self._pane(catalog.display_title(folder))
        text = QPlainTextEdit(readOnly=True)
        layout.addWidget(text)
        buttons = QHBoxLayout()
        layout.insertLayout(1, buttons)
        for name, title in ((minutes.FILE, tr("Протокол")), (transcript.TRANSCRIPT, tr("Transcript"))):
            button = QPushButton(title)
            button.clicked.connect(lambda _checked, n=name: self._load(text, folder, n))
            buttons.addWidget(button)
        self._load(text, folder, minutes.FILE if (folder / minutes.FILE).is_file() else transcript.TRANSCRIPT)

    def _load(self, text: QPlainTextEdit, folder: pathlib.Path, name: str) -> None:
        text.setProperty("requested", name)
        text.setPlainText(tr("Loading…"))

        def show(value: object) -> None:
            if text.property("requested") == name:
                text.setPlainText(value if isinstance(value, str) else tr("File not found."))

        run_in_background(QThreadPool.globalInstance(), lambda: _read_document(folder, name), show)
