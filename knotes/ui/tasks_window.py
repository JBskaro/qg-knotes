# SPDX-License-Identifier: GPL-3.0-only
"""Project and global task boards."""

import datetime
import logging
import pathlib
from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QCursor, QKeyEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from knotes import catalog, failures, meeting_list, projects, tasks, language
from knotes.ui import board_filters, board_style, style
from knotes.ui.background import run_in_background
from knotes.ui.board_card import CardLook
from knotes.ui.board_columns import COLUMN_WIDTH, ColumnTitle, TaskColumn, column_header
from knotes.ui.board_fields import AddField
from knotes.ui.board_icons import column_options, priority_options, state_options, state_sign, tone
from knotes.ui.board_labels import LabelActions, ask_label, labels_menu, toggled_labels
from knotes.ui.board_menus import choice_menu, due_calendar, due_menu
from knotes.ui.board_panel import TaskPanel
from knotes.ui.board_settings import COLUMNS, LABELS, BoardSettings
from knotes.ui.board_writes import delete_task, safely

log = logging.getLogger(__name__)
SHOWN = 50  # cards a "done" column shows at first and adds with each "Show more"


class TasksWindow(QWidget):
    """Read cards off the GUI thread and render only the visible batch in each column."""

    selected_task = Signal(str)
    open_place = Signal(pathlib.Path, float)
    search_hint_changed = Signal(str)  # the board's own project button changed what it searches

    def __init__(
        self,
        recordings: pathlib.Path,
        projects_: tuple[Sequence[str], dict[str, dict]],
        project: str | None = None,
        *,
        meetings: list[catalog.Meeting] | None = None,
        pool: QThreadPool | None = None,
    ):
        super().__init__()
        self._pool, self._read_number = pool, 0
        self._restore = {}
        self._target = ""
        self._loaded = False
        self.recordings, self.project = recordings, project
        self._projects_list, self._project_looks = list(projects_[0]), projects_[1]
        self._cards: list[tasks.Task] = []
        self._meetings: list[catalog.Meeting] | None = None  # an edit on the board does not change the meetings
        self._labels: list[tasks.Label] = []
        self._marks: dict[str, str] = {}  # board of all projects: card key -> its project column
        self._column_list: list[projects.Column] = list(projects.BASE_COLUMNS)
        self._shown: dict[str, int] = {}  # how many cards a "done" column shows, by column key
        self._project_button = QPushButton()
        self._project_button.setObjectName("отбор")
        self.filters = board_filters.filter_buttons()
        for button in self.filters.values():
            button.selected.connect(lambda _val: self._lay_out())
        self._query = ""  # typed in the top bar of the meetings window
        self._search_delay = QTimer(self, singleShot=True, interval=250)
        self._search_delay.timeout.connect(self._lay_out)
        self.settings_button = QPushButton(language.tr("Set up the board"))
        self.settings_button.clicked.connect(lambda: self.open_settings(COLUMNS))
        self.archive = QPushButton(language.tr("Архив"))
        self.archive.setObjectName("отбор")
        self.archive.setCheckable(True)
        self.archive.setToolTip(language.tr("Show archived cards"))
        self.archive.toggled.connect(self._show_archive)
        self.columns: dict[str, TaskColumn] = {}
        self._counters: dict[str, QLabel] = {}
        self._signs: dict[str, QLabel] = {}
        self._titles: dict[str, ColumnTitle] = {}
        self.adding: dict[str, AddField] = {}
        self._more: dict[str, QPushButton] = {}
        self._row = QHBoxLayout()
        self.panel = TaskPanel(recordings)
        self._edited = ""  # the card edited from the board: the panel takes it fresh after the redraw
        self._refresh_later = QTimer(self, singleShot=True, interval=0)  # after a click or menu, not during it
        self._refresh_later.timeout.connect(self._refresh)
        self._saved_cards: dict[str, tasks.Task] = {}
        self._show_saved_later = QTimer(self, singleShot=True, interval=0)
        self._show_saved_later.timeout.connect(self._show_saved)
        self._board_changed_later = QTimer(self, singleShot=True, interval=0)  # not while a header field is finishing
        self._board_changed_later.timeout.connect(self._board_changed)
        self._connect_signals()
        self._build()
        self.repaint_theme()
        self._pick_project(project, meetings=meetings)

    def _connect_signals(self) -> None:
        self.panel.saved.connect(self._card_saved)
        self.panel.removed.connect(self._refresh_later.start)
        self.panel.gone.connect(self._card_gone)
        self.panel.closed.connect(self._mark_open)
        self.panel.open_place.connect(self.open_place)
        self.panel.configure_labels.connect(self.configure_labels)

    def _build(self) -> None:
        add = QPushButton(language.tr("+  Task"))
        add.clicked.connect(self.new_task)
        top = QHBoxLayout()
        top.setSpacing(6)
        for widget in (self._project_button, *self.filters.values(), self.archive):
            top.addWidget(widget)
        top.addStretch()
        self._loading = QLabel(language.tr("Loading tasks…"))
        self._loading.hide()
        top.addWidget(self._loading)
        top.addWidget(self.settings_button)
        top.addWidget(add)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(8)
        holder = QWidget()
        holder.setObjectName("доска")
        holder.setLayout(self._row)
        scroll_area = QScrollArea()  # many project columns scroll sideways, the card panel stays
        scroll_area.setObjectName("доска")
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_area.setWidget(holder)
        board = QHBoxLayout()
        board.setSpacing(8)
        board.addWidget(scroll_area, 1)
        board.addWidget(self.panel)
        column = QVBoxLayout(self)
        column.setContentsMargins(16, 12, 16, 16)
        column.setSpacing(10)
        column.addLayout(top)
        column.addLayout(board, 1)

    def _set_columns(self) -> None:
        """The columns of the chosen board: the project's own, the three bases on the board of all projects."""
        self._column_list = (
            list(projects.BASE_COLUMNS) if self.project is None else projects.columns(self.recordings, self.project)
        )
        style.empty(self._row)
        self.columns, self._counters, self._signs, self._titles, self.adding, self._more = {}, {}, {}, {}, {}, {}
        for column in self._column_list:
            self._row.addWidget(self._column_block(column), 1)
        self.panel.set_columns(None if self.project is None else self._column_list)
        self._show_archive(self.archive.isChecked())

    def _column_block(self, column: projects.Column) -> QFrame:
        key = column.key
        col = TaskColumn(column)
        col.moved_item.connect(self._move)
        col.menu.connect(lambda task, where: self._task_menu(task).exec(where))
        col.open_card.connect(self.open_task)
        col.delete_requested.connect(self._delete)
        col.open_place.connect(self.open_place)
        field = AddField(key, language.tr("+  Add task"))
        field.add.connect(self._quick_add)
        more = QPushButton()
        more.setObjectName("еще")
        more.clicked.connect(lambda: self._show_more(key))
        more.hide()
        self.columns[key], self.adding[key], self._more[key] = col, field, more
        header = column_header(column, None if self.project is None else lambda name: self._rename_column(key, name))
        self._signs[key], self._titles[key], self._counters[key] = header.sign, header.title, header.counter
        block = style.layer(header.widget, col, more, field, padding=6)
        block.setMinimumWidth(COLUMN_WIDTH)
        return block

    def _rename_column(self, key: str, name: str) -> None:
        project = self.project or ""
        self._change_columns(lambda: projects.rename_column(self.recordings, project, key, name))

    def board_settings(self, tab: str = COLUMNS) -> BoardSettings:
        """The board settings on the project of the board, the first project on the board of all projects; every
        change they write builds the board again."""
        project = self.project if self.project is not None else next(iter(self._projects_list), "")
        dialog = BoardSettings(self, self.recordings, (self._projects_list, self._project_looks), project, tab)
        dialog.changed.connect(self._board_changed_later.start)
        return dialog

    def open_settings(self, tab: str) -> None:
        self.panel.save()
        self.board_settings(tab).exec()

    def configure_labels(self) -> None:
        self.open_settings(LABELS)

    def _change_columns(self, action: Callable[[], object]) -> None:
        self.panel.save()
        if safely(self, action):
            self._board_changed_later.start()

    def _board_changed(self) -> None:
        """The columns or labels changed: the board is built again, the card open in the panel is taken fresh (it
        may have moved with a deleted column or lost a deleted label)."""
        self._set_columns()
        self._edited = self.panel.key()
        self._refresh()

    def repaint_theme(self) -> None:
        self.setStyleSheet(board_style.sheet())
        self.settings_button.setIcon(style.icon(style.SETTINGS, tone()))
        for key, sign in self._signs.items():
            sign.setPixmap(state_sign(self.columns[key].column.base, tone()))
        self.panel.repaint_theme()
        self._refresh_filters()
        self._lay_out()

    def _pick_project(self, project: str | None, *, meetings: list[catalog.Meeting] | None = None) -> None:
        self.panel.close_view()
        if not self.panel.isHidden():  # the card was not saved: the panel stays until closed again
            return
        self._loaded = False
        self.project, self._meetings, self._shown = project, meetings, {}
        name = language.tr("All projects") if project is None else project or language.tr("No project")
        self._project_button.setText(style.menu_text(name))
        heading = language.tr("Tasks") if project is None else language.tr("Tasks - {project}", project=name)
        self.window().setWindowTitle(f"{heading} - {style.NAME}")
        self.search_hint_changed.emit(self.search_hint)
        self._set_columns()
        self.display(reread=False, background=True)

    def display(self, reread: bool = True, *, background: bool = False) -> None:
        self._read_number += 1
        number, project = self._read_number, self.project
        meetings = None if reread else self._meetings
        root = self.recordings

        def read() -> tuple:
            rows = catalog.list_(root) if meetings is None else meetings
            cards = tasks.tasks(root, project, rows)
            marks = tasks.column_marks(root, cards) if project is None else {}
            return rows, cards, tasks.labels(root), marks

        def received(result: object) -> None:
            if number != self._read_number:
                return
            self._loading.hide()
            self.setEnabled(True)
            if isinstance(result, Exception):
                self._meetings, self._cards, self._labels, self._marks = [], [], [], {}
                self._display_cards()
                style.ask(self, language.tr("Tasks"), failures.text(result), warning=True)
                return
            unchanged = self._loaded and result[1:] == (self._cards, self._labels, self._marks)
            self._loaded = True
            self._meetings, self._cards, self._labels, self._marks = result
            self._projects_list = catalog.projects(self._meetings, self._projects_list)
            self._project_menu(project)
            if not unchanged:
                self._display_cards()
            if self._restore:
                self._restore_view()
            if self._target:
                self.locate(self._target)

        if background and self._pool is not None:
            self._loading.show()
            self.setEnabled(False)
            run_in_background(self._pool, read, received)
        else:
            try:
                result = read()
            except OSError as error:
                result = error
            received(result)

    def _project_menu(self, project: str | None) -> None:
        previous = self._project_button.menu()
        self._project_button.setMenu(
            style.projects_menu(self, self._projects_list, self._project_looks, project, self._pick_project)
        )
        if previous:
            previous.deleteLater()

    def restore_state(self, state: dict) -> None:
        self._restore = state
        if self._loaded:
            self._restore_view()

    def view_state(self) -> dict:
        return dict(
            project=self.project,
            archive=self.archive.isChecked(),
            card=self.panel.key(),
            filters={key: button.value for key, button in self.filters.items()},
            scroll={key: col.verticalScrollBar().value() for key, col in self.columns.items()},
        )

    def _restore_view(self) -> None:
        state, self._restore = self._restore, {}
        filters, scroll = state.get("filters"), state.get("scroll")
        if isinstance(filters, dict):
            for key, button in self.filters.items():
                if isinstance(filters.get(key), str):
                    button.value = filters[key]
            self._refresh_filters()
        self.archive.setChecked(state.get("archive") is True)
        self._lay_out()
        if isinstance(scroll, dict):
            for key, col in self.columns.items():
                if type(value := scroll.get(key)) is int and 0 <= value < 2**31:
                    col.verticalScrollBar().setValue(value)
        card = next((c for c in self._cards if c.key == state.get("card")), None)
        if card and not self._target:
            self.open_task(card)

    def resume(self, project: str | None, meetings: list[catalog.Meeting] | None) -> None:
        if project is not None and project != self.project:
            self._pick_project(project, meetings=meetings)
        else:
            self._meetings = meetings
            self.display(reread=False, background=True)

    def locate(self, key: str) -> None:
        self._target = key
        if self.project is not None:
            self._pick_project(None, meetings=self._meetings)
            return
        if not self.isEnabled():
            return
        self._target = ""
        task = next((t for t in self._cards if t.key == key), None)
        if task:
            self.open_task(task)

    def _display_cards(self) -> None:
        opened = self.panel.task
        if opened is not None and not self.panel.isHidden() and all(z.key != opened.key for z in self._cards):
            self.panel.discard()
            self._card_gone(opened)
        self._refresh_filters()
        self.panel.set_labels(self._labels)
        self._lay_out()

    def _refresh_filters(self) -> None:
        board_filters.set_variants(self.filters, self._cards, self._labels)

    @property
    def search_hint(self) -> str:
        if self.project is None:
            return language.tr("Search all tasks  Ctrl+F")
        if not self.project:
            return language.tr("Search tasks without a project  Ctrl+F")
        return language.tr("Search tasks of project {project}  Ctrl+F", project=self.project)

    def search(self, query: str) -> None:
        """The query from the top bar; the cards are laid out again once typing pauses."""
        if self._query != query:
            self._query = query
            self._search_delay.start()

    def _filter(self) -> tasks.Filter:
        return board_filters.chosen(self.filters, self._query, self.archive.isChecked())

    def _place_of(self, task: tasks.Task) -> str:
        """The column key of a card: its project column, on the board of all projects its state."""
        return task.status if self.project is None else task.column

    def _cards_of(self, key: str, list_: list[tasks.Task], today: datetime.date) -> list[tasks.Task]:
        return tasks.in_order([z for z in list_ if self._place_of(z) == key], today)

    def _limit(self, key: str) -> int | None:
        return self._shown.get(key, SHOWN)

    def _card_look(self, today: datetime.date) -> CardLook:
        return CardLook(today, {m.name: m.color for m in self._labels}, self.panel.key(), self._marks)

    def _lay_out(self, only: str = "") -> None:
        """Filtered cards into the columns: those without a place set by hand first (overdue on top, then by due
        date, newer above), then the rest as they were rearranged."""
        today = datetime.date.today()
        visible = {z.key for z in tasks.pick_out(self._cards, self._filter(), today)}
        look = self._card_look(today)
        found = meeting_list.search_pattern(self._query.strip()) if self._query.strip() else None
        for key, col in self.columns.items():
            if only and key != only:
                continue
            whole = self._cards_of(key, self._cards, today)
            count = sum(z.key in visible for z in whole)
            rest = count - col.set_(whole, look, visible, self._limit(key))
            col.light_up(found)
            self._counters[key].setText(str(count))
            self._more[key].setVisible(rest > 0)
            self._more[key].setText(language.tr("Show more ({n})", n=rest))

    def _show_more(self, key: str) -> None:
        self._shown[key] = self._shown.get(key, SHOWN) + SHOWN
        self._lay_out(key)

    def _show_archive(self, on: bool) -> None:
        for field in self.adding.values():
            field.setHidden(on)
        self._lay_out()

    def _mark_open(self) -> None:
        for col in self.columns.values():
            col.mark(self.panel.key())

    def _card_saved(self, task: tasks.Task) -> None:
        """The panel wrote the card: it is drawn once the click or menu has finished."""
        self._saved_cards[task.key] = task
        self._show_saved_later.start()

    def _show_saved(self) -> None:
        """The board is not read again: the saved cards replace theirs, and a column draws only the cards that
        changed, unless the order changed."""
        saved, self._saved_cards = self._saved_cards, {}
        known = {z.key for z in self._cards}
        self._cards = [saved.get(z.key, z) for z in self._cards] + [z for k, z in saved.items() if k not in known]
        labels = tasks.labels(self.recordings)
        if labels != self._labels:
            self._labels = labels
            self.panel.set_labels(labels)
        self._refresh_filters()
        self._lay_out()

    def _card_gone(self, task: tasks.Task) -> None:
        """The card open in the panel is no longer on the board: the panel is closed and its edits are not written
        to nowhere."""
        style.ask(
            self,
            language.tr("Tasks"),
            language.tr(
                "The card “{text}” is no longer on the board: its minutes were written again without it. The card "
                "panel is closed.",
                text=task.text,
            ),
            warning=True,
        )
        self._refresh_later.start()

    def _refresh(self) -> None:
        """After an edit from the board: the cards again, without the meeting list; the card open in the panel too."""
        key, self._edited = self._edited, ""
        self.display(reread=False)
        fresh = next((z for z in self._cards if z.key == key), None) if key else None
        if fresh is not None and self.panel.key() == key:
            self.panel.show_card(fresh, tasks.assignees(self._cards), self._labels)

    def open_task(self, task: tasks.Task) -> None:
        if self.panel.show_card(task, tasks.assignees(self._cards), self._labels):
            self.selected_task.emit("task:" + task.key)
            self._mark_open()

    def new_task(self) -> None:
        self.panel.show_card(None, tasks.assignees(self._cards), self._labels, self.project or "")
        self._mark_open()

    def _after_edit(self, key: str) -> None:
        """Redraws the board once the click or menu has finished; the card open in the panel too."""
        self._edited = key
        self._refresh_later.start()

    def _edit(self, task: tasks.Task, edit_item: tasks.Edit) -> None:
        self.panel.save()
        safely(self, lambda: tasks.edit(self.recordings, task.key, edit_item))
        self._after_edit(task.key)

    def _move(self, key: str, column_key: str, place: int) -> None:
        """Puts the card into the column at the place among the shown cards; the order is counted over the whole
        column, with the cards a filter or "Show more" hides, so they keep their places."""
        shown = self.columns[column_key].keys()
        if key in shown and place in (shown.index(key), shown.index(key) + 1):
            return
        before = next((k for k in shown[place:] if k != key), None)
        after = next((k for k in reversed(shown[:place]) if k != key), None)
        column = self.columns[column_key].column
        whole = [z.key for z in self._cards_of(column_key, self._cards, datetime.date.today())]
        keys = tasks.placed(whole, key, before, after)
        self.panel.save()
        safely(
            self,
            lambda: tasks.reorder(self.recordings, column.base, keys, None if self.project is None else column.key),
        )
        self._after_edit(key)

    def _quick_add(self, text: str, key: str) -> None:
        """A task from the line at the bottom of a column goes to its end; the assignee, label and priority filters
        are applied to it. The line is cleared once the task is written."""
        filter_, column = self._filter(), self.columns[key].column
        whole = [z for z in self._cards if self._place_of(z) == key]
        places = [z.order for z in whole if z.order is not None]
        edit_item = tasks.Edit(
            who=filter_.who,
            labels=(filter_.label,) if filter_.label else None,
            priority=filter_.priority,
            status=column.base,
            order=max(places, default=-1) + 1,
            column=None if self.project is None else key,
        )
        if not safely(self, lambda: tasks.add(self.recordings, text, self.project or "", edit_item)):
            return
        self.adding[key].clear()
        self._shown[key] = max(self._shown.get(key, SHOWN), len(whole) + 1)  # the new card at the end is shown
        self.display(reread=False)
        self.columns[key].scrollToBottom()

    def _delete(self, task: tasks.Task) -> None:
        if delete_task(self, self.recordings, task):
            self._saved_cards.pop(task.key, None)
            if self.panel.key() == task.key:
                self.panel.discard()
            self._after_edit(task.key)

    def _status_menu(self, menu: QMenu, task: tasks.Task) -> None:
        """The columns of the project board, on the board of all projects the three states."""
        if self.project is None:
            choice_menu(menu, state_options(), task.status, lambda s: self._edit(task, tasks.Edit(status=s)))
            return
        bases = {c.key: c.base for c in self._column_list}
        choice_menu(
            menu,
            column_options(self._column_list),
            task.column,
            lambda k: self._edit(task, tasks.Edit(status=bases[k], column=k)),
        )

    def _task_menu(self, task: tasks.Task) -> QMenu:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        def edit(**fields: object) -> None:
            self._edit(task, tasks.Edit(**fields))

        menu.addAction(language.tr("Open card"), lambda: self.open_task(task))
        menu.addSeparator()
        self._status_menu(menu.addMenu(language.tr("Status")), task)
        choice_menu(
            menu.addMenu(language.tr("Priority")), priority_options(), task.priority, lambda p: edit(priority=p)
        )
        labels_menu(
            menu.addMenu(language.tr("Labels")),
            self._labels,
            task.labels,
            LabelActions(
                lambda name: edit(labels=toggled_labels(task.labels, name)),
                lambda: self._new_label(task),
                self.configure_labels,
            ),
        )
        due_menu(
            menu.addMenu(language.tr("Due date")),
            task.due,
            lambda due: edit(due=due or tasks.NO_DUE),
            lambda: self._pick_day(task),
        )
        who = choice_menu(
            menu.addMenu(language.tr("Assignee")),
            [("", language.tr("Unassigned"), None), *((i, i, None) for i in tasks.assignees(self._cards))],
            task.who,
            lambda i: edit(who=i),
        )
        who.addSeparator()
        who.addAction(language.tr("Someone else…"), lambda: self._other_assignee(task))
        menu.addSeparator()
        if task.origin.folder is not None:
            menu.addAction(
                language.tr("Open the meeting at this point"),
                lambda: self.open_place.emit(task.origin.folder, float(task.origin.second or 0)),
            )
        menu.addAction(
            language.tr("Restore from archive") if task.archive else language.tr("В архив"),
            lambda: edit(archive=not task.archive),
        )
        menu.addAction(language.tr("Delete…"), lambda: self._delete(task))
        return menu

    def _new_label(self, task: tasks.Task) -> None:
        if (name := ask_label(self)) and name not in task.labels:
            self._edit(task, tasks.Edit(labels=(*task.labels, name)))

    def _other_assignee(self, task: tasks.Task) -> None:
        name, yes = QInputDialog.getText(self, language.tr("Assignee"), language.tr("Who does it"), text=task.who)
        if yes:
            self._edit(task, tasks.Edit(who=name))

    def _pick_day(self, task: tasks.Task) -> None:
        """A calendar popup at the pointer; the chosen day goes straight into the card."""

        def selected(day: datetime.date) -> None:
            calendar.close()
            self._edit(task, tasks.Edit(due=day))

        calendar = due_calendar(task.due, selected)
        calendar.setParent(self, Qt.WindowType.Popup)
        calendar.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        calendar.move(QCursor.pos())
        calendar.show()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Esc anywhere on the page closes the card panel."""
        if event.key() == Qt.Key.Key_Escape and not self.panel.isHidden():
            self.panel.close_view()
        else:
            super().keyPressEvent(event)

    def can_close(self) -> bool:
        self.panel.save()
        return not self.panel.save_failed()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._search_delay.isActive():
            self._search_delay.stop()
            self._lay_out()
        self._read_number += 1
        self.panel.save()
        super().closeEvent(event)
