# SPDX-License-Identifier: GPL-3.0-only
"""Button wiring with isolated meeting folders and no access to real providers."""

import gc
import pathlib
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QToolButton,
    QRadioButton,
    QAbstractButton,
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QInputDialog,
    QMessageBox,
)

from knotes import video_guide
from knotes.language import tr
from knotes.ui import guide_preview, style
from knotes.ui.meeting_view import MeetingView
from knotes.ui.minutes_view import InstructionDialog
from knotes.ui.toast import Toast
from knotes.ui.meeting_row import RecognitionErrorDialog
from knotes.ui.notebook_page import NotebookPage
from knotes.ui.recording_bar import RecordingBar
from knotes.ui.vocabulary_window import VocabularyDialog
from tests import (
    test_app,
    test_board_settings,
    test_models_window,
    test_live_notepad,
    test_setup_wizard,
    test_meeting_view,
    test_meetings_window,
    test_project_page,
    test_settings_window,
    test_summary_window,
    test_tasks_window,
)


def button(widget, label):
    return next(
        b
        for b in widget.findChildren(QAbstractButton)
        if tr(label) in (b.text().strip(), b.toolTip(), b.accessibleName())
    )


class TestControls(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self.release_windows, set(QApplication.topLevelWidgets()))

    @staticmethod
    def release_windows(existing):
        # Destroy test-owned windows on the GUI thread before Python collects cyclic wrappers.
        for widget in QApplication.topLevelWidgets():
            if widget not in existing and widget.parentWidget() is None:
                widget.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        gc.collect()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)

    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        return case

    def popup(self, control):
        self.assertTrue(control.isEnabled())
        opened = mock.Mock()
        menu = control.menu()
        menu.aboutToShow.connect(opened)
        QTimer.singleShot(0, menu.close)
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        opened.assert_called_once()

    def test_notebook_menus(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        page = NotebookPage(root, ["A"])
        self.addCleanup(page.close)
        page.show()
        for item in (page.project_button, page.heading, button(page, "Lists"), button(page, "Table")):
            self.popup(item)

    def test_board_menus(self):
        case = self.fixture(test_board_settings.TestLabelsTab)
        self.popup(button(case.labels, "Label color"))
        count = len(case.labels.names)
        next(b for b in case.labels.findChildren(QAbstractButton) if b.objectName() == "назад").click()
        self.assertEqual(len(case.labels.names), count + 1)
        case.dialog.show_tab(test_board_settings.COLUMNS)
        control = next(b for b in case.page.findChildren(QToolButton) if b.menu() and b.isEnabled() and b.isVisible())
        self.popup(control)
        case.dialog.close()
        view = case.window
        self.popup(view._project_button)
        for control in view.filters.values():
            self.popup(control)
        view.new_task()
        self.popup(view.panel._labels_button)

    def test_summary_menus(self):
        filters = self.fixture(test_summary_window.TestSummaryWindow).window.filters
        self.popup(filters._period)
        self.popup(filters._project)

    def test_local_model_radio_and_languages(self):
        case = self.fixture(test_models_window.TestModelsWindow)
        for model in case.catalog:
            test_models_window._download(case.folder, model)
        window = case.window()
        chosen = []
        window.chosen.connect(chosen.append)
        for tab in window.findChild(style.Segments).findChildren(QAbstractButton):
            tab.click()
        next(b for b in window.findChildren(QRadioButton) if not b.isChecked()).click()
        self.assertTrue(chosen)

    def test_meeting_actions_and_safe_cancel(self):
        case = self.fixture(test_meetings_window.TestMeetingsList)
        window = case.window
        row = window.list_.itemWidget(case._element(case.ready_one))

        def choose(label):
            def activate():
                menu = QApplication.activePopupWidget()
                if menu:
                    menu.close()
                    for action in menu.actions():
                        if action.text() == tr(label):
                            action.trigger()
                            break

            QTimer.singleShot(0, activate)
            button(row, "More").click()

        with mock.patch.object(QInputDialog, "getText", return_value=("", False)) as ask:
            choose("Rename")
            ask.assert_called_once()
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as ask:
            choose("Delete")
            ask.assert_called_once()
            self.assertEqual(ask.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertTrue(case.ready_one.exists())
        choose("Открыть расшифровку")
        self.assertEqual(case.opened_all, [case.ready_one])

    def test_meeting_options_and_guides(self):
        case = self.fixture(test_meetings_window.TestMeetingsList)
        window = case.window
        with mock.patch.object(QInputDialog, "getText", return_value=("", False)) as ask:
            button(window, "New project").click()
            ask.assert_called_once()
        row = window.list_.itemWidget(case._element(case.recorded))
        QTimer.singleShot(0, lambda: QApplication.activePopupWidget().close())
        button(row, "More").click()
        requests = []
        window.recognize.connect(requests.append)
        row._button.click()
        self.assertEqual(requests, [[case.recorded]])
        button(window, "Hide the meeting list  Ctrl+2").click()
        self.assertTrue(window.meetings_column.isHidden())
        view = MeetingView(case.ready_one)
        self.addCleanup(view.close)
        view.show()
        self.popup(view.minutes._copy_button)
        self.popup(view.minutes._more)
        guide = case.ready_one / video_guide.COMBINED
        guide.write_text("test", encoding="utf8")
        view.minutes.folder_changed.emit(str(case.ready_one))
        self.assertFalse(view.combined_button.isHidden())
        with mock.patch("knotes.system.open_view") as open_view:
            view.combined_button.click()
            open_view.assert_called_once_with(guide)
        for item in view.notepad.tabs.findChildren(QAbstractButton):
            item.click()
        view.notepad.agenda._header.click()
        more = next(b for b in view.findChildren(QToolButton) if b.menu() and b.toolTip() == tr("More"))
        self.popup(more)

    def test_tray_exit_requests_shutdown(self):
        program = test_app.program_for(self)
        with mock.patch.object(program, "quit_app") as quit_app:
            menu = program._menu()
            self.addCleanup(menu.deleteLater)
            menu.actions()[-1].trigger()
            quit_app.assert_called_once()

    def test_prompt_save_failure_keeps_draft(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch("knotes.settings.data_folder", return_value=root))
        for video in (False, True):
            dialog = InstructionDialog(video=video)
            self.addCleanup(dialog.deleteLater)
            dialog.show()
            dialog.text.setPlainText("draft")
            with (
                mock.patch("knotes.minutes.set_instruction", side_effect=OSError("disk")),
                mock.patch.object(style, "ask") as warn,
            ):
                button(dialog, "Save").click()
                warn.assert_called_once()
            self.assertTrue(dialog.isVisible())
            self.assertEqual(dialog.text.toPlainText(), "draft")
            button(dialog, "Save").click()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
            other = InstructionDialog(video=video)
            self.addCleanup(other.deleteLater)
            self.assertEqual(other.text.toPlainText().strip(), "draft")
            button(other, "Restore default").click()
            self.assertNotEqual(other.text.toPlainText().strip(), "draft")
            button(other, "Cancel").click()
            self.assertEqual((root / other.default.name).read_text(encoding="utf8").strip(), "draft")

    def test_notification_and_report(self):
        for key in ("yes", "later"):
            note = Toast("Test", "Message", [("yes", "OK"), ("later", "Later")], False)
            picked = []
            note.choice.connect(picked.append)
            note.findChildren(QAbstractButton)[int(key == "later")].click()
            self.assertEqual(picked, [key])
        view = self.fixture(test_meeting_view.TestMeetingView).window.minutes
        view._report("copied")
        self.assertTrue(view._message_timer.isActive())
        view._report("disk error", persistent=True)
        self.assertFalse(view._message_timer.isActive())
        self.assertEqual(view.result.text(), "disk error")

    def test_recording_controls(self):
        bar = RecordingBar(False)
        self.addCleanup(bar.close)
        events = []
        bar.pause.connect(bar.set_pause)
        bar.pause.connect(events.append)
        bar.collapsed.connect(events.append)
        for label in ("mark", "note", "stop"):
            getattr(bar, label).connect(lambda key=label: events.append(key))
        for control in (bar._pause, bar._pause, bar._mark, bar._note, bar._collapse, bar._collapse, bar._stop):
            control.click()
        self.assertEqual(events, [True, False, "mark", "note", True, False, "stop"])

    def test_meeting_controls(self):
        window = self.fixture(test_meetings_window.TestMeetingsList).window
        start = mock.Mock()
        window.start_recording.connect(start)
        window.recording.click()
        start.assert_called_once()
        dialog = RecognitionErrorDialog(window, "test", "reason")
        button(dialog, "Open settings").click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_meeting_navigation(self):
        view = self.fixture(test_meeting_view.TestMeetingView).window
        expand = mock.Mock()
        view.expand.connect(expand)
        view.full_width_button.click()
        expand.assert_called_once()
        for tab in view.tabs.findChildren(QAbstractButton):
            tab.click()
        view.search.setText("ё")
        for arrow in view._arrows:
            arrow.click()
        for label in ("Smaller  Ctrl+mouse wheel", "Larger  Ctrl+mouse wheel"):
            button(view, label).click()
        view.participants_button.click()
        toggle = button(view, "Show only their lines")
        toggle.click()
        toggle.click()
        self.assertFalse(toggle.isChecked())

    def test_notebook_toolbar(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        page = NotebookPage(root, ["A"])
        self.addCleanup(page.close)
        button(page, "New note").click()
        page.body.setPlainText("Sample")
        page.body.selectAll()
        for toggle in page._styles.values():
            toggle.click()
        with mock.patch.object(QInputDialog, "getText", return_value=("https://example.org", True)):
            button(page, "Insert link").click()
        button(page, "Clear formatting").click()
        page.more.click()
        menu = QApplication.activePopupWidget()
        self.assertIsNotNone(menu)
        menu.close()
        self.assertTrue(page.save())
        page.archive.click()
        self.assertEqual(page.list_.count(), 0)
        page.archive.click()
        self.assertEqual(page.list_.count(), 1)

    def test_task_creation_archive_and_close(self):
        view = self.fixture(test_tasks_window.BoardCase).window
        view.archive.click()
        self.assertTrue(view.archive.isChecked())
        view.archive.click()
        button(view, "+  Task").click()
        self.assertFalse(view.panel.isHidden())
        button(view.panel, "Close  Esc").click()
        self.assertTrue(view.panel.isHidden())

    def test_project_and_summary(self):
        page = self.fixture(test_project_page.TestPrepareQuestions)._page()
        opened = mock.Mock()
        page.board.connect(opened)
        button(page, "Project board").click()
        opened.assert_called_once_with("Склад")
        with mock.patch.object(QGuiApplication, "clipboard") as cb:
            button(page, "Copy agenda").click()
            cb.return_value.setText.assert_called_once()
        page.for_model.click()
        self.assertTrue(page.save())
        filters = self.fixture(test_summary_window.TestSummaryWindow).window.filters
        filters._back.click()
        self.assertEqual(filters.shift, 1)
        filters._forward.click()
        self.assertEqual(filters.shift, 0)

    def test_live_notes_and_ask(self):
        case = self.fixture(test_live_notepad.TestLivePanel)
        window = case._window(case.flow)
        notes = window.notepad
        notes.editor.insertPlainText("Review")
        button(notes, "Only me").click()
        button(notes, "Mark this moment of the recording with a star").click()
        for item in notes.findChildren(QAbstractButton):
            if item.objectName() == "вид" and item.text().isalpha():
                item.click()
        panel = window.live_panel
        panel.question.setText("test")
        panel.ask_button.click()
        self.assertEqual(len(case.jobs), 1)
        button(window, "Hide the notepad, recording goes on  Esc").click()
        self.assertTrue(window.isHidden())

    def test_board_settings_and_checklist(self):
        view = self.fixture(test_tasks_window.BoardCase).window
        dialog = view.board_settings()
        self.addCleanup(dialog.close)
        for tab in dialog.tabs.findChildren(QAbstractButton):
            tab.click()
        button(dialog, "Close").click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        view.new_task()
        panel = view.panel
        panel.heading.setPlainText("Test")
        self.assertTrue(panel.checklist.add("Item"))
        panel.checklist.findChild(QCheckBox).click()
        self.assertTrue(panel.checklist.items()[0].is_done)

    def test_setup_key_check(self):
        wizard = self.fixture(test_setup_wizard.TestWizard).window
        wizard._key.setText("test")
        with mock.patch("knotes.providers.check_key", return_value="") as verify:
            wizard._verify.click()
            verify.assert_called_once()

    def test_settings_routes(self):
        case = self.fixture(test_settings_window.TestSettingsWindow)
        w = case.window
        service = w.minutes._service
        service._eye.click()
        self.assertTrue(service._eye.isChecked())
        service._eye.click()
        with mock.patch.object(service, "_ask") as fetch:
            service._refresh.click()
            fetch.assert_called_once()
        check = mock.Mock()
        w.program.check_updates.connect(check)
        button(w, "Проверить обновления").click()
        check.assert_called_once()
        with mock.patch.object(QGuiApplication, "clipboard") as cb:
            button(w, "Copy config for Claude").click()
            cb.return_value.setText.assert_called_once()
        with mock.patch("knotes.ui.settings_minutes.InstructionDialog") as dialog:
            w.minutes._instruction.click()
            dialog.assert_called_once_with(w.minutes, video=False)
            button(w, "Video guide instructions").click()
            dialog.assert_called_with(w.minutes, video=True)
        with mock.patch.object(VocabularyDialog, "exec", return_value=0) as dialog:
            w.recognition.vocabulary.click()
            dialog.assert_called_once()
        with mock.patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as pick:
            button(w.meetings, "Add app").click()
            pick.assert_called_once()
        with mock.patch.object(QFileDialog, "getExistingDirectory", return_value="") as pick:
            button(w, "Change").click()
            pick.assert_called_once()
        checkbox = w.meetings.findChild(QCheckBox)
        initial = checkbox.isChecked()
        checkbox.click()
        self.assertNotEqual(checkbox.isChecked(), initial)
        button(w.program, "Turn off shortcut").click()
        self.assertTrue(case.changes)

    def test_vocabulary_buttons(self):
        dialog = VocabularyDialog([])
        self.addCleanup(dialog.close)
        delete = button(dialog, "Delete")
        self.assertFalse(delete.isEnabled())
        button(dialog, "Add word").click()
        self.assertTrue(delete.isEnabled())
        delete.click()
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertFalse(delete.isEnabled())
        button(dialog, "Done").click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_preview_and_cancel(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        image = QImage(32, 32, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.white)
        image.save(str(root / "test.png"))
        frames = [video_guide.Frame(root / name, 1, (root / "test.png").read_bytes()) for name in ("a", "b")]
        folders = [frame.folder for frame in frames]
        for label, expected in (("Cancel", []), ("Prepare screenshots", folders)):
            QTimer.singleShot(0, lambda name=label: button(QApplication.activeModalWidget(), name).click())
            self.assertEqual(guide_preview.order(None, folders), expected)
        dialog = guide_preview.Preview(None, frames, "example.org", " ", False)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.send.isEnabled())
        dialog.model.setText("vision")
        self.assertTrue(dialog.send.isEnabled())
        self.assertFalse(dialog.review.isChecked())
        warning = dialog.warning.text()
        dialog.review.click()
        self.assertNotEqual(warning, dialog.warning.text())
        button(dialog, "Clear selection").click()
        self.assertEqual(dialog.selected(), [])
        dialog.listing.item(0).setCheckState(Qt.CheckState.Checked)
        self.assertFalse(dialog.send.isEnabled())
        button(dialog, "Select all").click()
        self.assertEqual(dialog.selected(), frames)
        dialog.send.click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        local = guide_preview.Preview(None, frames, "", "", False)
        self.assertTrue(local.send.isEnabled())
        button(local, "Cancel").click()
        self.assertEqual(local.result(), QDialog.DialogCode.Rejected)

    def test_cancel_stops_active_decoder(self):
        stopped = threading.Event()

        def wait(**_kwargs):
            stopped.set()
            raise subprocess.TimeoutExpired("ffmpeg", 0.25)

        with (
            mock.patch.object(video_guide.system, "ffmpeg", return_value="ffmpeg"),
            mock.patch.object(subprocess, "Popen") as start,
        ):
            process = start.return_value.__enter__.return_value
            process.poll.return_value = None
            process.communicate.side_effect = lambda **kw: wait(**kw) if kw else (b"", None)
            with self.assertRaises(InterruptedError):
                video_guide._run([], "", [], stopped)
            process.kill.assert_called_once()
