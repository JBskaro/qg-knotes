# SPDX-License-Identifier: GPL-3.0-only
"""The program shell: stopping a recording on a full disk, the list refresh, the meeting tab, the quit order."""

import dataclasses
import errno
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from PySide6.QtWidgets import QApplication, QMessageBox
from knotes.ui.meeting_row import RecognitionErrorDialog

from knotes import app, catalog, failures, meeting_list, minutes, settings, transcript, updates
from knotes import notes as meeting_notes
from knotes.meeting_list import Busy
from knotes.ui.meeting_view import MINUTES, NOTES, TRANSCRIPT

qt = QApplication.instance() or QApplication([])
FULL = OSError(errno.ENOSPC, "No space left on device", "заметки.md")


def program_for(test: unittest.TestCase) -> app.App:
    """The program with its settings in a temporary folder; toasts are collected instead of shown."""
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    root = pathlib.Path(temporary.name)
    config = settings.Settings(recordings_folder=str(root / "записи"))
    config.recordings.mkdir()
    for patch in (
        mock.patch.object(app.settings, "read", return_value=(config, "")),
        mock.patch.object(app.settings, "settings_file", return_value=root / "настройки.json"),
        mock.patch.object(app.App, "notify"),  # before the start: the session and the updates get it too
    ):
        patch.start()
        test.addCleanup(patch.stop)
    program = app.App(on_autostart=True)
    program._notify_with_buttons = mock.Mock()
    for timer in program._timers:
        timer.stop()
    test.addCleanup(program.window.deleteLater)
    return program


class TestUpdateButton(unittest.TestCase):
    def test_automatic_offer_installs_only_after_confirmation(self):
        program = program_for(self)
        release = updates.Release("99.0.0", "## Изменения\n- Исправление", "", ())
        button = program.window.update_button

        questions = []

        def answer(box):
            questions.append(box.text())
            self.assertIn(release.version, box.text())
            self.assertEqual(box.informativeText(), "Изменения\n• Исправление")
            cancel = box.defaultButton()
            self.assertEqual(cancel.text(), "Позже")
            self.assertEqual(box.buttonRole(cancel), QMessageBox.ButtonRole.RejectRole)
            self.assertIs(box.escapeButton(), cancel)
            next(b for b in box.buttons() if box.buttonRole(b) == self.role).click()

        with (
            mock.patch.object(program.updates, "install") as install,
            mock.patch.object(QMessageBox, "exec", answer),
        ):
            self.assertTrue(button.isHidden())
            program.updates.offered.emit(release, False)
            self.assertFalse(button.isHidden())
            self.assertEqual(questions, [])
            self.role = QMessageBox.ButtonRole.RejectRole
            button.click()
            install.assert_not_called()
            self.assertFalse(button.isHidden())
            self.role = QMessageBox.ButtonRole.AcceptRole
            button.click()
            install.assert_called_once_with(release)
            self.assertEqual(len(questions), 2)
        program.updates.current.emit()
        self.assertTrue(button.isHidden())

    def test_long_release_notes_and_empty_notes(self):
        program = program_for(self)
        for notes in ("", "Изменение\r\n" * 20):
            release = updates.Release("99.0.0", notes, "", ())

            def later(box, notes=notes):
                self.assertEqual(box.defaultButton().text(), "Позже")
                self.assertEqual(box.detailedText(), notes.strip().replace("\r\n", "\n"))
                self.assertLessEqual(len(box.informativeText().splitlines()), 8)
                box.defaultButton().click()

            with (
                mock.patch.object(QMessageBox, "exec", later),
                mock.patch.object(program.updates, "install") as install,
            ):
                program.updates.offered.emit(release, False)
                program.window.update_button.click()
                install.assert_not_called()

    def test_manual_check_opens_confirmation_immediately(self):
        program = program_for(self)
        release = updates.Release("99.0.0", "", "", ())
        with (
            mock.patch.object(program, "show_window") as show,
            mock.patch.object(program, "_confirm_update") as confirm,
        ):
            program.updates.offered.emit(release, True)
        show.assert_called_once_with()
        confirm.assert_called_once_with()


