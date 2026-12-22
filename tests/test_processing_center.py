# SPDX-License-Identifier: GPL-3.0-only

import datetime
import json
import pathlib
import tempfile
import threading
import unittest
from unittest import mock

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from knotes import activity, catalog, minutes, providers, screen, screen_privacy, spending, summary, video_guide
from knotes.ui import activity_page, frame_edit, guide_library, guide_preview, style
from tests import test_app, test_meeting_jobs, test_video_guide

APP = QApplication.instance() or QApplication([])


class TestCenter(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "2026-10-14_12-00"
        self.folder.mkdir()
        test_video_guide.TestVideoGuide.create_transcript(self.folder)
        self.log = activity.Activity(self.root)

    def test_interrupted_and_missing(self):
        row = activity.Item(activity.GUIDE, [self.folder.name], "Film")
        self.log.begin(row)
        row.options = {"frames": {"a": [1, 2]}}
        self.log.save()
        fresh = activity.Activity(self.root)
        (recovered,) = fresh.items
        self.assertEqual(recovered.state, "paused")
        self.assertEqual(recovered.options, row.options)
        self.assertEqual(recovered.folders(self.root), [self.folder])
        recovered.names = [".."]
        self.assertFalse(recovered.folders(self.root))
        fresh.path.write_text('[{},null,{"kind":"weird"}]', encoding="utf8")
        self.assertEqual(activity.Activity(self.root).items, [])
        fresh.path.write_text("{", encoding="utf8")
        self.assertTrue(activity.Activity(self.root).problem)

    def test_queue_cancellation_does_not_cancel_next_meeting(self):
        program = test_app.program_for(self)
        root = program.settings.recordings
        folders = [root / f"2026-10-14_12-0{i}" for i in range(2)]
        for folder in folders:
            folder.mkdir()
        program.jobs.pool.setMaxThreadCount(1)
        calls = []
        with (
            mock.patch(
                "knotes.meeting_jobs.run_in_background", side_effect=lambda _, run, done: calls.append((run, done))
            ),
            mock.patch("knotes.meeting_jobs.recognize_folder", return_value=folders[1] / "result.md") as recognize,
            mock.patch.object(program, "_refresh_window"),
        ):
            for folder in folders:
                program.recognize(folder)
            program.history.stops[activity.SPEECH, folders[0].name].set()
            with self.assertRaises(providers.Cancelled) as caught:
                calls[0][0]()
            calls[0][1](caught.exception)
            calls[1][1](calls[1][0]())
        self.assertEqual([i.state for i in program.history.items], ["done", "cancelled"])
        recognize.assert_called_once()
        self.assertFalse(recognize.call_args.args[1].cancel.is_set())

    def test_cancel_before_minutes_request(self):
        stop = threading.Event()
        service = providers.find("openrouter", "протоколы")
        params = minutes.Params(service, "dummy", service.model, "", cancel=stop)
        stop.set()
        with mock.patch.object(providers, "model_answer") as call, self.assertRaises(providers.Cancelled):
            minutes.request_text(params, "", "input")
        call.assert_not_called()

    def test_download_progress_and_errors(self):
        from knotes.ui.setup_wizard import ModelDownload

        program = test_app.program_for(self)
        job = ModelDownload("GigaAM")
        job.track(program.window, "gigaam")
        key = (activity.DOWNLOAD, "gigaam")
        job.progress.emit(2500000000, 5000000000)
        self.assertEqual(program.history.progress[key].total, 5000000000)
        with mock.patch("knotes.ui.setup_wizard._tell"):
            job._done(providers.ProviderError("offline"))
        self.assertEqual(program.history.items[0].state, "failed")
        self.assertNotIn(key, program.history.progress)
        program._show_error(ValueError("example"))
        self.assertIn("example", activity.Activity(program.settings.recordings).items[0].detail)

    def test_resume_from_center_to_preview_without_automatic_send(self):
        program = test_app.program_for(self)
        folder = program.settings.recordings / self.folder.name
        folder.mkdir()
        test_video_guide.TestVideoGuide.create_transcript(folder)
        test_video_guide.TestVideoGuide.video(folder / screen.VIDEO_FILE)
        images = video_guide.prepare(folder)
        options = {"frames": {folder.name: [frame_edit.snapshot(images[0])]}, "model": "vision", "review": True}
        row = activity.Item(activity.GUIDE, [folder.name], "Test", "paused", options=options)
        service = providers.find("openrouter", "протоколы")
        params = minutes.Params(service, "dummy", service.model, "")

        def decline(dialog):
            self.assertEqual(dialog.selected(), images[:1])
            self.assertEqual(dialog.model.text(), "vision")
            self.assertTrue(dialog.review.isChecked())
            return False

        with (
            mock.patch.object(minutes, "params", return_value=params),
            mock.patch("knotes.app.run_in_background", side_effect=lambda _, run, done: done(run())),
            mock.patch.object(guide_preview.Preview, "exec", decline),
            mock.patch.object(minutes, "request_text") as send,
        ):
            program._retry(row)
        self.assertFalse(program._busy())
        self.assertEqual(program.history.items[0].state, "cancelled")
        send.assert_not_called()

    def test_stop_retry_open_clear(self):
        row = activity.Item(activity.SPEECH, [self.folder.name], "Name")
        stop = threading.Event()
        self.log.begin(row, stop)
        page = activity_page.ActivityPage(self.log)
        self.addCleanup(page.deleteLater)
        self.log.started.emit(row.key)
        self.log.advanced.emit(row.key, 3, 4)
        page.refresh()
        self.assertIn("75%", page.listing.topLevelItem(0).text(2))
        with mock.patch.object(style, "confirm", side_effect=[False, True, True]):
            page.action.click()
            self.assertFalse(stop.is_set())
            page.action.click()
            self.assertTrue(stop.is_set())
            self.log.finish(row.key, providers.ProviderError("offline"))
            page.refresh()
            self.assertIn("offline", page.message.text())
            retried = []
            page.retry.connect(retried.append)
            page.action.click()
            self.assertEqual(retried, [row])
            again = activity.Item(row.kind, row.names, row.title)
            self.log.begin(again)
            self.log.finish(again.key, None)
            page.refresh()
            opened = []
            page.open_result.connect(opened.append)
            page.action.click()
            self.assertEqual(opened, [again])
            page.clear.click()
            self.assertEqual(activity.Activity(self.root).items, [])

    def test_activity_button_and_popup_preserve_current_page(self):
        program = test_app.program_for(self)
        button = program.window.activity_button
        self.assertTrue(button.isHidden())
        history = program.history
        job = activity.Item(activity.SPEECH, ["one"], "First")
        history.begin(job)
        history.started.emit(job.key)
        history.advanced.emit(job.key, 1, 2)
        button.refresh()
        self.assertFalse(button.isHidden())
        self.assertEqual(button.bar.value(), 50)
        history.begin(activity.Item(activity.SPEECH, ["two"], "Second"))
        button.refresh()
        self.assertEqual(button.text(), "2")
        program.open_help()
        page = program.window.page
        button.click()
        self.assertIsInstance(button.page, activity_page.ActivityPage)
        self.assertIs(program.window.page, page)
        self.assertEqual(button.page.listing.topLevelItemCount(), 2)
        button.popup.hide()
        history.finish(job.key, None)
        history.finish((activity.SPEECH, "two"), None)
        button.refresh()
        self.assertTrue(button.isHidden())
        button.toggle()
        self.assertEqual(len(button.page.rows), 2)
        button.popup.hide()

    def test_activity_retains_problems_until_resolved(self):
        program = test_app.program_for(self)
        button, history = program.window.activity_button, program.history
        history.begin(activity.Item(activity.GUIDE, ["one", "two"], "Guide", "paused"))
        button.refresh()
        self.assertIn("!", button.text())
        history.clear()
        history.problem = "Read error"
        button.refresh()
        self.assertFalse(button.isHidden())
        history.clear()
        button.refresh()
        self.assertTrue(button.isHidden())

    def test_navigation(self):
        program = test_app.program_for(self)
        program.window._section_chosen("инструкции")
        page = program.window.page
        self.assertIsInstance(page, guide_library.Library)
        test_meeting_jobs.wait_for(page.refresh.isEnabled)
        self.assertFalse(page.view.isEnabled())

    def test_existing_guides_and_filter(self):
        for name in (video_guide.FILE, video_guide.COMBINED):
            (self.folder / name).write_text("ok", encoding="utf8")
        catalog.set_(self.folder, project="Project X")
        entries = guide_library.scan(self.root)
        self.assertEqual(len(entries), 2)
        page = guide_library.Library(self.root)
        self.addCleanup(page.deleteLater)
        page._loaded(entries)
        page.query.setText("absent")
        self.assertFalse(page.view.isEnabled())
        page.query.setText("project x")
        page.project.setCurrentIndex(1)
        self.assertEqual(len(page.paths), 2)
        with mock.patch.object(guide_library.system, "open_view") as opened:
            page.view.click()
            opened.assert_called_once_with(page.paths[0])
        events = []
        page.open_meeting.connect(events.append)
        page.source.click()
        self.assertEqual(events, [self.folder])

    def test_real_decode_edit_and_resume(self):
        test_video_guide.TestVideoGuide.video(self.folder / screen.VIDEO_FILE)
        frames = video_guide.prepare(self.folder)
        page = guide_preview.Preview(None, frames, "example.org", "vision", False)
        self.addCleanup(page.deleteLater)
        image = frame_edit.at(self.folder, [2.0], threading.Event())[0]
        self.assertTrue(image.jpeg)
        edited = frame_edit.masked(image, [(10, 10, 140, 130), (200, 100, 60, 30)])
        self.assertNotEqual(image.jpeg, edited.jpeg)
        page._apply(1, edited, False)
        page._apply(1, frame_edit.at(self.folder, [2.7], threading.Event())[0], True)
        page.review.setChecked(True)
        page.kind.setCurrentIndex(1)
        checkpoints = []
        page.checkpoint.connect(checkpoints.append)
        page.show()
        test_meeting_jobs.wait_for(lambda: bool(checkpoints))
        self.assertEqual(checkpoints[-1], page.options())
        page.close()
        options = json.loads(json.dumps(page.options()))
        self.assertNotIn("jpeg", json.dumps(options))
        prep = guide_preview.Preparation(None, [self.folder])
        self.addCleanup(prep.deleteLater)
        prep.resume = options
        restored = prep.prepare()
        self.assertEqual(restored, page.selected())
        self.assertEqual(len(restored), 4)
        options["frames"][self.folder.name][0]["digest"] = "wrong"
        with self.assertRaises(providers.ProviderError):
            prep.prepare()

    def test_draw_and_undo(self):
        test_video_guide.TestVideoGuide.video(self.folder / screen.VIDEO_FILE)
        frame = frame_edit.at(self.folder, [2.0], threading.Event())[0]
        editor = frame_edit.Editor(None, frame)
        self.addCleanup(editor.deleteLater)
        editor.show()
        APP.processEvents()
        target = editor.canvas
        start = target.rect().center()
        QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=start + QPoint(55, 40))
        self.assertNotEqual(editor.output().jpeg, frame.jpeg)
        editor.undo.click()
        self.assertEqual(editor.output(), frame)
        editor.seconds.setValue(3.0)
        self.assertFalse(editor.save.isEnabled())
        editor.load.click()
        test_meeting_jobs.wait_for(editor.save.isEnabled)
        self.assertEqual(editor.frame.second, 3.0)
        editor.add.click()
        self.assertTrue(editor.append)

    def test_scan_only_selected(self):
        test_video_guide.TestVideoGuide.video(self.folder / screen.VIDEO_FILE)
        frames = video_guide.prepare(self.folder)
        original = frames.copy()
        preview = guide_preview.Preview(None, frames, "", "", False)
        self.addCleanup(preview.deleteLater)
        preview.listing.item(0).setCheckState(Qt.CheckState.Unchecked)
        with mock.patch.object(screen_privacy, "scan", return_value=[[(8, 20, 60, 30)], []]) as scan:
            preview.auto.click()
            self.assertFalse(preview.send.isEnabled())
            test_meeting_jobs.wait_for(preview.send.isEnabled)
            self.assertEqual(len(scan.call_args.args[0]), 2)
        self.assertEqual(frames[0], original[0])
        self.assertNotEqual(frames[1], original[1])
        self.assertEqual(preview.selected()[0].masks, (((8, 20, 60, 30),),))
        self.assertEqual(preview.selected()[1], original[2])

    def test_local_boxes(self):
        samples = ["demo@example.org", "+7 999 123 45 67", "Открыть файл", "Иван Петров"]
        data = [{"words": [dict(x=10, y=30 * i, w=110, h=20, s=s)]} for i, s in enumerate(samples)]
        self.assertEqual(len(screen_privacy.boxes(data, ("Иван Петров",))), 3)

    def test_paid_merge_recovers_without_resending(self):
        other = self.root / "2026-10-15_13-00"
        other.mkdir()
        test_video_guide.TestVideoGuide.create_transcript(other)
        service = providers.find("openrouter", "протоколы")
        params = minutes.Params(service, "dummy", service.model, "")
        frames = [video_guide.Frame(folder, 1, b"x") for folder in (self.folder, other)]
        reply = json.dumps(
            {"summary": "Summary", "steps": [{"line": 1, "title": "Open", "text": "Here", "focus": [30, 30, 10, 10]}]}
        )
        with mock.patch.object(minutes, "request_text", return_value=(reply, providers.Charge(2, "RUB"))) as request:
            with mock.patch.object(video_guide, "store", side_effect=OSError("disk")), self.assertRaises(OSError):
                video_guide.compose(params, frames)
            output = video_guide.compose(params, frames)
            self.assertEqual(request.call_count, 3)
        html = output.read_text("utf8")
        self.assertIn("pointTo(box)", html)
        self.assertIn("left:30%", html)
        entries = spending.list_(self.root, catalog.list_(self.root))
        self.assertEqual({e.kind for e in entries}, {catalog.GUIDES})
        result = summary.result([], None, datetime.date.max, entries)
        self.assertEqual(result.guides, 6)
        from knotes import ai_tools

        with mock.patch.object(
            ai_tools.settings, "load", return_value=ai_tools.settings.Settings(recordings_folder=str(self.root))
        ):
            amounts = ai_tools.get_costs()["по_валютам"]["RUB"]
        self.assertEqual(amounts["видеоинструкции"], 6)
        self.assertEqual(amounts["речь"], 0)
        self.assertEqual(sum(m["видеоинструкции"] for m in amounts["по_встречам"]), 6)
        self.assertEqual(
            dict(summary.by_kinds(result)), {catalog.SPEECH: 0, catalog.MINUTES_KIND: 0, catalog.GUIDES: 6}
        )
