# SPDX-License-Identifier: GPL-3.0-only
"""Minutes in the meeting window: write them, read them with links to transcript places, edit, copy.

A timestamp in the minutes is a link: a click shows that place in the transcript, which is how the draft is checked.
Sections are shown as blocks with their own shade and a stripe on the left: decisions, tasks and questions stand out.
"""

import html
import logging
import math
import pathlib
import re
from collections.abc import Callable

from PySide6.QtCore import QFileSystemWatcher, QMimeData, QSignalBlocker, QSizeF, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication, QTextDocument, QWheelEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from knotes import catalog, export, failures, minutes, transcript, system, kinds, tasks, video_guide
from knotes.ui import export_dialog, style
from knotes.ui.source_preview import Preview
from knotes.language import tr

log = logging.getLogger(__name__)
EMPTY, RUNNING, VIEWING, EDIT = range(4)
SAVE_MS = 700  # an edit of the minutes is saved this long after the last key, as in the notepad
READING_WIDTH = 780  # lines not across the whole window: a long line is hard for the eye to follow
CAPTION_WIDTH = 440  # captions under the "Write minutes" button
LONG_SECTION = 4  # larger rich-text labels repeatedly lay out all the items at several widths
RECENT_SHEETS = 12
SHADES = {
    "зеленый": "99,153,34",
    "синий": "55,138,221",
    "янтарный": "186,117,23",
    "фиолетовый": "127,119,221",
    "красный": "205,75,65",
    "бирюзовый": "24,140,130",
    "серый": "136,135,128",
}  # section shade from its description (R,G,B): left stripe and pale background


def _section_style(section: minutes.Section) -> str:
    """Own pale background and left stripe; a FOR_ANALYST section gets a dashed border: it does not go to the
    client."""
    color = SHADES.get(kinds.description(section.heading).shade, SHADES["серый"])
    edge = (
        f"border: 1px dashed rgba({color},0.6);"
        if minutes.for_analyst(section.heading)
        else f"border: none; border-left: 3px solid rgb({color});"
    )
    return f"QFrame#раздел {{ background: rgba({color},{0.11 if style.dark() else 0.07}); {edge} border-radius: 6px; }}"


def _line(text: str) -> str:
    """Text to HTML: no markup except **bold**."""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text))


def _html_start(text: str) -> str:
    """The heading is large, the email greeting small and gray: people read the results, not the greeting. "> ..."
    notes are not shown: that it is a draft is clear anyway."""
    secondary, quiet = style.text_tones()
    lines = []
    for line in (s.strip() for s in text.splitlines() if s.strip() and not s.startswith(">")):
        if line.startswith("#"):
            lines.append(f"<p style='font-size:20px; font-weight:600; margin:0 0 8px 0'>{_line(line.lstrip('# '))}</p>")
        elif found := minutes.participants(line):
            lines.append(
                f"<p style='margin:6px 0 0 0'><span style='color:{quiet}'>{_line(found[0])}</span>&nbsp; "
                f"{_line(found[1])}</p>"
            )
        else:
            lines.append(f"<p style='color:{secondary}; font-size:12px; margin:0 0 2px 0'>{_line(line)}</p>")
    return "".join(lines)


def _item_html(item: minutes.Item) -> str:
    """Number and time small and gray, the text regular, who and when semibold: the eye finds at once who does
    what."""
    quiet = style.text_tones()[1]
    if not item.number and minutes.transcript_line(item.text):
        return f"<p style='color:{quiet}; font-size:12px; margin:4px 0 0 0'>{_line(item.text)}</p>"
    parts = [f"<span style='color:{quiet}'>{item.number}.</span>&nbsp; " if item.number else "", _line(item.text)]
    if item.who:
        parts.append(f" <span style='font-weight:600'>{_line(item.who)}</span>")
    if item.second is not None:
        parts.append(
            f"&nbsp; <a href='#{item.second}' style='color:{quiet}; text-decoration:none; "
            f"font-size:12px'>{transcript.time(item.second)}</a>"
        )
    if item.from_note:  # as in Granola: shows the item grew from your note, the model wrote the rest
        parts.append(f"&nbsp;<span style='color:{style.accent().name()}; font-size:12px'>{transcript.NOTE}</span>")
    return f"<p style='margin:0 0 8px 0; line-height:135%'>{''.join(parts)}</p>"  # item lines sit closer than items