class TestStopOnFullDisk(unittest.TestCase):
    def setUp(self):
        self.program = program_for(self)
        self.folder = self.program.settings.recordings / "2026-10-27_10-00"
        self.folder.mkdir()
        self.session = self.program.session
        self.session.recording = mock.Mock(folder=self.folder, duration=mock.Mock(return_value=12.0))
        self.session.line = mock.Mock()
        self.notepad = mock.Mock(folder=self.folder)
        self.notepad.notepad.save.return_value = False  # the notepad keeps the text and shows the reason itself
        self.notepad.notepad.failure.text.return_value = failures.text(FULL)
        self.session._notepad = self.notepad

    def test_stop_stops_even_if_notes_are_not_saved(self):
        """A full disk does not keep the recording going: it stops, the bar closes, the notepad stays open with its
        text and the user is told why."""
        recording_ = self.session.recording
        self.session.stop()
        recording_.stop.assert_called_once()
        self.assertIsNone(self.session.line)
        self.assertIsNone(self.session._notepad)  # the next recording gets a notepad of its own
        self.assertEqual(self.session._kept_notepads, [self.notepad])
        self.notepad.close.assert_not_called()
        self.notepad.display.assert_called_once()

    def test_end_resets_the_state_whatever_fails(self):
        """The end of a recording resets the state first: the icon is not left red, the next recording can start."""
        with (
            mock.patch.object(app.catalog, "set_", side_effect=FULL),
            mock.patch.object(self.program, "_show_recording") as shown,
        ):
            self.session._on_end(self.folder, "")
        self.assertIsNone(self.program.recording)
        shown.assert_called_with(False)
        self.assertNotIn(self.folder, self.program.busy_items)
        texts = " ".join(c.args[1] for c in self.program.notify.call_args_list)
        self.assertIn("закончилось место", texts)

    def test_end_saves_notes_and_duration(self):
        self.notepad.notepad.save.return_value = True
        self.session._recorded_seconds = 12.0
        self.session._on_end(self.folder, "")
        self.notepad.close.assert_called_once()
        self.assertIsNone(self.session._notepad)
        self.assertEqual(catalog.properties(self.folder)["секунд"], 12.0)


