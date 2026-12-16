# SPDX-License-Identifier: GPL-3.0-only
"""Video guides use real local frames and a simulated provider; no private video or API key is needed."""

import base64
import json
import pathlib
import subprocess
import tempfile
import unittest
import zipfile
from unittest import mock

from knotes import media_archive, minutes, providers, recognition, screen, spending, transcript, video_guide

ANSWER = json.dumps(
    {
        "summary": "Review <script>alert(1)</script>",
        "steps": [
            {"line": 2, "title": "Save", "text": "Confirm."},
            {"line": 1, "title": "Open", "text": "Open the list."},
        ],
    }
)


class TestVideoGuide(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = pathlib.Path(temp.name)
        self.root = self.base / "meetings"
        self.folder = self.root / "2026-10-14_15-00"
        self.folder.mkdir(parents=True)
        service = providers.find("openrouter", "протоколы")
        self.params = minutes.Params(service, "dummy", service.model, "")
        self.create_transcript(self.folder)

    @staticmethod
    def create_transcript(folder):
        transcript.save(
            folder,
            [
                {"начало": t, "конец": t + 0.6, "кто": "Я", "текст": s}
                for t, s in [(0, "Open user@example.org"), (3.1, "Save it")]
            ],
            {"длительность": 6, "провайдер": "Local", "стоимость": 0},
            [],
        )

    @staticmethod
    def video(file):
        recognition._ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "color=navy:s=320x240:r=10:d=6",
            "-vf",
            "drawbox=color=white:t=fill:enable='between(t,1,4)'",
            "-c:v",
            "mpeg4",
            str(file),
        )

    def generate(self, folder):
        with mock.patch.object(providers, "model_answer", return_value=(ANSWER, providers.Charge(2, "RUB"))) as model:
            output = video_guide.compose(self.params, video_guide.prepare(folder))
        model.assert_called_once()
        body = model.call_args.args[2]
        self.assertEqual(body["provider"]["data_collection"], "deny")
        content = body["messages"][1]["content"]
        self.assertNotIn("user@example.org", str(content))
        self.assertEqual([item["type"] for item in content], ["text", "image_url"] * 3)
        self.assertIn("Frame 1", content[0]["text"])
        self.assertIn("data:image/jpeg;base64,", content[1]["image_url"]["url"])
        page = output.read_text(encoding="utf-8")
        self.assertEqual(page.count("data:image/jpeg;base64,"), 2)
        self.assertNotIn("<script>", page)
        self.assertLess(page.index("1. Open"), page.index("2. Save"))
        self.assertIn("<time>00:00</time>", page)
        self.assertIn("<time>00:01</time>", page)
        self.assertEqual([(e.currency, e.how_many) for e in spending.list_(self.root, [])], [("RUB", 2)])

    def test_recorded_screen(self):
        self.video(self.folder / screen.VIDEO_FILE)
        (self.folder / minutes.FILE).write_text("original", encoding="utf-8")
        self.generate(self.folder)
        self.assertEqual((self.folder / minutes.FILE).read_text(encoding="utf-8"), "original")

    def test_import_and_changed_source(self):
        movie = self.base / "demo.mp4"
        self.video(movie)
        folder = recognition.folder_for_file(movie, self.root)
        self.create_transcript(folder)
        self.generate(folder)
        movie.write_bytes(b"other")
        with mock.patch.object(providers, "model_answer") as model, self.assertRaises(providers.ProviderError):
            video_guide.compose(self.params, video_guide.prepare(folder))
        model.assert_not_called()

    def test_zipped_video(self):
        movie = self.base / "demo.mp4"
        self.video(movie)
        archive = self.base / "demo.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as packed:
            packed.write(movie, "folder/demo.mp4")
        media_archive.index(archive, self.root)
        folder = next(self.root.glob("archive-*"))
        self.create_transcript(folder)
        self.generate(folder)
        self.assertFalse(list(folder.glob("*.mp4")))

    def test_external_archives(self):
        movie = self.base / "Камера [1].mp4"
        self.video(movie)
        for suffix, exe in (("7z", "7-Zip/7z.exe"), ("rar", "WinRAR/rar.exe")):
            with self.subTest(suffix=suffix):
                tool = pathlib.Path("C:/Program Files") / exe
                if not tool.is_file():
                    self.skipTest(f"No {exe}")
                self.root = self.base / suffix
                archive = self.base / f"Демо.{suffix}"
                subprocess.run(
                    [str(tool), "a", str(archive), movie.name], cwd=self.base, check=True, capture_output=True
                )
                media_archive.index(archive, self.root)
                folder = next(self.root.glob("archive-*"))
                self.create_transcript(folder)
                self.generate(folder)
                self.assertFalse(list(folder.glob("*.mp4")))

    def test_missing_or_unreadable_video_never_calls_provider(self):
        with mock.patch.object(providers, "model_answer") as model:
            self.assertIsNone(video_guide.source(self.folder))
            with self.assertRaises(providers.ProviderError):
                video_guide.compose(self.params, video_guide.prepare(self.folder))
            (self.folder / screen.VIDEO_FILE).write_bytes(b"ffconcat version 1.0\nfile other.wav\n")
            with self.assertRaises(providers.ProviderError):
                video_guide.compose(self.params, video_guide.prepare(self.folder))
            model.assert_not_called()

    def test_invalid_response_keeps_previous_guide_and_logs_charge(self):
        target = self.folder / video_guide.FILE
        target.write_text("previous", encoding="utf-8")
        self.video(self.folder / screen.VIDEO_FILE)
        with (
            mock.patch.object(
                providers, "model_answer", return_value=(ANSWER.replace('"line": 2', '"line": 99'), providers.Charge(1))
            ),
            self.assertRaises(providers.ProviderError),
        ):
            video_guide.compose(self.params, video_guide.prepare(self.folder))
        self.assertEqual(target.read_text(encoding="utf-8"), "previous")
        self.assertEqual(len(spending.list_(self.root, [])), 1)

    def test_silent_screens_and_only_approved_images(self):
        self.video(self.folder / screen.VIDEO_FILE)
        frames = video_guide.prepare(self.folder)
        self.assertEqual(len(frames), 3)
        chosen = [frames[1]]
        answer = json.dumps({"summary": "Menu", "steps": [{"line": 1, "title": "Open", "text": "Menu visible"}]})
        with (
            mock.patch.object(transcript, "phrases", return_value=None),
            mock.patch.object(providers, "model_answer", return_value=(answer, providers.Charge(0))) as send,
        ):
            path = video_guide.compose(self.params, chosen, digest=True)
        messages = send.call_args.args[2]["messages"]
        self.assertIn("digest", messages[0]["content"])
        parts = messages[1]["content"]
        self.assertEqual(len(parts), 2)
        self.assertIn(parts[1]["image_url"]["url"], path.read_text(encoding="utf-8"))
        self.assertEqual(parts[1]["image_url"]["url"].split(",")[1], base64.b64encode(chosen[0].jpeg).decode())

    def test_speech_assigned_by_longest_overlap(self):
        self.video(self.folder / screen.VIDEO_FILE)
        frames = video_guide.prepare(self.folder)
        phrase = {"начало": 0.9, "конец": 2.9, "кто": "A", "текст": "Save"}
        with mock.patch.object(transcript, "phrases", return_value={"фразы": [phrase]}):
            self.assertEqual(video_guide._dialogue(self.folder, frames), [[], ["A: Save"], []])

    def test_video_prompt_is_separate(self):
        with mock.patch.object(minutes.settings, "data_folder", return_value=self.base):
            minutes.set_instruction("Keep my minutes")
            minutes.set_instruction("Use exact labels", video_guide.DEFAULT)
            self.assertEqual(minutes.instruction(video_guide.DEFAULT).strip(), "Use exact labels")
            minutes.set_instruction("", video_guide.DEFAULT)
            self.assertEqual(minutes.instruction(), "Keep my minutes\n")
            self.assertIn("Один шаг", minutes.instruction(video_guide.DEFAULT))

    def test_thirteen_videos_resume_and_merge(self):
        frames = []
        for i in range(13):
            folder = self.root / f"2026-10-15_{i:02d}-00"
            folder.mkdir()
            self.create_transcript(folder)
            frames.append(video_guide.Frame(folder, 2.0, bytes([i])))

        def response(count):
            raw = json.dumps(
                {
                    "summary": "Single guide",
                    "steps": [{"line": i, "title": f"Action {i}", "text": "Do it"} for i in range(1, count + 1)],
                }
            )
            return raw, providers.Charge(1, "RUB")

        first = frames[0].folder
        with (
            mock.patch.object(
                providers, "model_answer", side_effect=[response(1)] * 5 + [providers.ProviderError("offline")]
            ),
            self.assertRaises(providers.ProviderError),
        ):
            video_guide.compose(self.params, frames)
        self.assertFalse((first / video_guide.COMBINED).exists())
        with mock.patch.object(providers, "model_answer", side_effect=[response(1)] * 8 + [response(13)]) as send:
            path = video_guide.compose(self.params, frames)
        self.assertEqual(send.call_count, 9)
        page = path.read_text(encoding="utf8")
        self.assertEqual(page.count("<section>"), 13)
        self.assertEqual(page.count("<h1>"), 1)
        self.assertIn("13 · 00:02", page)
        self.assertEqual(len(spending.list_(self.root, [])), 14)
        self.assertFalse(list(self.root.rglob(".video-step.json")))
