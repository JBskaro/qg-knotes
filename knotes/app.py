# SPDX-License-Identifier: GPL-3.0-only
"""The QG Knotes app (package knotes): tray icon, recording bar, meetings window, settings, tips.

The app ties the parts together: the recording session (ui.recording_session), the background jobs on meetings
(meeting_jobs), the updates (update_flow), the meetings window and the toasts. Recording and speech recognition run
in background threads; windows get their results through signals.
"""

import dataclasses
import datetime
import logging
import os
import pathlib
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QLibraryInfo, QLocale, QLockFile, QObject, Qt, QThreadPool, QTimer, QTranslator, Signal
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from knotes import (
    activity,
    calendar_reminder,
    detector,
    catalog,
    failures,
    ics_calendar,
    instance,
    journal,
    local_engine,
    media_archive,
    minutes,
    providers,
    transcript,
    system,
    language,
    meeting_jobs,
    meeting_list,
    settings_changes,
    update_flow,
    video_guide,
    updates,
)
from knotes import settings, privacy, guide_exchange
from knotes import recognition
from knotes.hotkey import Hotkey
from knotes.recording import Recording
from knotes.ui import tour, guide_preview
from knotes.ui import style
from knotes.ui.meetings_window import MeetingsWindow
from knotes.ui.background import run_in_background
from knotes.ui.toast import Toast
from knotes.ui.workspace import Workspace
from knotes.ui.meeting_view import MINUTES, NOTES, TRANSCRIPT, MeetingView
from knotes.ui.recording_session import Host, RecordingSession
from knotes.language import tr
from knotes.meeting_list import Busy

if TYPE_CHECKING:  # the sections and the setup load when first opened: a start does not wait for them
    from knotes.ui.setup_wizard import SetupWizard

log = logging.getLogger(__name__)
WAIT_RECORDING_MS = 60_000  # on exit: how long the recording may take to be saved
WAIT_BACKGROUND_S = 5  # after the windows close: how long recognition and minutes may take to finish
CLEANUP_MS = 6 * 3600 * 1000  # how often to check whether old audio is due for deletion
WAIT_ANSWER_S = 300  # "Send for transcription?" stays longer than a usual toast
UPDATES_AFTER_MS = 5_000
UPDATE_TIMER_MS = 60_000
SCHEMES = {"светлая": Qt.ColorScheme.Light, "темная": Qt.ColorScheme.Dark}