def wait_for(condition: object, seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        qt.processEvents()
        time.sleep(0.01)


class TestListRefresh(unittest.TestCase):
    def setUp(self):
        self.program = program_for(self)

    def test_retry_resumes_but_a_completed_meeting_still_needs_confirmation(self):
        root = self.program.settings.recordings
        retry, ready = root / "прервана", root / "готова"
        for folder in (retry, ready):
            folder.mkdir()
            (folder / transcript.TRANSCRIPT).write_text("old", encoding="utf-8")
        catalog.mark_error(retry, "offline")
        with (
            mock.patch.object(self.program, "_confirm_again") as ask,
            mock.patch.object(self.program, "recognize") as run,
        ):
            self.program.recognize_selected([retry])
            ask.assert_not_called()
            run.assert_called_once_with(retry, again=False)
            run.reset_mock()
            ask.return_value = True
            self.program.recognize_selected([retry, ready])
            ask.assert_called_once_with([ready])
            self.assertEqual(run.call_args_list, [mock.call(retry, again=False), mock.call(ready, again=True)])

    def test_archives_are_listed_without_starting_recognition(self):
        program = self.program
        files = [pathlib.Path(name) for name in ("video.ZIP", "video.rar", "video.7z")]
        with (
            mock.patch.object(program, "_index_archive") as index,
            mock.patch.object(program.jobs, "take_file") as take,
        ):
            program.transcribe_files(files)
        self.assertEqual(index.call_args_list, [mock.call(file) for file in files])
        take.assert_not_called()

    def test_missing_model_opens_one_dialog_with_speech_settings(self):
        program = self.program
        folder = program.settings.recordings / "встреча"
        folder.mkdir()
        error = app.recognition.ModelNotDownloaded("Модель не скачана")
        with mock.patch.object(program, "open_settings_section") as settings_page:
            program._missing_model(folder.name, str(error))
            answer = program._notify_with_buttons.call_args.args[3]
            answer("timeout")
            settings_page.assert_not_called()
            answer("settings")
            settings_page.assert_called_once_with("распознавание")
        program.window.show()
        with (
            mock.patch.object(program, "_refresh_window"),
            mock.patch.object(program, "open_settings_section") as open_,
        ):
            program._recognition_result(folder, error)
            program._recognition_result(folder, error)
            dialogs = [box for box in program.window.findChildren(RecognitionErrorDialog) if box.isVisible()]
            self.assertEqual(len(dialogs), 1)
            dialogs[0].accept()
            open_.assert_called_once_with("распознавание")

    def test_list_out_of_sight_is_not_read(self):
        """Every 5 seconds the list is reread only while it is in sight: not in a hidden or minimized window, not
        under a section page."""
        with mock.patch.object(app.meeting_list, "read") as read:
            self.program._refresh_window()
        read.assert_not_called()

    def test_list_read_in_background_one_reading_at_a_time(self):
        """The window thread does not wait for the meeting folders; a refresh asked for during a reading comes after
        it."""
        gate, threads = threading.Event(), []

        def slow(recordings: pathlib.Path, priced: bool) -> meeting_list.Snapshot:
            threads.append(threading.current_thread())
            gate.wait(5)
            return meeting_list.Snapshot([], None, 3)

        with (
            mock.patch.object(app.meeting_list, "read", side_effect=slow) as read,
            mock.patch.object(self.program.window, "show_meetings") as shown,
            mock.patch.object(self.program.window, "set_tasks") as counted,
        ):
            self.program._refresh_window(always=True)
            self.program._refresh_window(always=True)
            gate.set()
            wait_for(lambda: shown.call_count == 2)
        self.assertEqual(read.call_count, 2)
        self.assertNotIn(threading.main_thread(), threads)
        counted.assert_called_with(3)


class TestMeetingTab(unittest.TestCase):
    def setUp(self):
        self.program = program_for(self)
        patch = mock.patch.object(self.program, "show_window")  # the window stays off the screen
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.program.list_pool.waitForDone)
        self.addCleanup(self.program.window.close_meeting)

    def _meeting(self, name: str, transcribed: bool = True) -> pathlib.Path:
        folder = self.program.settings.recordings / name
        folder.mkdir()
        (folder / "микрофон.flac").write_bytes(b"x")
        if transcribed:
            transcript.save(
                folder,
                [{"начало": 1.0, "конец": 2.0, "кто": "Я", "текст": "Начнем."}],
                {"длительность": 60, "провайдер": "OpenRouter", "стоимость": 0.1},
                [],
            )
        return folder

    def test_interrupted_transcription_can_be_retried_in_the_open_meeting(self):
        folder = self._meeting("2026-10-27_12-00", transcribed=False)
        (folder / transcript.RECOGNITION_LOCK).touch()
        view = self.program.open_meeting(folder)
        button = view.transcribe_button
        self.assertFalse(button.isHidden())
        self.assertEqual(button.text(), "Повторить расшифровку")
        with mock.patch.object(self.program, "recognize") as recognize:
            button.click()
            recognize.assert_called_once_with(folder, again=False)
            meetings = catalog.list_(folder.parent)
            self.program.window.show_meetings(meetings, {folder: Busy.TRANSCRIBING}, {}, None)
            self.assertFalse(button.isEnabled())
            button.click()
            recognize.assert_called_once()
            self.program.window.show_meetings(meetings, {}, {}, None)
            self.assertTrue(button.isEnabled())
        transcript.save(folder, [], {"длительность": 5, "провайдер": "Local", "стоимость": 0}, [])
        view.refresh()
        self.assertTrue(button.isHidden())

    def test_guide_confirmation_progress_and_reopen(self):
        audio, video = (self._meeting(f"2026-10-27_1{n}-00") for n in (1, 2))
        self.assertFalse(self.program.open_meeting(audio, TRANSCRIPT).guide_action.isVisible())
        (video / transcript.SOURCE).write_text(str(video / "example.mp4"), encoding="utf-8")
        view = self.program.open_meeting(video, TRANSCRIPT)
        service = app.providers.find("openrouter", "протоколы")
        params = minutes.Params(service, "dummy", service.model, "")
        with (
            mock.patch.object(minutes, "params", return_value=params),
            mock.patch.object(app.guide_preview, "Preview") as preview,
            mock.patch.object(app, "run_in_background") as submit,
        ):
            preview.return_value.exec.side_effect = [False, True]
            self.assertTrue(view.guide_action.isVisible())
            view.guide_button.click()
            submit.assert_called_once()
            submit.call_args.args[2]([])
            self.assertFalse(self.program._busy())
            submit.assert_called_once()
            view.guide_action.trigger()
            self.assertFalse(view.guide_action.isEnabled())
            self.assertTrue(self.program._busy())
            self.program._compose_guide(video)
            self.assertEqual(submit.call_count, 2)
            submit.call_args.args[2]([])
            self.assertEqual(preview.call_args.args[2], "openrouter.ai")
            self.assertEqual(submit.call_count, 3)
            done = submit.call_args.args[2]
        self.program.open_meeting(audio, TRANSCRIPT)
        view = self.program.open_meeting(video, TRANSCRIPT)
        self.assertFalse(view.guide_action.isEnabled())
        guide = video / app.video_guide.FILE
        guide.write_text("ok", encoding="utf-8")
        done(guide)
        self.assertTrue(view.guide_action.isEnabled())
        self.assertFalse(view.guide_button.isHidden())
        self.assertFalse(self.program._busy())
        with mock.patch.object(app.system, "open_view") as open_view:
            view.guide_button.click()
            open_view.assert_called_once_with(guide)

    def test_next_meeting_opens_on_the_tab_of_the_previous_one(self):
        """The notes stay the notes when another meeting is chosen, the transcript stays the transcript; a meeting
        not transcribed yet has no transcript and opens on the minutes, where it says so; the next transcribed one
        is on the transcript again."""
        first, second, third = (self._meeting(f"2026-10-27_1{n}-00") for n in range(3))
        recorded = self._meeting("2026-10-27_14-00", transcribed=False)
        view = self.program.open_meeting(first)
        self.assertEqual(view.tab(), MINUTES)
        view.show_tab(NOTES)
        self.assertEqual(self.program.open_meeting(second).tab(), NOTES)
        self.program.window.meeting.switch_tab()  # Ctrl+3 from the notes, as before: the transcript
        self.assertEqual(self.program.window.meeting.tab(), TRANSCRIPT)
        view = self.program.open_meeting(recorded)
        self.assertEqual(view.tab(), MINUTES)
        self.assertFalse(view.minutes._button.isEnabled())  # "Transcribe the meeting first"
        self.assertEqual(self.program.open_meeting(third).tab(), TRANSCRIPT)

    def test_switch_reuses_view_without_sharing_drafts_or_file_actions(self):
        first, second = (self._meeting(f"2026-10-27_1{n}-00") for n in range(2))
        (first / minutes.FILE).write_text("# First", "utf8")
        (second / minutes.FILE).write_text("# Second", "utf8")
        view = self.program.open_meeting(first)
        view.minutes._toggle_edit()
        view.minutes.edit_item.setPlainText("# Edited")
        view.notepad.editor.insertPlainText("Private draft")
        view.search.setText("first")
        view.minutes.preview.hover("#1")
        with mock.patch.object(view, "setStyleSheet") as restyle:
            self.assertIs(self.program.open_meeting(second), view)
            restyle.assert_not_called()
        self.assertEqual(self.program._transcript_windows, {second: view})
        self.assertEqual((first / minutes.FILE).read_text("utf8").strip(), "# Edited")
        self.assertIn("Private draft", (first / meeting_notes.FILE).read_text("utf8"))
        self.assertFalse((second / meeting_notes.FILE).exists())
        self.assertEqual(view.minutes._rendered[0], "# Second")
        self.assertEqual(view.notepad.editor.toPlainText(), "")
        self.assertEqual(view.minutes.edit_item.toPlainText(), "")
        self.assertFalse(view.minutes.edit_item.document().isUndoAvailable())
        self.assertEqual(view.minutes.preview.folder, second)
        self.assertIsNone(view.minutes.preview.second)
        self.assertEqual(view.search.text(), "")
        self.assertEqual([pathlib.Path(d) for d in view.minutes._watcher.directories()], [second])
        with mock.patch.object(app.system, "open_text") as opened:
            view.file_action.trigger()
            opened.assert_called_once_with(second / transcript.TRANSCRIPT, False)

    def test_recent_meetings_validate_files_and_evict_inactive_sheets(self):
        first, second, third = (self._meeting(f"2026-10-27_1{n}-00") for n in range(3))
        for folder in (first, second, third):
            (folder / minutes.FILE).write_text("# Original", "utf8")
        with mock.patch("knotes.ui.minutes_view.RECENT_SHEETS", 2):
            view = self.program.open_meeting(first, TRANSCRIPT)
            original = view.minutes.sheet
            blocks = view._transcript_blocks
            self.program.open_meeting(second)
            self.program.open_meeting(first)
            self.assertIs(view.minutes.sheet, original)
            self.assertIs(view._transcript_blocks, blocks)
            self.program.open_meeting(third)
            self.assertEqual(set(view.minutes._recent), {first, third})
            (first / minutes.FILE).write_text("# Updated externally", "utf8")
            transcript.fix_phrase(first, 0, "New phrase")
            self.program.open_meeting(first)
            self.assertIsNot(view.minutes.sheet, original)
            self.assertEqual(view._rows[0].phrase_text, "New phrase")
            self.assertEqual(view.minutes._sheets.count(), 2)

    def test_switch_cancelled_on_save_failure_keeps_original_editor(self):
        first, second = (self._meeting(f"2026-10-27_1{n}-00") for n in range(2))
        view = self.program.open_meeting(first)
        view.minutes._start_edit()
        view.minutes.edit_item.setPlainText("Pending changes")
        with (
            mock.patch.object(minutes, "write_draft", side_effect=FULL),
            mock.patch.object(view, "_close_anyway", return_value=False),
        ):
            self.assertIsNone(self.program.open_meeting(second))
        self.assertEqual(view.folder, first)
        self.assertEqual(view.minutes.edit_item.toPlainText(), "Pending changes")
        self.assertEqual(self.program._transcript_windows, {first: view})
        self.assertFalse((second / minutes.FILE).exists())

    def test_bad_destination_does_not_leave_the_view_bound_to_the_wrong_folder(self):
        first, second = (self._meeting(f"2026-10-27_1{n}-00") for n in range(2))
        view = self.program.open_meeting(first)
        with (
            mock.patch.object(view, "refresh", side_effect=ValueError("Invalid metadata")),
            mock.patch.object(self.program, "_show_error") as report,
        ):
            self.assertIsNone(self.program.open_meeting(second))
        report.assert_called_once()
        self.assertEqual(self.program._transcript_windows, {})
        self.assertIsNone(self.program.window.meeting)
        self.assertEqual(self.program.open_meeting(first).folder, first)

    def test_minutes_button_and_place_from_the_minutes_as_before(self):
        """No minutes yet: the minutes tab with its "Write minutes" button; a click on a time in the minutes opens
        the transcript, and the next meeting opens there too."""
        first, second = self._meeting("2026-10-27_10-00"), self._meeting("2026-10-27_11-00")
        view = self.program.open_meeting(first)
        self.assertTrue(view.minutes._button.isEnabled())
        view.minutes.to_place.emit(1.0)
        self.assertEqual(view.tab(), TRANSCRIPT)
        self.assertEqual(self.program.open_meeting(second).tab(), TRANSCRIPT)

    def test_minutes_and_transcript_toasts_open_on_the_minutes(self):
        """The toasts "Minutes ready" and "Transcript ready" open the meeting on the minutes, whatever tab was last,
        and the next meeting opens there too; the meeting open already stays on the tab it shows."""
        first, second, third = (self._meeting(f"2026-10-27_1{n}-00") for n in range(3))
        self.program.settings.open_in = "программе"
        self.program.open_meeting(first).show_tab(NOTES)
        self.program._on_message_answer(second / minutes.FILE, "нажато")
        self.assertEqual(self.program.window.meeting.tab(), MINUTES)
        self.assertEqual(self.program.open_meeting(third).tab(), MINUTES)
        self.program.window.meeting.show_tab(TRANSCRIPT)
        self.program._on_message_answer(first / transcript.TRANSCRIPT, "нажато")
        self.assertEqual(self.program.window.meeting.tab(), MINUTES)
        self.program.window.meeting.show_tab(TRANSCRIPT)
        self.program._on_message_answer(first / transcript.TRANSCRIPT, "нажато")  # "Transcribe again" is done
        self.assertEqual(self.program.window.meeting.tab(), TRANSCRIPT)

    def test_notes_from_the_project_page_open_on_the_notes(self):
        """Also the meeting open already goes to its notes, as before."""
        first, second = self._meeting("2026-10-27_10-00"), self._meeting("2026-10-27_11-00")
        self.program.window.open_notes.emit(first)
        self.assertEqual(self.program.window.meeting.tab(), NOTES)
        self.assertEqual(self.program.open_meeting(second).tab(), NOTES)
        self.program.window.meeting.show_tab(MINUTES)
        self.program.window.open_notes.emit(second)
        self.assertEqual(self.program.window.meeting.tab(), NOTES)


