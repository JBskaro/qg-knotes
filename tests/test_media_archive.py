# SPDX-License-Identifier: GPL-3.0-only
"""Archive indexing, selected recording conversion and source integrity."""

import pathlib
import subprocess
import tempfile
import unittest
import zipfile
from unittest import mock

from knotes import catalog, media_archive, meeting_jobs, meeting_rows, providers, recognition
from tests.test_processing import _answer


class TestArchive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name)
        self.root = self.base / "Встречи"
        self.file = self.base / "Записи.zip"

    def test_index_skips_unsafe_paths_and_reuses_cards(self):
        with zipfile.ZipFile(self.file, "w") as archive:
            for name in ("А/день.mp4", "Б/день.mp4", "../чужой.mp4", "C:/опасно.wav", "список.txt"):
                archive.writestr(name, b"data")
        for _ in range(2):
            self.assertEqual(media_archive.index(self.file, self.root, "Офис"), 2)
        items = catalog.list_(self.root)
        self.assertEqual({m.display_title for m in items}, {"А/день", "Б/день"})
        self.assertEqual(len(items), 2)
        self.assertTrue(all(m.project == "Офис" and meeting_rows.MeetingItem(m).recognizable for m in items))
        self.assertFalse(list(self.base.rglob("*.mp4")))
        self.assertFalse(list(self.base.rglob("*.flac")))
        self.file.unlink()
        with self.assertRaises(providers.ProviderError):
            media_archive.selected(self.file, items[0].folder)
        with zipfile.ZipFile(self.file, "w") as archive:
            archive.writestr(items[0].display_title + ".mp4", b"other")
        with self.assertRaises(providers.ProviderError):
            media_archive.selected(self.file, items[0].folder)

    def test_bad_archive(self):
        self.file.write_bytes(b"bad archive")
        with self.assertRaises(providers.ProviderError):
            media_archive.index(self.file, self.root)
        self.assertFalse(self.root.exists())

    def test_only_selected_movie_converted_and_no_copy_of_video(self):
        movie = self.base / "Камера [1].mp4"
        recognition._ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=20",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=600",
            "-t",
            "6",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(movie),
        )
        with zipfile.ZipFile(self.file, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(movie, "Вчера/" + movie.name)
            archive.writestr("Лекция.mp4", b"not a movie")
        self._transcribe(self.file)

    def _transcribe(self, file):
        media_archive.index(file, self.root)
        picked = next(m for m in catalog.list_(self.root) if "Камера" in m.display_title)
        params = recognition.Params(providers.find("openrouter"), "test")
        with mock.patch.object(providers, "recognize", return_value=_answer((0.5, "Тест", "speaker_0"))) as call:
            result = meeting_jobs.recognize_folder(picked.folder, params, (False, False), lambda *_: None)
        call.assert_called_once()
        self.assertTrue(result.is_file())
        self.assertEqual(len(list(self.root.rglob("*.flac"))), 1)
        self.assertFalse(list(self.root.rglob("*.mp4")))
        self.assertTrue(file.exists())

    def test_external_formats_when_archivers_available(self):
        for suffix, exe in (("7z", "7-Zip/7z.exe"), ("rar", "WinRAR/rar.exe")):
            tool = pathlib.Path("C:/Program Files") / exe
            if not tool.is_file():
                self.skipTest(f"No {exe}")
            with self.subTest(suffix=suffix):
                self.root = self.base / suffix
                archive = self.base / f"Архив.{suffix}"
                movie = self.base / f"Камера [{suffix}].mp4"
                recognition._ffmpeg("-f", "lavfi", "-i", "sine=frequency=500:duration=3", "-c:a", "aac", str(movie))
                subprocess.run(
                    [str(tool), "a", str(archive), movie.name], cwd=self.base, check=True, capture_output=True
                )
                self._transcribe(archive)