class App(QObject):
    _error_arrived = Signal(object)  # an uncaught error, from any thread

    def __init__(self, on_autostart: bool):
        super().__init__()
        self.settings, self._settings_problem = settings.read()
        self.on_autostart = on_autostart
        self._toasts: list[Toast] = []
        self._last_error: tuple[str, float] | None = None
        self.detector = detector.Detector(self.settings.meeting_apps, system.custom_exe())
        self.reminder = calendar_reminder.Reminder()
        self._calendar_reading = False
        self.jobs = meeting_jobs.Jobs()
        self._guides: set[pathlib.Path] = set()
        self.list_pool = QThreadPool()  # the meeting list is read off the window thread, one reading at a time
        self.list_pool.setMaxThreadCount(1)
        self._reading, self._read_again = False, False
        self._list_cache: tuple[pathlib.Path, list[catalog.Meeting]] | None = None
        self.window = MeetingsWindow()
        self._use_history()
        self.tray = QSystemTrayIcon(style.tray_icon(False))
        self.session = RecordingSession(
            Host(lambda: self.settings, self.notify, self._shortcuts, self._projects, self._notes_saved), self.jobs.busy
        )
        self.updates = update_flow.Updates(self._busy)
        self._available_update: updates.Release | None = None
        self.key_seq = Hotkey(int(self.window.winId()), 1, self.session.toggle)
        self.mark_hotkey = Hotkey(int(self.window.winId()), 2, self.session.mark)
        self.notes_hotkey = Hotkey(int(self.window.winId()), 3, self.session.note)
        self._transcript_windows: dict[pathlib.Path, MeetingView] = {}
        self._meeting_tab = MINUTES  # the tab the open meeting shows: the next one opens on it, until the exit
        self._tips: tour.Tour | None = None  # tips of the meetings window while they are shown
        self._wizard: SetupWizard | None = None
        self.lock: QLockFile | None = None  # this copy is the running one; let go once it has exited
        self.server: instance.Server | None = None  # commands of the copies started later
        self._quitting = self._quit_done = self._asking = False
        self._set_up = False  # the setup was finished: recognition is chosen, the tips do not send to it
        self.workspace = Workspace(self)
        self.window.close_side = self.workspace.close_side
        self._connect_signals()

    @property
    def recording(self) -> Recording | None:
        """The recording going on now: the exit, the restart and the update wait for it."""
        return self.session.recording

    @property
    def busy_items(self) -> dict[pathlib.Path, Busy]:
        """What the program is doing with each meeting now."""
        return self.jobs.busy

    @property
    def minutes_list(self) -> set[pathlib.Path]:
        """Meetings whose minutes are being written now."""
        return self.jobs.minutes

    def _busy(self) -> bool:
        return bool(self.recording or self.busy_items or self.minutes_list or self._guides)

    def _connect_signals(self) -> None:
        self.window.activity_button.retry.connect(self._retry)
        self.window.activity_button.open_result.connect(self._open_result)
        self.window.library.connect(self.open_library)
        self._error_arrived.connect(self._show_error)
        journal.listen(self._error_arrived.emit)
        self._connect_work()
        self.window.start_recording.connect(self.session.toggle)
        self.window.transcribe.connect(self.transcribe_files)
        self.window.recognize.connect(self.recognize_selected)
        self.window.open_meeting.connect(self.open_meeting)
        self.window.active_guides = self._guides
        self.window.guide_requested.connect(self._compose_videos)
        self.window.config.connect(self.open_settings)
        self.window.speech_settings.connect(lambda: self.open_settings_section("распознавание"))
        self.window.help_page.connect(self.open_help)
        self.window.notebook.connect(self.open_notebook)
        self.window.summary.connect(self.open_summary)
        self.window.tasks.connect(self.open_tasks)
        self.window.open_notes.connect(self._open_notes)
        self.window.search_hit.connect(self._open_search_hit)
        self.window.find_notes.connect(self._find_notes)
        self.window.notice.connect(self.notify)
        self.window.projects_changed.connect(
            lambda projects: self.apply_settings(dataclasses.replace(self.settings, projects=projects))
        )
        self.window.changed.connect(lambda: self._refresh_window(always=True))
        self.window.in_sight.connect(lambda: self._refresh_window(always=True))
        self.window.project_looks_changed.connect(
            lambda kind: self.apply_settings(dataclasses.replace(self.settings, project_looks=kind))
        )
        self.window.layout_changed.connect(self._save_layout)
        self.window.set_layout(self.settings.window_layout)
        self.tray.activated.connect(self._tray_activated)
        self.tray.setContextMenu(self._menu())
        self._timers = [
            self._timer(200, self.session.tick),
            self._timer(detector.POLL_S * 1000, self._poll_detector),
            self._timer(calendar_reminder.POLL_S * 1000, self._poll_calendar),
            self._timer(5000, self._refresh_window),
            self._timer(CLEANUP_MS, self._clear_audio),
        ]

    def _connect_work(self) -> None:
        """The recording, the background jobs and the updates report here; the windows and the toasts show it."""
        self.session.running.connect(self._recording_shown)
        self.session.ticked.connect(self._recording_ticked)
        self.session.ended.connect(self._recording_ended)
        self.session.changed.connect(self._refresh_window)
        self.session.bar_changed.connect(self._arrange)
        self.jobs.transcribed.connect(self._recognition_result)
        self.jobs.restored.connect(self._restored)
        self.jobs.minutes_written.connect(self._minutes_result)
        self.jobs.progress_shown.connect(self.window.show_progress)
        self.updates.notice.connect(self.notify)
        self.updates.offered.connect(self._offer_update)
        self.updates.current.connect(self._clear_update)
        self.window.update_requested.connect(self._confirm_update)
        self.updates.downloading.connect(self.window.update_button.downloading)
        self.updates.progress.connect(self.window.update_button.progress)
        self.updates.started.connect(self.quit_app)

    def _timer(self, ms: int, action: object) -> QTimer:
        timer = QTimer(self)
        timer.timeout.connect(action)
        timer.start(ms)
        return timer

    def _menu(self) -> QMenu:
        menu = QMenu()
        self._record_action = menu.addAction(tr("Start recording"), self.session.toggle)
        font = self._record_action.font()
        font.setBold(True)
        self._record_action.setFont(font)
        menu.addSeparator()
        menu.addAction(tr("Заметки встречи"), self.session.note)
        menu.addAction(tr("Transcribe a file…"), self.window.pick_files)
        menu.addAction(tr("Список встреч"), self.show_window)
        menu.addAction(tr("Tasks"), lambda: self.open_tasks(None))
        menu.addAction(tr("Summary"), self.open_summary)
        menu.addAction(tr("Settings"), self.open_settings)
        menu.addAction(tr("Проверить обновления"), lambda: self.check_updates(manual=True))
        menu.addAction(tr("Help"), self.open_help)
        menu.addSeparator()
        menu.addAction(QAction(tr("Exit"), menu, triggered=self.quit_app))
        return menu

    def startup(self) -> None:
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._repaint_theme)
        self._apply_theme()
        self._repaint_theme()
        for key_seq in (self.key_seq, self.mark_hotkey, self.notes_hotkey):
            QApplication.instance().installNativeEventFilter(key_seq)
        hotkey_ok = self.key_seq.enable(self.settings.hotkey)
        self._enable_other_hotkeys(self.settings)
        self._clear_audio()
        self.tray.setToolTip(tr("{name} - not recording", name=style.NAME))
        self.tray.show()
        if not self.on_autostart:
            how = (
                tr(
                    'To start recording, press {key_seq} or choose "Start recording" from the icon next to the clock',
                    key_seq=self.settings.hotkey,
                )
                if hotkey_ok and self.settings.hotkey
                else tr('To start recording, choose "Start recording" from the icon next to the clock')
            )
            self.notify(tr("{name} is running", name=style.NAME), how)
        if not hotkey_ok:
            self.notify(
                tr("Shortcut isn't working"),
                tr(
                    "Shortcut {key_seq} is used by another app. Choose a different one in Settings.",
                    key_seq=self.settings.hotkey,
                ),
            )
        if self._settings_problem:
            self.notify(tr("Settings reset"), self._settings_problem)
        self.restore_interrupted()
        if not self.on_autostart:
            self._first_run()
        if updates.frozen():
            updates.cleanup()
        QTimer.singleShot(UPDATES_AFTER_MS, self.check_updates)
        self._timers.append(self._timer(UPDATE_TIMER_MS, self.check_updates))

    # --- updates ------------------------------------------------------------------------------------------------

    def check_updates(self, manual: bool = False) -> None:
        self.updates.check(self.settings, manual)

    def _offer_update(self, release: updates.Release, manual: bool) -> None:
        self._available_update = release
        self.window.show_update(release.version)
        if manual:
            self.show_window()
            self._confirm_update()

    def _clear_update(self) -> None:
        self._available_update = None
        self.window.show_update("")

    def _confirm_update(self) -> None:
        release = self._available_update
        if release is None or not self.window.update_button.isEnabled():
            return
        confirmed = style.confirm(
            self.window,
            tr("Update available"),
            tr("Install version {version}? The app will restart after downloading.", version=release.version),
            tr("Update"),
            notes=release.notes,
        )
        if confirmed and self._available_update == release:
            self.updates.install(release)

    # --- first run ----------------------------------------------------------------------------------------------

    def _first_run(self) -> None:
        """A new install opens the window with the setup, then its tips; each is shown once."""
        if "мастер" not in self.settings.tips_shown:
            self.show_window()
            QTimer.singleShot(0, self.show_wizard)
        elif "окно" not in self.settings.tips_shown:
            self.show_window()
            QTimer.singleShot(0, self.show_tips)

    def show_wizard(self) -> None:
        """The setup over the meetings window: sound, recognition, a test recording."""
        if self._wizard is not None:
            self._wizard.raise_()
            return
        from knotes.ui.setup_wizard import SetupWizard  # noqa: PLC0415 - loaded when first opened

        self._wizard = SetupWizard(self.settings, self.window)
        self._wizard.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._wizard.changed.connect(self._changes_of(self.settings))
        self._wizard.closed.connect(self._wizard_closed)
        self._wizard.open()

    def _wizard_closed(self, how: str) -> None:
        self._wizard = None
        self._set_up = self._set_up or how == "done"
        self._mark_tips("мастер")
        if "окно" not in self.settings.tips_shown:
            QTimer.singleShot(0, self.show_tips)

    def show_tips(self) -> None:
        """Tips of the meetings window; while nothing can recognize speech yet, the last one opens the settings."""
        if self._tips is not None:
            return
        steps = self.window.tips(
            self.settings.hotkey, self._set_up or recognition.done(recognition.params(self.settings))
        )
        self._tips = tour.Tour(self.window, steps)
        self._tips.finished.connect(self._tips_finished)
        self._tips.start()

    def _tips_finished(self, how: str) -> None:
        self._tips = None
        self._mark_tips("окно")
        if how == "action":
            self.open_settings()

    def _mark_tips(self, what: str) -> None:
        if what not in self.settings.tips_shown:
            self.settings = dataclasses.replace(self.settings, tips_shown=[*self.settings.tips_shown, what])
            settings.save(self.settings)

    def _tips_again(self) -> None:
        """From the help: the window tips now, the settings tips on the next opening of the settings."""
        self.settings = dataclasses.replace(
            self.settings, tips_shown=[p for p in self.settings.tips_shown if p not in ("окно", "настройки")]
        )
        settings.save(self.settings)
        self.window.go_back()
        QTimer.singleShot(0, self.show_tips)

    # --- recording ----------------------------------------------------------------------------------------------

    def _recording_shown(self, running: bool) -> None:
        """The tray icon and the record button follow the recording; once it ends, meeting prompts may come again."""
        if not running:
            self.detector.recording_ended(time.monotonic())
        self._show_recording(running)

    def _recording_ticked(self, seconds: float) -> None:
        self.window.set_recording(True, seconds)
        self.tray.setToolTip(tr("{name} - recording {time}", name=style.NAME, time=transcript.time(seconds)))

    def _recording_ended(self, folder: pathlib.Path, error: str, seconds: float) -> None:
        """The session has reset its state already: whatever fails here, a new recording starts."""
        if error:
            self.notify(
                tr("Recording interrupted"),
                tr("{error}. What was recorded is saved in folder {folder}.", error=error, folder=folder.name),
                folder,
            )
        elif not self._quitting:
            self._after_recording(folder, tr("Recording saved"), seconds)
        if self._quitting:
            self._finish_quit()
            return
        self._refresh_window()

    def _shortcuts(self) -> tuple[str, str, str]:
        """The shortcuts Windows granted, for the recording bar: recording, mark, notepad."""
        return self.key_seq.shortcut, self.mark_hotkey.shortcut, self.notes_hotkey.shortcut

    def _notes_saved(self, folder: pathlib.Path) -> None:
        """The meeting notes are on disk: the open meeting reloads its "Notes" tab, the project page its notes."""
        if window := self._transcript_windows.get(folder):
            window.notepad.reload_from_disk()
        self.window.refresh_notes_search()
        self.window.refresh_project_page()

    def _after_recording(self, folder: pathlib.Path, heading: str, seconds: float = 0) -> None:
        """As set in the settings: ask whether to send for transcription, send at once, or only save."""
        if self.settings.after_recording == "сразу":
            self.recognize(folder)
        elif self.settings.after_recording == "спросить":
            provider = recognition.params(self.settings).provider.title
            how_many = f", {catalog.duration(seconds)}" if seconds else ""
            meeting = catalog.display_title(folder)
            question = (
                tr("{meeting}{how_many}. Transcribe on this computer?", meeting=meeting, how_many=how_many)
                if self._on_computer()
                else tr(
                    "{meeting}{how_many}. Send it to {provider} for transcription?",
                    meeting=meeting,
                    how_many=how_many,
                    provider=provider,
                )
            )
            self._notify_with_buttons(
                heading,
                question + self._price(seconds, 2),
                [("да", tr("Расшифровать")), ("нет", tr("Not now"))],
                lambda answer: self._on_send_answer(folder, answer),
                WAIT_ANSWER_S,
            )
        else:
            self.notify(
                heading,
                tr("{meeting}. You can transcribe it from the meeting list.", meeting=catalog.display_title(folder)),
                folder,
            )

    def _on_computer(self) -> bool:
        """Speech recognition on this computer is chosen (no price)."""
        return providers.connection("распознавание", self.settings.provider, self.settings.address).local_engine

    def _dollar_estimate(self) -> bool:
        provider = providers.connection("распознавание", self.settings.provider, self.settings.address)
        return not provider.local_engine and provider.currency == "USD"

    def _price(self, seconds: float, tracks_count: int) -> str:
        """Text " About 0,14 $." by the average price of past recognitions; empty with nothing to estimate from."""
        price = (
            catalog.price_per_second(catalog.list_(self.settings.recordings))
            if seconds and self._dollar_estimate()
            else None
        )
        if not price:
            return ""
        amount = price * seconds * tracks_count
        return " " + (tr("Under $0.01.") if amount < 0.01 else tr("About {amount}.", amount=catalog.money(amount)))

    def _on_send_answer(self, folder: pathlib.Path, answer: str) -> None:
        if answer == "да":
            self.recognize(folder)

    def _show_recording(self, running: bool) -> None:
        self.tray.setIcon(style.tray_icon(running))
        self._record_action.setText(tr("Stop recording") if running else tr("Start recording"))
        self.window.set_recording(running)
        if not running:
            self.tray.setToolTip(tr("{name} - not recording", name=style.NAME))

    # --- meeting prompts ----------------------------------------------------------------------------------------

    def _poll_detector(self) -> None:
        if not self.settings.suggest_recording:
            return
        step = self.detector.step(detector.read(self.detector.apps), time.monotonic(), self.recording is not None)
        for program in step.suggest:
            name = settings.program_name(program)
            self._notify_with_buttons(
                tr("Looks like a meeting has started"),
                tr("{program} turned on the microphone. Record?", program=name),
                [
                    ("записать", tr("Record")),
                    ("нет", tr("Not now")),
                    ("никогда", tr("Don't suggest for {program}", program=name)),
                ],
                lambda answer, p=program: self._on_meeting_answer(p, answer),
            )
        for program in step.finished_items & self.session.from_toast:
            text = tr("{program} released the microphone. Stop recording?", program=settings.program_name(program))
            self._notify_with_buttons(
                tr("Meeting over?"),
                text,
                [("стоп", tr("Stop recording")), ("нет", tr("Continue"))],
                self._on_end_answer,
            )

    def _notify_with_buttons(
        self, heading: str, text: str, buttons: list[tuple[str, str]], on_answer: object, fades_after: int = 20
    ) -> None:
        """A toast at the top of the screen under the recording bar; several toasts stack one under another."""
        tooltip = Toast(heading, text, buttons, self.settings.hide_bar, fades_after)
        tooltip.choice.connect(on_answer)
        tooltip.choice.connect(lambda _answer: self._remove_toast(tooltip))
        self._toasts.append(tooltip)
        self._arrange()
        tooltip.appear()

    def _remove_toast(self, tooltip: Toast) -> None:
        self._toasts.remove(tooltip)
        self._arrange()

    def _arrange(self) -> None:
        line = self.session.line
        below = line.height() + 8 if line and line.isVisible() else 0
        for tooltip in self._toasts:
            tooltip.top_center(below)
            below += tooltip.height() + 8

    def _now(self) -> datetime.datetime:
        return datetime.datetime.now()

    def _poll_calendar(self) -> None:
        """At the start of a calendar meeting: «Meeting started, record?»; the calendar is read in the background."""
        url = calendar_reminder.link() if self.settings.suggest_recording else ""
        if not url:
            return
        now = self._now()
        if self.reminder.stale(now) and not self._calendar_reading:
            self._calendar_reading = True
            run_in_background(
                QThreadPool.globalInstance(),
                lambda: ics_calendar.upcoming(url, now, 1),
                lambda result, moment=now: self._calendar_read(result, moment),
            )
        for event in self.reminder.due(now, self.recording is not None)[:1]:
            self._notify_with_buttons(
                tr("Meeting started"),
                tr("“{title}” on the calendar. Record?", title=event.title),
                [("записать", tr("Record")), ("нет", tr("Not now"))],
                self._on_calendar_answer,
            )

    def _calendar_read(self, result: object, moment: datetime.datetime) -> None:
        """A calendar that was not read (no network) keeps the meetings read before; tried again in 15 minutes."""
        self._calendar_reading = False
        if isinstance(result, Exception):
            log.warning("calendar not read for the reminder: %s", result)
        self.reminder.read(result if isinstance(result, list) else self.reminder.events, moment)

    def _on_calendar_answer(self, answer: str) -> None:
        """The title and participants come from the calendar when the recording starts."""
        if answer == "записать":
            self.session.start()

    def _on_meeting_answer(self, program: str, answer: str) -> None:
        if answer == "записать":
            self.session.start(program)
        elif answer == "никогда":
            others_ = [p for p in self.settings.meeting_apps if p.lower() != program.lower()]
            self.apply_settings(dataclasses.replace(self.settings, meeting_apps=others_))

    def _on_end_answer(self, answer: str) -> None:
        if answer == "стоп":
            self.session.stop()

    # --- speech recognition -------------------------------------------------------------------------------------

    def recognize(self, folder: pathlib.Path, again: bool = False) -> None:
        params, delete_after = self._recognition_params()
        if not self.jobs.recognize(folder, params, again, delete_after):
            return
        self._refresh_window()
        heading = tr("Transcribing on this computer") if params.provider.local_engine else tr("Sent for transcription")
        self.notify(
            heading, tr("{meeting}. You'll be notified when it's ready.", meeting=catalog.display_title(folder))
        )

    def _recognition_params(self) -> tuple[recognition.Params, bool]:
        """Recognition as set in the settings, stopped by the exit; and whether the audio is deleted right after."""
        params = dataclasses.replace(recognition.params(self.settings), cancel=self.jobs.cancel)
        return params, self.settings.delete_audio_after == 0

    def _cached_meetings(self) -> list[catalog.Meeting] | None:
        if self._list_cache and self._list_cache[0] == self.settings.recordings:
            return self._list_cache[1]
        return None

    def _projects(self) -> list[str]:
        """Projects of the meetings and the ones created in advance."""
        meetings = self._cached_meetings()
        if meetings is None:
            meetings = catalog.list_(self.settings.recordings)
        return catalog.projects(meetings, self.settings.projects)

    def recognize_selected(self, paths: list[pathlib.Path]) -> None:
        """From the meetings window: new ones at once, files are taken in, transcribed ones again after asking."""
        files = [p for p in paths if p.is_file()]
        if files:
            self.transcribe_files(files)
        folders = [p for p in paths if p.is_dir()]
        ready_items = [p for p in folders if (p / transcript.TRANSCRIPT).exists() and not (p / catalog.ERROR).exists()]
        if ready_items and not self._confirm_again(ready_items):
            folders = [p for p in folders if p not in ready_items]
        for folder in folders:
            self.recognize(folder, again=folder in ready_items)

    def _confirm_again(self, folders: list[pathlib.Path]) -> bool:
        params = recognition.params(self.settings)
        seconds = sum((transcript.phrases(p) or {}).get("сведения", {}).get("длительность", 0) for p in folders)
        where = {"provider": params.provider.title, "model": params.final_model}
        question = (
            tr(
                'Transcribe "{meeting}" again with {provider}, {model}?',
                meeting=catalog.display_title(folders[0]),
                **where,
            )
            if len(folders) == 1
            else tr("Transcribe {n} meetings again with {provider}, {model}?", n=len(folders), **where)
        )
        answer = QMessageBox.question(
            self.window if self.window.isVisible() else None,
            tr("Transcribe again"),
            question
            + " "
            + tr("The current transcript and your text edits will be replaced; participant names and marks are kept.")
            + self._price(seconds, 2),
        )
        return answer == QMessageBox.StandardButton.Yes

    def transcribe_files(self, files: list[pathlib.Path]) -> None:
        for file in files:
            if file.suffix.lower() in media_archive.FORMATS:
                self._index_archive(file)
        files = [file for file in files if file.suffix.lower() not in media_archive.FORMATS]
        if not files:
            return
        params, delete_after = self._recognition_params()
        for file in files:
            self.jobs.take_file(file, self.settings.recordings, params, delete_after)
        self._refresh_window()

    def _index_archive(self, file: pathlib.Path) -> None:
        root = self.settings.recordings
        project = self.window.project or ""

        def finished(result: object) -> None:
            self._refresh_window(always=True)
            if isinstance(result, Exception):
                self.jobs.histories[root].error(file.name, failures.text(result))
                QMessageBox.warning(self.window, file.name, failures.text(result))
            else:
                self.notify(file.name, tr("Recordings in archive: {n}. Select which ones to transcribe.", n=result))

        run_in_background(self.list_pool, lambda: media_archive.index(file, root, project), finished)

    def _recognition_result(self, folder: pathlib.Path, result: object) -> None:
        if isinstance(result, (providers.Cancelled, local_engine.Cancelled)):
            self._refresh_window()
            return
        if isinstance(result, transcript.JobBusy):
            self.notify(catalog.display_title(folder), str(result))
        elif isinstance(result, (recognition.ModelNotDownloaded, local_engine.SpeakerModelError)):
            self._missing_model(catalog.display_title(folder), str(result))
        elif isinstance(result, Exception):
            self.notify(
                tr("Couldn't transcribe the meeting"),
                tr(
                    "{meeting}. {reason} The recording is saved: you can transcribe it with Retry in the meeting list.",
                    meeting=catalog.display_title(folder),
                    reason=failures.text(result),
                ),
                folder,
            )
        else:
            self.notify(
                tr("Transcript ready"),
                tr("{meeting}. Click to open.", meeting=catalog.display_title(folder)),
                result,
            )
            if folder in self._transcript_windows:
                self._transcript_windows[folder].refresh()
        self._refresh_window()

    def _missing_model(self, title: str, reason: str) -> None:
        if self.window.isVisible() and not self.window.isMinimized():
            self.window.show_recognition_error(title, reason)
            return
        self._notify_with_buttons(
            title,
            reason,
            [("settings", tr("Open settings"))],
            lambda answer: self.open_settings_section("распознавание") if answer == "settings" else None,
        )

    def restore_interrupted(self) -> None:
        """Recordings cut off by closing the program or by a reboot are assembled and recognized."""
        interrupted_all = self.jobs.restore(self.settings.recordings)
        if interrupted_all:
            self.notify(
                tr("Interrupted recording found"),
                tr("Assembling what was recorded: {folders}", folders=", ".join(p.name for p in interrupted_all)),
            )

    def _restored(self, folder: pathlib.Path, audio: bool, result: object) -> None:
        """Audio of an interrupted recording goes on as after a normal one; a video-only retry just reports."""
        if isinstance(result, Exception):
            self.notify(tr("The interrupted recording was not assembled"), failures.text(result), folder)
        elif result:
            self.notify(tr("The video was not assembled"), str(result))
        if audio and not isinstance(result, Exception):
            self._after_recording(folder, tr("Interrupted recording restored"))
        self._refresh_window()

    # --- windows and settings -----------------------------------------------------------------------------------

    def show_window(self) -> None:
        if self.window.page is None or self._cached_meetings() is None:
            self._refresh_window(always=True)
        if not self.window.isActiveWindow() or self.window.isMinimized() or not self.window.isVisible():
            system.bring_to_front(self.window)
        self.window.activity_button.refresh()
        self.check_updates()

    def open_meeting(self, folder: pathlib.Path, tab: str = "") -> MeetingView | None:
        """The meeting opens in the meetings window right of the list; only one can be open. A meeting opened anew is
        on the tab asked for, otherwise on the one the meeting before showed; the meeting open already stays on its
        tab. None: the open one keeps an edit it could not save, it stays."""
        window = self._transcript_windows.get(folder)
        if self.window.page is not None and not self.window.go_back():
            return None
        if window is None:
            try:
                window = self._select_meeting(folder, tab or self._meeting_tab)
            except (OSError, ValueError) as error:
                self._show_error(error)
                return None
            if window is None:
                self.show_window()
                return None
            self._transcript_windows[folder] = window
            if folder in self._guides:
                window.guide_in_progress(True)
            if tab:
                self._meeting_tab = window.tab()
            if folder in self.minutes_list:
                window.minutes_in_progress(True)
        self.workspace.remember("meeting:" + folder.name)
        if not self.window.isActiveWindow() or not self.window.list_in_sight():
            self.show_window()
        return window

    def _select_meeting(self, folder: pathlib.Path, tab: str) -> MeetingView | None:
        view = self.window.meeting
        projects = self._projects()
        external = self.settings.open_in == "блокноте"
        heading = catalog.display_title(folder)
        if isinstance(view, MeetingView) and view.folder.parent == folder.parent:
            previous = view.folder
            try:
                if not view.switch_meeting(folder, projects, tab, external):
                    self.window.select_meeting(previous)
                    return None
            except (OSError, ValueError):
                if view.folder != previous:
                    self._forget_meeting(previous, view)
                    self.window.close_meeting()
                raise
            self._forget_meeting(previous, view)
            self.window.meeting_selected(heading)
            return view
        view = MeetingView(folder, external, projects, self._minutes_destination, tab)
        view.take_note.connect(self.workspace.note_beside)
        view.tab_shown.connect(self._tab_shown)
        view.recognize.connect(lambda p: self.recognize_selected([p]))
        view.meeting_changed.connect(lambda: self._refresh_window(always=True))
        view.notes_saved.connect(self.window.refresh_notes_search)
        view.compose_minutes.connect(self.compose_minutes)
        view.compose_guide.connect(self._compose_guide)
        view.ask_assistant.connect(self.ask_assistant)
        view.closed.connect(lambda: self._forget_meeting(view.folder, view))
        view.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if self.window.show_meeting(view, heading):
            return view
        view.deleteLater()
        return None

    def _tab_shown(self, tab: str) -> None:
        self._meeting_tab = tab

    def _open_notes(self, folder: pathlib.Path) -> None:
        """From the project page: the meeting on its "Notes" tab, also the one open already."""
        if (view := self.open_meeting(folder, NOTES)) is not None:
            view.show_tab(NOTES)

    def _open_search_hit(self, hit: object) -> None:
        if hit.kind == "notebook":
            self.open_notebook()
            if hasattr(self.window.page, "open_note"):
                self.window.page.open_note(hit.key)
            return
        folder = self.settings.recordings / hit.key
        if hit.kind == "transcript" and hit.second is not None:
            self.open_place(folder, hit.second)
        elif hit.kind == "minutes":
            if view := self.open_meeting(folder, MINUTES):
                view.show_tab(MINUTES)
        else:
            self.open_meeting(folder)

    def _find_notes(self, folder: pathlib.Path, query: str) -> None:
        if (view := self.open_meeting(folder, NOTES)) is not None:
            view.show_tab(NOTES)
            view.notepad.find(query)

    def _forget_meeting(self, folder: pathlib.Path, window: object) -> None:
        """A closed meeting is no longer open, so a click opens it again; the same meeting opened anew stays."""
        if self._transcript_windows.get(folder) is window:
            del self._transcript_windows[folder]

    # --- minutes ------------------------------------------------------------------------------------------------

    def _minutes_destination(self) -> str:
        """The caption at the "Write minutes" button: where the transcript will go."""
        p = minutes.params(self.settings)
        model, server = providers.model_title(p.model), urllib.parse.urlsplit(p.service.address).netloc
        where_to = (
            tr("The transcript will be sent to {service}, {model}.", service=p.service.title, model=model)
            if p.service.key_needed
            else tr("The transcript will be sent to your server {server}, model {model}.", server=server, model=model)
        )
        name = (
            ""
            if self.settings.my_name
            else " " + tr("Свое имя вместо «Я» можно вписать в настройках, раздел «Протоколы».")
        )
        return where_to + name

    def _guide_from_assistant(self, keys: list[str], ticket: str) -> None:
        self.show_window()
        index = {privacy.meeting_id(m.folder.name): m.folder for m in catalog.list_(self.settings.recordings)}
        if not all(k in index and video_guide.source(index[k]) for k in keys):
            guide_exchange.cancel(ticket)
            style.ask(self.window, tr("Video guide"), tr("No video found for this meeting."), warning=True)
            return
        self._compose_videos([index[k] for k in keys], ticket)

    def _compose_guide(self, folder: pathlib.Path) -> None:
        self._compose_videos([folder])

    def _compose_videos(self, folders: list[pathlib.Path], ticket: str = "", resume: dict | None = None) -> None:
        if not folders or self._guides.intersection(folders):
            guide_exchange.cancel(ticket)
            self.notify(tr("Video guide"), tr("A guide is already being prepared for this video."))
            return
        title = tr("Video guide")
        if len(folders) > instance.MAX_GUIDE:
            guide_exchange.cancel(ticket)
            style.ask(self.window, title, tr("Select up to {count} videos.", count=instance.MAX_GUIDE), warning=True)
            return
        try:
            params = None if ticket else minutes.params(self.settings)
            if params is not None:
                minutes.check_service(params)
        except (OSError, providers.ProviderError) as error:
            style.ask(self.window, title, failures.text(error), warning=True)
            return
        if len(folders) > 1 and not resume:
            folders = guide_preview.order(self.window, folders)
            if not folders:
                guide_exchange.cancel(ticket)
                return
        if any(f.parent != self.settings.recordings for f in folders):
            guide_exchange.cancel(ticket)
            style.ask(self.window, title, tr("Source meeting not found."), warning=True)
            return
        self._guides.update(folders)
        item = activity.Item(activity.GUIDE, [p.name for p in folders], catalog.display_title(folders[0]), "running")
        item.options = dict(resume or {})
        item.options["assistant"] = bool(ticket)
        self.history.begin(item)
        for folder in folders:
            if window := self._transcript_windows.get(folder):
                window.guide_in_progress(True)
        self._prepare_guide(folders, params, ticket)

    def _prepare_guide(self, folders: list[pathlib.Path], params: minutes.Params | None, ticket: str) -> None:
        progress = guide_preview.Preparation(self.window, folders)
        history = self.jobs.histories[folders[0].parent]
        key = activity.GUIDE, folders[0].name
        history.stops[key] = progress.stopped
        progress.progress.connect(lambda n: history.advanced.emit(key, n, len(folders)))
        if item := history.active(key):
            progress.resume = item.options

        def finish(result: object) -> None:
            cancelled = progress.stopped.is_set()
            progress.hide()
            progress.deleteLater()
            if cancelled or isinstance(result, Exception):
                guide_exchange.cancel(ticket)
                self._guide_result(folders, None if cancelled else result)
            else:
                self._preview_guide(folders, params, result, ticket, progress.expected)

        run_in_background(self.jobs.minutes_pool, progress.prepare, finish)

    def _preview_guide(
        self, folders: list[pathlib.Path], params: minutes.Params | None, result: object, ticket: str, expected: str
    ) -> None:
        server = (urllib.parse.urlsplit(params.service.address).hostname or "?") if params else ""
        dialog = guide_preview.Preview(self.window, result, server, params.model if params else "", bool(expected))
        history = self.jobs.histories[folders[0].parent]
        key = activity.GUIDE, folders[0].name
        history.progress.pop(key, None)
        history.stops.pop(key, None)
        dialog.trusted_names = privacy.people(None, self.settings.my_name, ())
        item = history.active(key)
        if item:
            dialog.restore_options(item.options)
            dialog.checkpoint.connect(lambda options: history.checkpoint(item, options))
        accepted = dialog.exec()
        dialog.deleteLater()
        if not accepted:
            guide_exchange.cancel(ticket)
            self._guide_result(folders, None)
            return
        chosen = dialog.selected()
        digest = dialog.kind.currentIndex() == 1
        if item and isinstance(chosen, list) and chosen:
            history.checkpoint(item, dialog.options())
        if ticket:

            def shared(answer: object) -> None:
                if isinstance(answer, Exception):
                    guide_exchange.cancel(ticket)
                else:
                    self.notify(tr("Video guide"), tr("Frames shared. Continue in the assistant chat."))
                self._guide_result(folders, answer)

            run_in_background(
                self.jobs.minutes_pool, lambda: guide_exchange.share(ticket, chosen, digest, expected), shared
            )
            return
        review = dialog.review.isChecked()
        stop = threading.Event()
        history.stops[key] = stop
        history.changed.emit()
        params = dataclasses.replace(
            params,
            model=dialog.model.text().strip(),
            cancel=stop,
            guide_progress=lambda n, total: history.advanced.emit(key, n, total),
        )
        run_in_background(
            self.jobs.minutes_pool,
            lambda: video_guide.compose(params, chosen, digest, review, expected),
            lambda result: self._guide_result(folders, result),
        )

    def _guide_result(self, folders: list[pathlib.Path], result: object) -> None:
        self._guides.difference_update(folders)
        history = self.jobs.histories[folders[0].parent]
        key = activity.GUIDE, folders[0].name
        item = history.active(key)
        shared = item and item.options.get("assistant") and item.options.get("frames")
        cancelled = isinstance(result, providers.Cancelled) or (result is None and not shared)
        history.finish(key, result, bool(cancelled))
        for part in folders:
            if window := self._transcript_windows.get(part):
                window.guide_in_progress(False)
        folder = folders[0]
        if isinstance(result, Exception) and not cancelled:
            style.ask(self.window, tr("Video guide"), failures.text(result), warning=True)
        elif cancelled:
            return
        elif result is not None:
            self.notify(
                tr("Video guide ready"), tr("{meeting}. Click to open.", meeting=catalog.display_title(folder)), result
            )

    def compose_minutes(self, folder: pathlib.Path) -> None:
        if folder in self.minutes_list:
            return
        self.jobs.compose(folder, minutes.params(self.settings))
        if folder in self._transcript_windows:
            self._transcript_windows[folder].minutes_in_progress(True)

    def ask_assistant(self, folder: pathlib.Path) -> None:
        """The minutes are written by the user's AI assistant: the request goes to the clipboard."""
        QApplication.clipboard().setText(minutes.assistant_request(folder))
        window = self._transcript_windows.get(folder)
        if window:
            window.minutes.assistant_asked()
        else:
            self.notify(
                tr("Request copied"),
                tr("Paste it to your AI assistant: the minutes will appear in the meeting by themselves."),
            )

    def _minutes_result(self, folder: pathlib.Path, result: object) -> None:
        window = self._transcript_windows.get(folder)
        error = failures.text(result) if isinstance(result, Exception) else ""
        if isinstance(result, providers.Cancelled):
            error = tr("Cancelled")
        if window:
            window.minutes_in_progress(False, error)
        elif isinstance(result, providers.Cancelled):
            return
        elif error:
            self.notify(tr("Couldn't write the minutes"), f"{catalog.display_title(folder)}. {error}")
        else:
            self.notify(
                tr("Minutes ready"),
                tr("{meeting}. Click to open.", meeting=catalog.display_title(folder)),
                result,
            )
        self._refresh_window()

    def _use_history(self) -> None:
        root = self.settings.recordings
        if root not in self.jobs.histories:
            history = activity.Activity(root)
            self.jobs.histories[root] = history
        self.history = self.window.history = self.jobs.histories[root]
        self.window.activity_button.bind(self.history)

    def _retry(self, row: activity.Item) -> None:
        if row.kind == activity.DOWNLOAD:
            self.open_settings_section("распознавание")
            if hasattr(self.window.page, "recognition"):
                local = self.window.page.recognition.local_model
                if row.names[0] == "@speakers":
                    local.enable_diarization(True, verify=True)
                else:
                    local.pick_model(True, row.names[0])
            return
        folders = row.folders(self.settings.recordings)
        if not folders:
            style.ask(self.window, tr("Processing"), tr("Source meeting not found."), warning=True)
        elif row.kind == activity.GUIDE:
            if row.options.get("assistant"):
                style.ask(self.window, tr("Video guide"), tr("Start a new preview from the assistant to share frames."))
                return
            self._compose_videos(folders, resume=row.options)
        elif style.confirm(
            self.window, tr("Retry"), tr("Retry with current settings? Your provider may charge again."), tr("Retry")
        ):
            if row.kind == activity.SPEECH:
                self.recognize_selected(folders)
            elif row.kind == activity.MINUTES:
                self.compose_minutes(folders[0])

    def _open_result(self, row: activity.Item) -> None:
        if row.kind == activity.DOWNLOAD:
            self.open_settings_section("распознавание")
            return
        folders = row.folders(self.settings.recordings)
        if not folders:
            style.ask(self.window, tr("Processing"), tr("Source meeting not found."), warning=True)
        elif row.kind == activity.GUIDE:
            target = folders[0] / (video_guide.COMBINED if len(folders) > 1 else video_guide.FILE)
            if target.is_file() and not target.is_symlink():
                system.open_view(target)
            else:
                self.open_library()
        else:
            self.open_meeting(folders[0], MINUTES if row.kind == activity.MINUTES else TRANSCRIPT)

    def open_library(self) -> None:
        from knotes.ui.guide_library import Library

        page = self.window.kept.get("инструкции")
        if page is None:
            page = Library(self.settings.recordings)
            page.open_meeting.connect(self.open_meeting)
        if self.window.show_page(page, tr("Guides"), "инструкции", keep=True):
            page.reload()
        self.show_window()

    def open_notebook(self) -> None:
        from knotes.ui.notebook_page import NotebookPage

        if self.workspace.editor and not self.workspace.close_side():
            return
        if not isinstance(self.window.page, NotebookPage):
            page = self.window.kept.get("блокнот")
            if page is None:
                page = NotebookPage(self.settings.recordings, self._projects(), self.settings.project_looks)
                page.beside.connect(self.workspace.note_beside)
                page.selected_note.connect(self.workspace.remember)
            else:
                page.resume(self._projects(), self.settings.project_looks)
            self.window.show_page(page, tr("Notebook"), "блокнот", keep=True)
        self.show_window()

    def open_help(self) -> None:
        from knotes.ui import help_page

        page = self.window.kept.get("справка")
        if page is None:
            page = help_page.HelpPage()
            page.tips_again.connect(self._tips_again)
            page.check_sound.connect(self.show_wizard)
            page.open_settings.connect(self.open_settings_section)
        self.window.show_page(page, tr("Help"), "справка", keep=True)
        self.show_window()

    def _clear_audio(self) -> None:
        if self.settings.delete_audio_after > 0:
            cleaned = catalog.clear_audio(catalog.list_(self.settings.recordings), self.settings.delete_audio_after)
            if cleaned:
                log.info("deleted old meeting audio: %s", ", ".join(p.name for p in cleaned))

    def _refresh_window(self, always: bool = False) -> None:
        """The list is read in the background, by the timer only while it is in sight; a refresh asked for during
        a reading comes after it."""
        if not (always or self.window.list_in_sight()):
            return
        if self._reading:
            self._read_again = True
            return
        self._reading = True
        recordings, priced = self.settings.recordings, self._dollar_estimate()
        run_in_background(
            self.list_pool,
            lambda: meeting_list.read(recordings, priced),
            lambda value: self._list_read(recordings, value),
        )

    def _list_read(self, recordings: pathlib.Path, result: object) -> None:
        self._reading = False
        if recordings != self.settings.recordings:
            self._read_again = True
        elif isinstance(result, Exception):
            self._show_error(result)
        else:
            self._list_cache = recordings, result.meetings
            self.window.set_projects(self.settings.projects, self.settings.project_looks)
            self.window.recordings_folder = recordings
            self.window.show_meetings(
                result.meetings, self.busy_items, self.jobs.progress, result.price, result.overviews
            )
            if result.open_tasks is not None:
                self.window.set_tasks(result.open_tasks)
            self.workspace.restore(result.meetings)
        if self._read_again:
            self._read_again = False
            self._refresh_window(always=True)

    def _save_layout(self, window_layout: dict) -> None:
        window_layout = dict(window_layout, workspace=self.workspace.state)
        self.settings = dataclasses.replace(self.settings, window_layout=window_layout)
        settings.save(self.settings)

    def open_settings(self) -> None:
        """Settings as a section in the meetings window; changes apply at once."""
        if self._tips is not None:  # the window tips point at the window behind the settings
            self._tips.finish("closed")
        from knotes.ui.settings_window import SettingsWindow  # noqa: PLC0415 - loaded when first opened

        config = SettingsWindow(self.settings)
        config.changed.connect(self._changes_of(self.settings))
        config.restart.connect(self.restart)
        config.check_updates.connect(lambda: self.check_updates(manual=True))
        if not self.window.show_page(config, tr("Settings"), "настройки"):
            return
        self.show_window()
        if "настройки" not in self.settings.tips_shown:
            QTimer.singleShot(0, config, config.show_tips)

    def open_settings_section(self, code: str) -> None:
        self.open_settings()
        if hasattr(self.window.page, "show_section"):
            self.window.page.show_section(code)

    def open_summary(self) -> None:
        """Open the summary for all projects and fetch the current key balance."""
        from knotes.ui.summary_window import SummaryWindow  # noqa: PLC0415 - loaded when first opened

        speech, protocol = recognition.params(self.settings), minutes.params(self.settings)
        provider, key = (speech.provider, speech.key)
        if (provider.local_engine or not provider.balance or not key) and protocol.service.balance and protocol.key:
            provider, key = protocol.service, protocol.key
        summary = SummaryWindow(
            self.settings.recordings,
            None if provider.local_engine else lambda: providers.balance(provider, key),
            provider.title,
            (self.settings.projects, self.settings.project_looks),
        )
        summary.open_meeting.connect(self.open_meeting)
        if not self.window.show_page(summary, tr("Summary"), "сводка"):
            return
        summary.display()
        summary.refresh_balance()
        self.show_window()

    def open_tasks(self, project: str | None) -> None:
        """The task board and project notes in the meetings window instead of the list."""
        from knotes.ui.tasks_window import TasksWindow  # noqa: PLC0415 - loaded when first opened

        if isinstance(self.window.page, TasksWindow):
            if project is not None:
                self.window.page.resume(project, self._cached_meetings())
            return
        page = self.window.kept.get("задачи")
        if page is None:
            state = self.workspace.board
            saved = state.get("project")
            if project is None and saved in ("", *self._projects()):
                project = saved
            page = TasksWindow(
                self.settings.recordings,
                (self.settings.projects, self.settings.project_looks),
                project,
                meetings=self._cached_meetings(),
                pool=self.list_pool,
            )
            page.restore_state(state)
            page.open_place.connect(self.open_place)
            page.selected_task.connect(self.workspace.remember)
        else:
            page.resume(project, self._cached_meetings())
        self.window.show_page(page, tr("Tasks"), "задачи", keep=True)
        self.show_window()

    def open_place(self, folder: pathlib.Path, second: float) -> None:
        """The meeting a task comes from, opened right on the transcript at that place."""
        if folder.is_dir() and (view := self.open_meeting(folder, TRANSCRIPT)) is not None:
            view.show_place(second)

    def _changes_of(self, start: settings.Settings) -> Callable[[settings.Settings], None]:
        """For a window with its own copy of the settings: only what it changed is applied."""
        edits = settings_changes.Edits(start)
        return lambda sent: self.apply_settings(edits.apply(self.settings, sent))

    def apply_settings(self, new_items: settings.Settings) -> None:
        previous = self.settings
        if new_items.recordings_folder != previous.recordings_folder and not self.workspace.close_side():
            return
        self.settings = new_items
        try:
            settings.save(new_items)
        except OSError as error:  # the app goes on with them; they are written again with the next change
            log.warning("settings not saved: %s", error)
            self.history.error(tr("Settings not saved"), failures.text(error))
            self.notify(tr("Settings not saved"), failures.text(error))
        self.detector.apps = new_items.meeting_apps
        self._enable_other_hotkeys(new_items, previous)
        if new_items.hotkey != previous.hotkey and not self.key_seq.enable(new_items.hotkey):
            self._shortcut_taken(new_items.hotkey)
        self._apply_theme()
        self.session.hide_from_capture(new_items.hide_bar)
        if new_items.recordings_folder != previous.recordings_folder:
            self.workspace.reset()
            self._use_history()
            self._refresh_window(always=True)

    def _enable_other_hotkeys(self, config: settings.Settings, previous: settings.Settings | None = None) -> None:
        """Register mark and notepad shortcuts on startup or when their values change."""
        for field, hotkey in (("mark_hotkey", self.mark_hotkey), ("notes_hotkey", self.notes_hotkey)):
            shortcut = getattr(config, field)
            if previous is not None and shortcut == getattr(previous, field):
                continue
            if not hotkey.enable(shortcut):
                self._shortcut_taken(shortcut)

    def _shortcut_taken(self, shortcut: str) -> None:
        self.notify(
            tr("Shortcut not available"),
            tr("{key_seq} is used by another app, choose a different one.", key_seq=shortcut),
        )

    def _apply_theme(self) -> None:
        tips = QGuiApplication.styleHints()
        if self.settings.theme in SCHEMES:
            tips.setColorScheme(SCHEMES[self.settings.theme])
        else:
            tips.unsetColorScheme()

    def _repaint_theme(self) -> None:
        """The theme changed: the accent color and the windows' own colors follow it."""
        style.apply_accent(QApplication.instance())
        for window in QApplication.topLevelWidgets():
            if hasattr(window, "repaint_theme"):
                window.repaint_theme()

    # --- tray icon and notifications ----------------------------------------------------------------------------

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_window()

    def notify(self, heading: str, text: str, file: pathlib.Path | None = None) -> None:
        """A message as a toast at the top of the screen; a click opens the file (or the meetings window)."""
        self._notify_with_buttons(heading, text, [], lambda answer: self._on_message_answer(file, answer), 8)

    def _on_message_answer(self, file: pathlib.Path | None, answer: str) -> None:
        if answer != "нажато":
            return
        if file and file.name == transcript.TRANSCRIPT:
            self.open_transcript(file.parent)
        elif file and file.name == minutes.FILE:
            self.open_meeting(file.parent, MINUTES)
        elif file and file.exists():
            system.open_view(file)
        else:
            self.show_window()

    def open_transcript(self, folder: pathlib.Path) -> None:
        """As set: in the program window, in Windows Notepad or in the Windows program for .md; a meeting with minutes
        always opens in the program, right on the minutes."""
        if self.settings.open_in == "программе" or (folder / minutes.FILE).exists():
            self.open_meeting(folder, MINUTES)
        else:
            system.open_text(folder / transcript.TRANSCRIPT, self.settings.open_in == "блокноте")

    def _show_error(self, error: BaseException) -> None:
        """An uncaught error (logged by journal) as a toast, not silently: the exe has no console. The same error in
        a row (from a timer, say) is shown once a minute so as not to flood the screen."""
        text, now = failures.text(error), time.monotonic()
        if self._last_error and self._last_error[0] == text and now - self._last_error[1] < 60:
            return
        self._last_error = (text, now)
        self.history.error(tr("Something went wrong"), text)
        self.notify(tr("Something went wrong"), text, journal.path())

    def restart(self) -> None:
        """The interface language changed: a new instance starts with the settings open, this one exits. A recording,
        a recognition or writing minutes is not interrupted: restart after they end."""
        if self._busy():
            QMessageBox.information(
                None,
                style.NAME,
                tr("A recording, recognition or protocol is in progress. Restart the app when they finish."),
            )
            return
        system.launch_copy("--restart", "--settings")
        self.quit_app()

    # --- running copy and exit ---------------------------------------------------------------------------------

    def commands(self) -> dict[bytes, Callable[[], object]]:
        """What the copies started later may ask for."""
        return {
            instance.SHOW: self.show_window,
            instance.QUIT: self.quit_app,
            instance.TOGGLE: self.session.toggle,
            instance.SETTINGS: self.open_settings,
        }

    def take_instance(self, lock: QLockFile, server: instance.Server) -> None:
        self.lock, self.server = lock, server
        server.guide.connect(self._guide_from_assistant)
        if not server.listening:
            self.notify(
                tr("The shortcut can't reach the app"),
                tr("A second click on the shortcut won't open this window. Restart the app if it keeps happening."),
            )

    def quit_app(self) -> None:
        """Asks first when a recording, a recognition or minutes would be cut off. The command server closes at once:
        a new start does not talk to the copy that is exiting; the lock is let go once the recording is saved, so the
        new copy does not assemble the same recording."""
        if self._quitting or self._asking:
            return
        self._asking = True  # a second Exit or --quit while the question is open is not a second exit
        try:
            if not self._may_quit():
                return
        finally:
            self._asking = False
        self._quitting = True
        if self.server is not None:
            self.server.close()
        if self.recording is None:
            self._finish_quit()
            return
        self.session.stop()
        self.notify(tr("Saving the recording"), tr("The app exits as soon as the recording is saved."))
        QTimer.singleShot(WAIT_RECORDING_MS, self._finish_quit)  # a recording that does not end does not keep the app

    def _may_quit(self) -> bool:
        """Everything that can stop the exit is asked before anything is let go: a recording, a recognition, notes
        and a meeting edit that can't be saved (the meetings window closes here, saving the open meeting)."""
        if self.recording:
            question = tr("Recording in progress. Stop it and exit?")
        elif self.busy_items or self.minutes_list or self._guides:
            question = tr(
                "Transcription or minutes are in progress. Exit anyway? They stop; you can start them again from the "
                "meeting list."
            )
        else:
            question = ""
        if question and QMessageBox.question(None, style.NAME, question) != QMessageBox.StandardButton.Yes:
            return False
        return self.session.notes_may_go() and self.window.close()

    def _finish_quit(self) -> None:
        if self._quit_done:
            return
        self._quit_done = True
        self.key_seq.enable("")
        self.mark_hotkey.enable("")
        self.notes_hotkey.enable("")
        self.tray.hide()
        self.jobs.cancel.set()  # the local speech recognition engine stops instead of holding up the exit
        for history in self.jobs.histories.values():
            for stop in history.stops.values():
                stop.set()
        if self.lock is not None:
            self.lock.unlock()
        QApplication.exit(0)  # not quit(): it asks the windows again, and one refusing would leave the app half closed

    def wait_background(self, code: int) -> int:
        """Background jobs get a few seconds after the windows close; a provider that does not answer does not keep
        the process alive: it exits without them, the meeting can be sent again."""
        end = time.monotonic() + WAIT_BACKGROUND_S
        pools = (self.jobs.pool, self.jobs.minutes_pool, self.list_pool, QThreadPool.globalInstance())
        if all(pool.waitForDone(max(0, int((end - time.monotonic()) * 1000))) for pool in pools):
            return code
        log.warning("exiting without waiting for background jobs")
        logging.shutdown()
        os._exit(code)