class TestSettingsWindow(unittest.TestCase):
    def test_changes_made_elsewhere_are_not_rolled_back(self):
        """The settings section sends its whole copy: a project renamed on the left and the collapsed recording bar
        stay as they are when a setting is changed in it afterwards."""
        program = program_for(self)
        program.settings.tips_shown = list(settings.ALL_TIPS)
        with mock.patch.object(program, "show_window"), mock.patch.object(program.window, "show_page") as shown:
            program.open_settings()
        page = shown.call_args.args[0]
        self.addCleanup(page.deleteLater)
        program.apply_settings(dataclasses.replace(program.settings, projects=["Остатки"]))
        program.session._bar_collapsed(True)
        page.changed.emit(dataclasses.replace(page.settings, theme="темная"))
        self.assertEqual(
            (program.settings.theme, program.settings.projects, program.settings.bar_collapsed),
            ("темная", ["Остатки"], True),
        )


class TestApplySettings(unittest.TestCase):
    def test_changing_theme_does_not_retry_unavailable_shortcuts(self):
        program = program_for(self)
        program.key_seq = mock.Mock(**{"enable.return_value": False})
        program.mark_hotkey = mock.Mock(**{"enable.return_value": False})
        program.notes_hotkey = mock.Mock(**{"enable.return_value": False})
        with mock.patch.object(program, "_apply_theme") as apply_theme:
            program.apply_settings(dataclasses.replace(program.settings, theme="светлая"))
        apply_theme.assert_called_once()
        for shortcut in (program.key_seq, program.mark_hotkey, program.notes_hotkey):
            shortcut.enable.assert_not_called()
        program.notify.assert_not_called()

    def test_refused_shortcuts_and_unsaved_settings_are_reported(self):
        """The settings window shows what was typed; what Windows and the disk did not take is said by the app."""
        program = program_for(self)
        program.mark_hotkey = mock.Mock(**{"enable.return_value": False})
        with mock.patch.object(app.settings, "save", side_effect=FULL), self.assertLogs(app.log, "WARNING"):
            program.apply_settings(dataclasses.replace(program.settings, mark_hotkey="Ctrl+Alt+R"))
        headings = [c.args[0] for c in program.notify.call_args_list]
        self.assertIn(app.tr("Settings not saved"), headings)
        self.assertIn(app.tr("Shortcut not available"), headings)
        self.assertEqual(program.settings.mark_hotkey, "Ctrl+Alt+R")  # the app goes on with the new settings


