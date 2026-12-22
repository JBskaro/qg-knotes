# SPDX-License-Identifier: GPL-3.0-only
import unittest
from unittest import mock

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtTest import QTest

from knotes import catalog, minutes, notebook, tasks, video_guide
from knotes.ui import source_preview
from knotes.ui.meeting_view import MINUTES, TRANSCRIPT
from knotes.ui.quick_open import Target, targets
from tests import test_app, test_meeting_jobs, test_video_guide


class TestWorkspace(unittest.TestCase):
    def setUp(self):
        self.p = test_app.program_for(self)
        self.w = self.p.window
        self.root = self.p.settings.recordings
        self.folder = self.root / "2026-12-18_10-00"
        self.folder.mkdir()
        test_video_guide.TestVideoGuide.create_transcript(self.folder)
        (self.folder / minutes.FILE).write_text("# Test\n\n## Решения\n\n1. Save it [00:03]", "utf8")
        catalog.set_(self.folder, project="Demo", title="Example")
        self.task = tasks.add(self.root, "Check delivery", "Demo")
        self.note = notebook.save(self.root, notebook.Note(title="Feedback", text="Draft"), notebook.Note())
        self.rows = catalog.list_(self.root)
        self.p._list_cache = self.root, self.rows
        self.p.show_window = mock.Mock()
        self.p._refresh_window = mock.Mock()
        self.w.show_meetings(self.rows, {}, {}, None)
        self.w.recordings_folder = self.root
        self.w.resize(1380, 780)
        self.w.show()
        self.addCleanup(self.close_views)

    def close_views(self):
        self.w.close()
        self.p.list_pool.waitForDone()
        QThreadPool.globalInstance().waitForDone()
        test_app.qt.processEvents()

    def test_quick_open_and_beside(self):
        (self.folder / video_guide.FILE).write_text("guide", "utf8")
        found = targets(self.root, [], ["note:" + self.note.id])
        self.assertEqual(found[0].kind, "note")
        self.assertEqual({i.kind for i in found}, {"task", "meeting", "note", "project", "guide"})
        self.p.workspace.quick()
        dialog = self.p.workspace._switcher
        test_meeting_jobs.wait_for(lambda: dialog.listing.topLevelItemCount())
        dialog.query.setText("feed")
        self.assertEqual(dialog.listing.topLevelItemCount(), 1)
        QTest.keyClick(dialog.query, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        test_app.qt.processEvents()
        self.assertIsNotNone(self.p.workspace.editor)
        self.assertEqual(self.p.workspace.editor.title.text(), "Feedback")
        self.p.workspace.editor.title.setText("Revised")
        self.p.open_notebook()
        self.assertIsNone(self.p.workspace.editor)
        self.assertEqual(notebook.list_(self.root)[0].title, "Revised")
        self.p.workspace.meeting_beside(self.folder)
        self.assertIsNotNone(self.p.workspace.side)

    def test_real_navigation_and_task_filters(self):
        self.p.open_notebook()
        page = self.w.page
        self.w.search.setText("feed")
        page.body.moveCursor(page.body.textCursor().MoveOperation.End)
        cursor = page.body.textCursor().position()
        self.p.open_tasks(None)
        board = self.w.page
        test_meeting_jobs.wait_for(lambda: board.isEnabled())
        board.filters["приоритет"].select("срочный")
        self.p.open_notebook()
        self.assertIs(self.w.page, page)
        self.assertTrue(page.isVisible())
        self.assertEqual(self.w.search.text(), "feed")
        self.assertEqual(page.body.textCursor().position(), cursor)
        self.p.workspace.choose(Target("task", self.task.key, "Check"), False)
        test_meeting_jobs.wait_for(lambda: board.panel.key() == self.task.key)
        self.assertIs(self.w.page, board)
        self.assertEqual(board.panel.key(), self.task.key)
        self.assertEqual(board.filters["приоритет"].value, "срочный")
        self.assertEqual(self.w.section, "задачи")

    def test_source_preview_and_workspace(self):
        view = self.p.open_meeting(self.folder, MINUTES)
        snippet = source_preview.excerpt(self.folder, 3)
        self.assertEqual(snippet, ("Я", "Save it", False))
        view.minutes.preview.hover("#3")
        test_meeting_jobs.wait_for(view.minutes.preview.isVisible)
        self.assertTrue(view.minutes.preview.isVisible())
        self.assertFalse(view.minutes.preview.play.isEnabled())
        view.minutes.preview.dismiss()
        view.show_tab(TRANSCRIPT)
        view.take_note.emit()
        self.assertIsNotNone(self.p.workspace.editor)
        self.p.workspace.editor.body.insertPlainText("A new note")
        self.assertTrue(self.p.workspace.close_side())
        self.assertEqual(len(notebook.list_(self.root)), 2)
        self.p.open_notebook()
        self.assertTrue(self.w.close())
        self.p.workspace.reset()
        self.w.show()
        self.p.workspace.restore(self.rows)
        self.assertEqual(self.w.section, "блокнот")
        self.assertEqual(self.w.meeting.folder, self.folder)
        self.assertEqual(self.w.meeting.tab(), TRANSCRIPT)

    def test_invalid_workspace_does_not_open_external_documents(self):
        self.p.workspace.pending = True
        self.p.workspace.state = {"folder": "..", "section": "настройки", "scroll": "bad"}
        self.p.workspace.restore(self.rows)
        self.assertIsNone(self.w.meeting)
        self.assertIsNone(self.w.page)
        self.p.workspace.choose(Target("meeting", "..", "bad"), False)
        self.assertIsNone(self.w.meeting)