def _translator(app: QApplication) -> QTranslator:
    """Sets the interface language before windows are created; standard Qt buttons are in Russian only in the
    Russian interface, calendars and months are in the interface language."""
    language.set_(settings.ui_language())
    QLocale.setDefault(QLocale(QLocale.Language.Russian if language.current() == "ru" else QLocale.Language.English))
    translator = QTranslator(app)
    if language.current() == "ru" and translator.load(
        "qtbase_ru", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    ):
        app.installTranslator(translator)
    return translator


def run(application: QApplication, lock: QLockFile, arguments: list[str]) -> int:
    """The first copy of the program: the log, uncaught errors, the windows. A start that fails is explained in
    words; after the windows close, background jobs get a few seconds to finish."""
    journal.setup()
    journal.catch_uncaught()
    application.setApplicationName(settings.NAME)
    application.setQuitOnLastWindowClosed(False)
    translator = _translator(application)
    application.setApplicationDisplayName(style.NAME)
    application.installEventFilter(style.PopupHider(application))  # notepad lists and tooltips stay out of sharing
    code = instance.command(arguments)
    try:
        program = App(on_autostart="--autostart" in arguments)
        program.take_instance(lock, instance.Server(program.commands()))
        program.startup()
    except Exception as error:  # noqa: BLE001 - the program cannot start: the user is told why, not left with nothing
        log.exception("the program did not start")
        QMessageBox.critical(
            None,
            style.NAME,
            tr("The app couldn't start. {reason}\n\nApp log: {file}", reason=failures.text(error), file=journal.path()),
        )
        return 1
    if code == instance.SHOW and not program.on_autostart and not program.window.isVisible():
        program.show_window()
    if code == instance.SETTINGS:
        QTimer.singleShot(0, program.open_settings)
    if code == instance.TOGGLE:  # the program was not running: start it and begin recording at once
        program.session.start()
    log.info("started, translations %s", translator.language())
    return program.wait_background(application.exec())