class TestHelpers(unittest.TestCase):
    def test_navigation_reuses_list_only_for_current_folder(self):
        program = program_for(self)
        root = program.settings.recordings
        program._list_cache = root, [catalog.Meeting(root / "demo", catalog.READY, project="Склад")]
        with mock.patch.object(catalog, "list_", return_value=[]) as read:
            self.assertEqual(program._projects(), ["Склад"])
            read.assert_not_called()
            program.settings.recordings_folder = str(root / "another")
            self.assertEqual(program._projects(), [])
            read.assert_called_once_with(root / "another")

    def test_section_navigation_does_not_reload_hidden_list(self):
        program = program_for(self)
        program._list_cache = program.settings.recordings, []
        with (
            mock.patch.object(program, "_refresh_window") as refresh,
            mock.patch.object(program, "check_updates"),
            mock.patch.object(app.system, "bring_to_front"),
        ):
            program.window._section_chosen("справка")
            page = program.window.page
            program.window._section_chosen("справка")
            self.assertIs(program.window.page, page)
            refresh.assert_not_called()
            program.window._section_chosen("встречи")
            refresh.assert_called_once_with(always=True)

    def test_projects_and_recognition_params_in_one_place(self):
        program = program_for(self)
        folder = program.settings.recordings / "2026-10-27_10-00"
        folder.mkdir()
        (folder / "микрофон.flac").write_bytes(b"x")
        catalog.set_(folder, project="Склад")
        program.settings.projects = ["Остатки"]
        self.assertEqual(program._projects(), ["Остатки", "Склад"])
        program.settings.delete_audio_after = 0
        params, delete_after = program._recognition_params()
        self.assertIs(params.cancel, program.jobs.cancel)
        self.assertTrue(delete_after)