def email_data(email: str) -> QMimeData:
    """The email for the clipboard: headings and lists for mail, the text as is for plain text. HTML in the minutes
    stays text ("<String>" is not swallowed) and a picture becomes a link: nothing loads by itself in the mail."""
    document = QTextDocument()
    document.setMarkdown(
        re.sub(r"!\[", r"\\![", email),
        QTextDocument.MarkdownFeature.MarkdownDialectGitHub | QTextDocument.MarkdownFeature.MarkdownNoHTML,
    )
    data = QMimeData()
    data.setHtml(document.toHtml())
    data.setText(minutes.no_diarization(email))
    return data


def read_problem(error: Exception) -> str:
    """Why the minutes file could not be read, in words."""
    if isinstance(error, UnicodeDecodeError):
        return tr("The minutes file is not in UTF-8: open it in Notepad and save it as UTF-8.")
    return failures.text(error)


class SectionText(QTextBrowser):
    """A rich-text document sized to its width inside the minutes' outer scroll area."""

    def __init__(self, text: str, appearance: str):
        super().__init__()
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setStyleSheet(f"QTextBrowser {{ background: transparent; border: none; padding: 0; {appearance} }}")
        self.setOpenLinks(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self.setHtml(text)
        self._fit_height(self.document().size())

    def _fit_height(self, size: QSizeF) -> None:
        height = math.ceil(size.height())
        if height != self.minimumHeight():
            self.setFixedHeight(height)

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()  # the outer minutes view scrolls the entire document


class MinutesView(QWidget):
    """Signals: compose() to write the minutes or write them again; ask_assistant() to have them written by the
    user's own AI assistant; to_place(second) to show a place in the transcript."""

    compose = Signal()
    ask_assistant = Signal()
    to_place = Signal(float)
    changed = Signal()
    folder_changed = Signal(str)

    def __init__(self, folder: pathlib.Path, source_of: Callable[[], str]):
        super().__init__()
        self.folder, self._source_fn = folder, source_of
        self.preview = Preview(self, folder)
        self.preview.jump.connect(self.to_place)
        self._busy = False
        self._modified = False  # the edit differs from the file
        self._edit_base: str | None = None
        self._rendered: tuple[str, bool, str] | None = None
        self.save_problem = ""  # why the last save failed
        self._save_later = QTimer(self, singleShot=True, interval=SAVE_MS)
        self._save_later.timeout.connect(self.save)
        self.pages = QStackedWidget()
        for page in (self._empty(), self._running(), self._view_page(), self._editing()):
            self.pages.addWidget(page)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addLayout(self._buttons())
        column.addWidget(self.pages, 1)
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._file_changed)
        self._watcher.directoryChanged.connect(self.folder_changed)
        self._watcher.fileChanged.connect(self._file_changed)
        self.switch_meeting(folder)

    def switch_meeting(self, folder: pathlib.Path) -> None:
        self.preview.dismiss()
        with QSignalBlocker(self.edit_item):
            self.edit_item.clear()
        self._save_later.stop()
        self._busy = self._modified = False
        self._edit_base = self._rendered = None
        self.save_problem = ""
        self.folder = self.preview.folder = folder
        self._watcher.addPath(str(folder))
        self._watch_file()
        self.display()

    @property
    def file(self) -> pathlib.Path:
        return self.folder / minutes.FILE

    def _buttons(self) -> QHBoxLayout:
        self._copy_button = QPushButton(tr("Copy"))
        self._copy_button.setToolTip(
            tr(
                "Without timestamps and the analyst-only section: email - for mail, for knowledge base - without the "
                "greeting"
            )
        )
        menu = QMenu(self._copy_button)
        menu.addAction(tr("Email"), self._copy_email)
        menu.addAction(tr("For knowledge base"), self._copy_for_knowledge_base)
        menu.addSeparator()
        menu.addAction(tr("Save as file (PDF, Word)…"), self._save_file)
        self._copy_button.setMenu(menu)
        self._change = QPushButton(tr("Edit minutes"))
        self._change.clicked.connect(self._toggle_edit)
        self._board = QPushButton(tr("Select tasks"))
        self._board.clicked.connect(self._review_tasks)
        self.result = QLabel()
        self._message_timer = QTimer(self, singleShot=True, interval=3000)
        self._message_timer.timeout.connect(self.result.clear)
        self.result.setTextFormat(Qt.TextFormat.PlainText)  # a service refusal text is not markup
        self.result.setObjectName("тихий_текст")
        self._more = style.more_button(
            [
                (tr("Write again"), self._compose_again),
                (tr("Ask your AI assistant"), self.ask_assistant.emit),
                (tr("Version history…"), self._history),
                (tr("Open file"), lambda: system.open_text(self.file, False)),
            ]
        )
        row = QHBoxLayout()
        for widget in (self._copy_button, self._change, self._board):
            row.addWidget(widget)
        row.addStretch()
        row.addWidget(self.result)
        row.addWidget(self._more)
        return row

    def _empty(self) -> QWidget:
        self._missing = QLabel(tr("No minutes yet"))
        self._missing.setObjectName("группа")
        self._button = QPushButton(tr("Write minutes"))
        self._button.setObjectName("главная")
        self._button.clicked.connect(lambda: self._compose(self.meeting_kind.currentData()))
        self.meeting_kind = QComboBox()
        for number, kind_ in enumerate(kinds.kinds()):
            self.meeting_kind.addItem(
                tr(kind_.name), kind_.name
            )  # data is the kind name in Russian, as in the meeting properties
            self.meeting_kind.setItemData(number, tr(kind_.description), Qt.ItemDataRole.ToolTipRole)
        self.meeting_kind.setToolTip(
            tr("Meeting type: it sets the sections of the minutes. By default - the project's type")
        )
        row = QWidget()
        window_layout = QHBoxLayout(row)
        window_layout.setContentsMargins(0, 0, 0, 0)
        window_layout.addWidget(self.meeting_kind)
        window_layout.addWidget(self._button)
        self._destination = style.WrappedCaption("", CAPTION_WIDTH)
        self._destination.setObjectName("тихий_текст")
        self._error_label = style.WrappedCaption("", CAPTION_WIDTH)
        self._error_label.setObjectName("ошибка_текст")
        self._assistant_link = style.WrappedCaption(
            tr("or <a href='#'>ask your own AI assistant</a> (Claude Desktop and others, over MCP)"),
            CAPTION_WIDTH,
            rich=True,
        )
        self._assistant_link.setObjectName("тихий_текст")
        self._assistant_link.linkActivated.connect(lambda _link: self.ask_assistant.emit())
        self._write_manually = QPushButton(tr("Write manually"))
        self._write_manually.clicked.connect(lambda: self._start_edit())
        return self._centered(
            self._missing, row, self._destination, self._write_manually, self._assistant_link, self._error_label
        )

    def _running(self) -> QWidget:
        bar = QProgressBar()
        bar.setRange(0, 0)
        bar.setFixedWidth(200)
        bar.setTextVisible(False)
        row_label = QLabel(
            tr("Writing the minutes, usually 1-2 minutes. You can close the window: the draft saves itself.")
        )
        row_label.setObjectName("второй_текст")
        row_label.setWordWrap(True)
        row_label.setMinimumWidth(240)
        row_label.setMaximumWidth(480)
        row_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        return self._centered(row_label, bar)

    @staticmethod
    def _centered(*widgets: QWidget) -> QWidget:
        page = QWidget()
        column = QVBoxLayout(page)
        column.addStretch()
        for widget in widgets:
            column.addWidget(widget, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(2)
        return page

    def _view_page(self) -> QWidget:
        self._sheets = QStackedWidget()
        self._recent: dict[pathlib.Path, tuple[tuple, QScrollArea]] = {}
        self.setFocusProxy(self._sheets)
        return self._sheets

    def _new_sheet(self) -> None:
        self._paging = QScrollArea(self._sheets)
        self.sheet = QWidget(self._paging.viewport())
        self.sheet.setMaximumWidth(READING_WIDTH)
        self._paging.setWidgetResizable(True)
        self._paging.setFrameShape(QFrame.Shape.NoFrame)
        self._paging.setWidget(self.sheet)
        self._sheets.addWidget(self._paging)

    def repaint_theme(self) -> None:
        """Block and quiet text colors follow the theme: open minutes are laid out again."""
        if self.pages.currentIndex() == VIEWING and self._rendered is not None:
            self._lay_out(self._rendered[0])

    def _read(self) -> str | None:
        """The minutes file; None when there is none or it cannot be read (the reason is shown)."""
        try:
            return self.file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            log.warning("minutes not read: %s", error)
            self._error_label.setText(read_problem(error))
            return None

    def _lay_out(self, text: str) -> None:
        """The start of the minutes as text, each section as its own block; a FOR_ANALYST section is set farther
        from the rest."""
        rendered = (text, style.dark(), style.accent().name())
        if self._rendered == rendered:
            return
        cached = self._recent.pop(self.folder, None)
        if cached and cached[0] == rendered:
            self._paging = cached[1]
            self.sheet = self._paging.widget()
        else:
            if cached:
                self._sheets.removeWidget(cached[1])
                cached[1].deleteLater()
            self._new_sheet()
            self._fill_sheet(text)
        self._recent[self.folder] = rendered, self._paging
        self._sheets.setCurrentWidget(self._paging)
        self.setFocusProxy(self._paging)
        self._rendered = rendered
        if len(self._recent) > RECENT_SHEETS:
            _, old = self._recent.pop(next(iter(self._recent)))
            self._sheets.removeWidget(old)
            old.deleteLater()

    def _fill_sheet(self, text: str) -> None:
        column = QVBoxLayout(self.sheet)
        column.setContentsMargins(4, 4, 12, 4)
        column.setSpacing(10)
        start, parts = minutes.sections(text)
        if start:
            column.addWidget(self._caption(_html_start(start)))
        for section in parts:
            if minutes.for_analyst(section.heading):
                column.addSpacing(14)
            column.addWidget(self._section(section))
        column.addStretch()

    def _caption(self, text: str) -> QLabel:
        """Item text: timestamps are links, the text can be selected with the mouse to copy a piece."""
        caption = QLabel(text)
        caption.setTextFormat(Qt.TextFormat.RichText)
        caption.setWordWrap(True)
        caption.setStyleSheet("font-size: 14px;")
        caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        caption.linkActivated.connect(self._by_link)
        caption.linkHovered.connect(self.preview.hover)
        return caption

    def _section(self, section: minutes.Section) -> QFrame:
        """Section block: semibold heading, the item count in gray next to it, the items below."""
        secondary, quiet = style.text_tones()
        block = QFrame()
        block.setObjectName("раздел")
        block.setStyleSheet(_section_style(section))
        heading = style.caption(section.heading)
        heading.setObjectName("заголовок_раздела")
        heading.setStyleSheet("font-size: 14px; font-weight: 600;")
        header = QHBoxLayout()
        header.addWidget(heading)
        if section.item_count:
            count = QLabel(str(section.item_count))
            count.setObjectName("пунктов")
            count.setStyleSheet(f"color: {quiet}; font-size: 12px;")
            header.addWidget(count)
        header.addStretch()
        column = QVBoxLayout(block)
        column.setContentsMargins(14, 10, 12, 6)
        column.addLayout(header)
        if section.text:
            column.addWidget(self._section_text(section, secondary))
        return block

    def _section_text(self, section: minutes.Section, secondary: str) -> QWidget:
        items = minutes.items(section)
        text = "".join(_item_html(item) for item in items)
        appearance = "font-size: 14px;"
        if minutes.for_analyst(section.heading):
            appearance = f"font-size: 13px; color: {secondary};"
        if len(items) >= LONG_SECTION:
            widget = SectionText(text, appearance)
            widget.anchorClicked.connect(lambda url: self._by_link(url.toString()))
            widget.highlighted.connect(lambda url: self.preview.hover(url.toString()))
        else:
            widget = self._caption(text)
            widget.setStyleSheet(appearance)
        widget.setObjectName("текст_раздела")
        return widget

    def _editing(self) -> QWidget:
        self.edit_item = QPlainTextEdit()
        self.edit_item.setFrameShape(QFrame.Shape.NoFrame)
        self.edit_item.textChanged.connect(self._edited)
        return self.edit_item

    def _edited(self) -> None:
        self._modified = True
        self._save_later.start()

    # --- state ----------------------------------------------------------------------------------------------

    def display(self, error: str = "") -> None:
        self._error_label.setText("")
        text = None if self._busy else self._read()
        exists = text is not None
        if self._busy:
            self.pages.setCurrentIndex(RUNNING)
        elif text is not None:
            self._lay_out(text)
            self._modified = False
            self._save_later.stop()
            self.pages.setCurrentIndex(VIEWING)
        else:
            recognized = (self.folder / transcript.TRANSCRIPT).exists()
            self._button.setEnabled(recognized)
            self.meeting_kind.setEnabled(recognized)
            self.meeting_kind.setCurrentIndex(max(0, self.meeting_kind.findData(kinds.meeting_kind(self.folder).name)))
            self._destination.setText(self._source_fn() if recognized else tr("Transcribe the meeting first"))
            self.pages.setCurrentIndex(EMPTY)
        self._write_manually.setEnabled(not self.file.exists())
        error = error or self._error_label.text()
        self._error_label.setText(error)
        self._error_label.setVisible(bool(error) and not exists)
        for button in (self._copy_button, self._change, self._board):
            button.setVisible(exists and not self._busy)
        self._more.setVisible(self.file.exists() and not self._busy)
        self._change.setText(tr("Edit minutes"))
        self._message_timer.stop()
        self.result.setText(error if exists else "")  # price and model are in the summary, per meeting

    def _watch_file(self) -> None:
        if self.file.exists() and str(self.file) not in self._watcher.files():
            self._watcher.addPath(str(self.file))

    def _file_changed(self, _path: str) -> None:
        """The minutes file appeared or changed outside the program: show it, unless the user is editing."""
        self._watch_file()
        if not self._busy and self.pages.currentIndex() != EDIT:
            self.display()

    def stop_watching(self) -> None:
        """The meeting closes: its folder is let go (a watched folder can't go to the Windows Recycle Bin)."""
        if paths := self._watcher.files() + self._watcher.directories():
            self._watcher.removePaths(paths)

    def assistant_asked(self) -> None:
        text = tr(
            "Request copied. Paste it to your AI assistant (Claude Desktop and others): the minutes will appear "
            "here by themselves."
        )
        self._destination.setText(text)
        self._message_timer.stop()
        self.result.setText(text)

    def busy(self, yes: bool) -> None:
        self.save()
        self._busy = yes
        self.display()

    # --- actions --------------------------------------------------------------------------------------------

    def save(self) -> bool:
        """Writes the edit to the file: while typing, when editing is done and when the window closes. False: it
        could not be written; the edit stays in the field, the reason is shown and kept in save_problem."""
        self._save_later.stop()
        text = self.edit_item.toPlainText()
        if not (self._modified and self.pages.currentIndex() == EDIT):
            return True
        if not text.strip():
            self.save_problem = tr("Enter the minutes text.")
            self._message_timer.stop()
            self.result.setText(self.save_problem)
            return False
        try:
            with transcript.locked(self.file):
                try:
                    saved = self.file.read_text(encoding="utf-8")
                except FileNotFoundError:
                    saved = None
                if saved != self._edit_base:
                    raise ValueError(tr("The minutes changed in another window. Your draft is still here."))
                written = text.rstrip() + "\n"
                if self._keep_before_edit and saved != written:
                    minutes.save_previous(self.folder)
                    self._keep_before_edit = False
                minutes.write_draft(self.folder, written)
        except (OSError, ValueError) as error:
            log.warning("minutes edit not saved: %s", error)
            self.save_problem = str(error) if isinstance(error, ValueError) else failures.text(error)
            self._message_timer.stop()
            self.result.setText(tr("Not saved: {reason}", reason=self.save_problem))
            return False
        self._edit_base = written
        self._modified, self.save_problem = False, ""
        self.result.clear()
        self.changed.emit()
        return True

    def _toggle_edit(self) -> None:
        if self.pages.currentIndex() == EDIT:
            if self.save():
                self.display()
            return
        if self.pages.currentIndex() != VIEWING or self._rendered is None:
            return
        self._start_edit(self._rendered[0])

    def _start_edit(self, text: str | None = None) -> None:
        self._edit_base = text
        self._keep_before_edit = True
        with QSignalBlocker(self.edit_item):
            self.edit_item.setPlainText(text or tr("# Minutes\n\n## Decisions\n\n## Tasks\n"))
        self.pages.setCurrentIndex(EDIT)
        self._change.show()
        self._board.setVisible(text is not None)
        self._change.setText(tr("Done"))
        self.edit_item.setFocus()

    def _history(self) -> None:
        if not self.save():
            return
        try:
            with transcript.locked(self.file):
                current = self.file.read_text(encoding="utf-8")
                versions = [
                    path.read_text(encoding="utf-8") for path in minutes.history_paths(self.folder) if path.is_file()
                ]
            if not versions:
                self._report(tr("No previous versions yet"))
                return
            dialog = QDialog(self)
            dialog.setWindowTitle(tr("Version history…"))
            dialog.resize(660, 500)
            layout = QVBoxLayout(dialog)
            choice = QComboBox()
            choice.addItems([tr("Previous version {n}", n=i + 1) for i in range(len(versions))])
            preview = QPlainTextEdit(versions[0])
            preview.setReadOnly(True)
            choice.currentIndexChanged.connect(lambda i: preview.setPlainText(versions[i]))
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
            buttons.addButton(tr("Restore this version"), QDialogButtonBox.ButtonRole.AcceptRole)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            for widget in (choice, preview, buttons):
                layout.addWidget(widget)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._start_edit(current)
                self.edit_item.setPlainText(versions[choice.currentIndex()])
                if self.save():
                    self.display()
        except (OSError, ValueError) as error:
            self._report(failures.text(error), persistent=True)

    def _review_tasks(self) -> None:
        if not self.save():
            return
        try:
            entries = tasks.review_items(self.folder)
            dialog = TaskSelection(entries, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            tasks.review(self.folder.parent, self.folder, dialog.selected(), set(entries))
        except (OSError, ValueError) as error:
            reason = str(error) if isinstance(error, ValueError) else failures.text(error)
            self._report(reason, persistent=True)
            return
        self.changed.emit()
        self._report(tr("Task selection saved"))

    def _compose(self, kind_: str) -> None:
        """The kind is saved in the meeting: it is used to write the minutes again and from the AI assistant."""
        catalog.set_(self.folder, kind=kind_)
        self.compose.emit()

    def _compose_again(self) -> None:
        names = [v.name for v in kinds.kinds()]
        row_labels = [tr(name) for name in names]
        choice, yes = QInputDialog.getItem(
            self,
            tr("Write the minutes again"),
            tr("The draft and your edits in it will be replaced with a new draft.\nMeeting type"),
            row_labels,
            names.index(kinds.meeting_kind(self.folder).name),
            False,
        )
        if yes:
            self._compose(names[row_labels.index(choice)])

    def _current_text(self) -> str | None:
        """What to copy: the edit being typed (it is saved too), otherwise the file; None when it cannot be read."""
        if self.pages.currentIndex() == EDIT:
            self.save()
            return self.edit_item.toPlainText()
        text = self._read()
        if text is None:
            self._report(self._error_label.text() or tr("No minutes yet"))
        return text

    def _copy_email(self) -> None:
        if (text := self._current_text()) is None:
            return
        QGuiApplication.clipboard().setMimeData(email_data(minutes.for_email(text)))
        self._report(tr("Email copied, paste it into your mail"))

    def _copy_for_knowledge_base(self) -> None:
        if (text := self._current_text()) is None:
            return
        QGuiApplication.clipboard().setText(minutes.for_knowledge_base(text))
        self._report(tr("Copied for the knowledge base"))

    def _save_file(self) -> None:
        """The minutes for the client as a file: the same text as the email."""
        if (text := self._current_text()) is None:
            return
        document = export.minutes_document(text, catalog.display_title(self.folder))
        if said := export_dialog.save_as(self, document, export.file_name(tr("Протокол"), self.folder)):
            self._report(said)

    def _report(self, text: str, *, persistent: bool = False) -> None:
        self._message_timer.stop()
        self.result.setText(text)
        if not persistent:
            self._message_timer.start()

    def scroll_position(self) -> int:
        return self._paging.verticalScrollBar().value() if self._rendered else 0

    def restore_scroll(self, value: int) -> None:
        if self._rendered:
            bar = self._paging.verticalScrollBar()
            QTimer.singleShot(0, bar, lambda: bar.setValue(value))

    def _by_link(self, address: str) -> None:
        self.preview.dismiss()
        second = address.removeprefix("#")
        if second.isdigit():
            self.to_place.emit(float(second))


class TaskSelection(QDialog):
    def __init__(self, entries: dict[str, tuple[str, str, bool]], parent: QWidget):
        super().__init__(parent)
        self.setWindowTitle(tr("Select tasks"))
        self.resize(620, 440)
        self.list_ = QListWidget()
        self.list_.setWordWrap(True)
        for key, (heading, text, selected) in entries.items():
            item = QListWidgetItem(f"{text}\n{heading}", self.list_)
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setCheckState(Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
        label = style.caption(tr("Check the items to show on the board."))
        if not entries:
            label.setText(tr("There are no items to add from this protocol."))
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(label)
        layout.addWidget(self.list_, 1)
        layout.addWidget(box)

    def selected(self) -> set[str]:
        return {
            item.data(Qt.ItemDataRole.UserRole)
            for index in range(self.list_.count())
            if (item := self.list_.item(index)).checkState() == Qt.CheckState.Checked
        }


class InstructionDialog(QDialog):
    """Minutes instructions: what and how the model should write. "Restore default" brings back the program's
    instruction."""

    def __init__(self, parent_: QWidget | None = None, *, video: bool = False):
        super().__init__(parent_)
        self.default = video_guide.DEFAULT if video else minutes.DEFAULT_INSTRUCTION
        self.setWindowTitle(
            tr("Video guide instructions") if video else tr("Minutes instructions - {name}", name=style.NAME)
        )
        self.resize(820, 640)
        self.text = QPlainTextEdit(minutes.instruction(self.default))
        default_text = QPushButton(tr("Restore default"))
        default_text.setAutoDefault(False)
        default_text.clicked.connect(self._restore)
        cancel, save = QPushButton(tr("Cancel")), QPushButton(tr("Save"))
        save.setObjectName("главная")
        cancel.clicked.connect(self.reject)
        save.clicked.connect(self.accept)
        bottom = QHBoxLayout()
        bottom.addWidget(default_text)
        bottom.addStretch()
        bottom.addWidget(cancel)
        bottom.addWidget(save)
        column = QVBoxLayout(self)
        column.addWidget(self.text, 1)
        column.addLayout(bottom)
        self.setStyleSheet(style.window_style())

    def _restore(self) -> None:
        try:
            self.text.setPlainText(self.default.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as error:
            style.ask(self, self.windowTitle(), failures.text(error), warning=True)

    def accept(self) -> None:
        try:
            minutes.set_instruction(self.text.toPlainText(), self.default)
        except (OSError, UnicodeError) as error:
            style.ask(self, self.windowTitle(), failures.text(error), warning=True)
            return
        super().accept()