class TestQuit(unittest.TestCase):
    def setUp(self):
        self.program = program_for(self)
        self.program.server, self.program.lock = mock.Mock(), mock.Mock()
        self.folder = self.program.settings.recordings / "2026-10-27_10-00"
        self.folder.mkdir()
        patch = mock.patch.object(app, "QApplication")
        self.qt = patch.start()
        self.addCleanup(patch.stop)

    def _answer(self, answer: QMessageBox.StandardButton) -> mock._patch:
        return mock.patch.object(app.QMessageBox, "question", return_value=answer)

    def test_exit_during_transcription_asks_first(self):
        """Exiting while a meeting is transcribed or minutes are written asks, as during a recording."""
        self.program.busy_items[self.folder] = Busy.TRANSCRIBING
        with self._answer(QMessageBox.StandardButton.No) as asked:
            self.program.quit_app()
        asked.assert_called_once()
        self.qt.exit.assert_not_called()
        self.program.server.close.assert_not_called()
        with self._answer(QMessageBox.StandardButton.Yes):
            self.program.quit_app()
        self.qt.exit.assert_called_once()
        self.program.lock.unlock.assert_called_once()

    def test_exit_during_recording_saves_it_first(self):
        """The window does not freeze for a minute waiting for the recording: a toast says it is being saved, a new
        start no longer talks to this copy, and the lock is let go once the recording is saved."""
        self.program.session.recording = mock.Mock(folder=self.folder, duration=mock.Mock(return_value=5.0))
        with self._answer(QMessageBox.StandardButton.Yes):
            self.program.quit_app()
        self.program.server.close.assert_called_once()
        self.assertIn("Сохраняю запись", self.program.notify.call_args.args[0])
        self.qt.exit.assert_not_called()
        self.program.lock.unlock.assert_not_called()
        self.program.session._on_end(self.folder, "")
        self.program._notify_with_buttons.assert_not_called()  # no "Transcribe?" while exiting
        self.qt.exit.assert_called_once()
        self.program.lock.unlock.assert_called_once()

    def test_meeting_that_keeps_its_edit_keeps_the_app(self):
        """The open meeting can't save its edit and the user keeps it: the exit stops before anything is let go,
        the app stays whole and can be exited later."""
        with mock.patch.object(self.program.window, "close", return_value=False):
            self.program.quit_app()
        self.program.server.close.assert_not_called()
        self.program.lock.unlock.assert_not_called()
        self.qt.exit.assert_not_called()
        self.assertFalse(self.program.jobs.cancel.is_set())
        with mock.patch.object(self.program.window, "close", return_value=True):
            self.program.quit_app()
        self.qt.exit.assert_called_once()

    def test_exit_asked_once_at_a_time(self):
        """A second Exit or --quit while the question is open does not run the exit again."""
        self.program.session.recording = mock.Mock(folder=self.folder, duration=mock.Mock(return_value=5.0))

        def answer(*_arguments: object) -> QMessageBox.StandardButton:
            self.program.quit_app()
            return QMessageBox.StandardButton.Yes

        with mock.patch.object(app.QMessageBox, "question", side_effect=answer):
            self.program.quit_app()
        self.program.recording.stop.assert_called_once()

    def test_notes_that_cannot_be_saved_are_not_lost_by_the_exit(self):
        self.program.session.recording = mock.Mock(folder=self.folder, duration=mock.Mock(return_value=5.0))
        self.program.session._notepad = mock.Mock(folder=self.folder)
        self.program.session._notepad.notepad.save.return_value = False
        self.program.session._notepad.notepad.failure.text.return_value = failures.text(FULL)
        with mock.patch.object(
            app.QMessageBox, "question", side_effect=[QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No]
        ) as asked:
            self.program.quit_app()
        self.assertIn("Выйти и потерять их?", asked.call_args.args[2])
        self.program.recording.stop.assert_not_called()
        self.program.server.close.assert_not_called()

    def test_background_jobs_do_not_keep_the_process(self):
        self.assertEqual(self.program.wait_background(0), 0)
        gate = threading.Event()
        self.program.jobs.minutes_pool.start(gate.wait)
        self.addCleanup(gate.set)
        with mock.patch.object(app, "WAIT_BACKGROUND_S", 0.1), mock.patch.object(app.os, "_exit") as exited:
            self.program.wait_background(3)
        exited.assert_called_once_with(3)


class TestStart(unittest.TestCase):
    def test_failed_start_is_explained(self):
        """A start that fails says so in words, with the log to look at, instead of nothing at all."""
        hooks = (sys.excepthook, threading.excepthook)
        self.addCleanup(lambda: (setattr(sys, "excepthook", hooks[0]), setattr(threading, "excepthook", hooks[1])))
        with (
            mock.patch.object(app.journal, "setup"),
            mock.patch.object(app, "_translator"),
            mock.patch.object(app.style, "PopupHider"),
            mock.patch.object(app, "App", side_effect=PermissionError(13, "Access is denied", "настройки.json")),
            mock.patch.object(app.QMessageBox, "critical") as told,
            self.assertLogs(app.log, "ERROR"),
        ):
            self.assertEqual(app.run(mock.Mock(), mock.Mock(), ["knotes"]), 1)
        self.assertIn("Нет доступа", told.call_args.args[2])
        self.assertIn("журнал.log", told.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
