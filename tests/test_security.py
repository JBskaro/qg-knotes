# SPDX-License-Identifier: GPL-3.0-only
import io
import logging
import pathlib
import stat
import subprocess
import tempfile
import unittest
import wave
import zipfile
from unittest import mock

import check
from knotes import catalog, failures, journal, media_archive, privacy, providers, recognition


class TestSecurity(unittest.TestCase):
    def test_ambiguous_hosts(self):
        for host in (
            "134744072",
            "0x08080808",
            "010.010.010.010",
            "8.8",
            "%38.8.8.8",
            "user@localhost",
            "127.0.0.1:99999",
            "[::1",
            "local\\@remote",
            "localhost\n",
        ):
            for scheme in ("http", "https"):
                url = f"{scheme}://{host}/v1"
                with self.subTest(url=url):
                    self.assertTrue(providers.insecure_address(url))
                    self.assertTrue(privacy.cloud(url))
        self.assertTrue(providers.insecure_address("http://0.0.0.0"))
        self.assertFalse(privacy.cloud("http://[fd00::1]:5000"))
        self.assertIn("--globoff", providers.connection_args("http://localhost/v{1,2}"))

    def test_errors_cannot_echo_credentials(self):
        key = "synthetic/secret"
        reply = b'{"error":{"message":"invalid synthetic\\/secret"}}\n400'
        with mock.patch.object(providers, "run_program", return_value=(0, reply, b"")):
            status, body = providers._curl(key, [], "https://example.org")
            self.assertNotIn(key, str(providers._failure("API", status, body)))
            with self.assertRaises(providers.ProviderError) as raised:
                providers.fetch_secret("https://example.org/private", "Calendar")
            self.assertNotIn("synthetic", str(raised.exception))

    def test_diagnostics(self):
        secret = "sk-" + "x" * 32
        message = f"{secret} Bearer othersecret https://calendar.org/private/ics?token=data"
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(journal._Formatter(journal.FORMAT))
        logger = logging.Logger("test")
        logger.addHandler(handler)
        try:
            raise providers.ProviderError(message)
        except providers.ProviderError as exc:
            logger.exception("failed")
            shown = failures.text(exc)
        with tempfile.TemporaryDirectory() as temp:
            folder = pathlib.Path(temp)
            catalog.mark_error(folder, message)
            saved = (folder / catalog.ERROR).read_text(encoding="utf-8")
        self.assertIn("failed", stream.getvalue())
        for text in (stream.getvalue(), shown, saved):
            for value in (secret, "othersecret", "private", "token=data"):
                self.assertNotIn(value, text)

    def test_playlist_cannot_import_another_recording(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            with wave.open(str(root / "private.wav"), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", ""))
                audio.writeframes(b"\x01\x01" * 16000)
            fake = root / "fake.mp4"
            fake.write_text("ffconcat version 1.0\nfile private.wav\n", encoding="ascii")
            with self.assertRaises(subprocess.CalledProcessError):
                recognition.from_file(fake, root / "records")
            self.assertFalse(list(root.rglob("*.flac*")))

    def test_skip_archive_links(self):
        with tempfile.TemporaryDirectory() as temp:
            file = pathlib.Path(temp) / "test.zip"
            with zipfile.ZipFile(file, "w") as archive:
                link = zipfile.ZipInfo("link.mp4")
                link.external_attr = stat.S_IFLNK << 16
                archive.writestr(link, "private.wav")
                archive.writestr("bad\nname.mp4", b"1")
                archive.writestr("good.mp4", b"2")
            self.assertEqual([m.name for m in media_archive.recordings(file)], ["good.mp4"])

    def test_git_error_is_not_a_clean_scan(self):
        with (
            mock.patch.object(check.subprocess, "run", return_value=subprocess.CompletedProcess([], 128, "")),
            self.assertRaises(RuntimeError),
        ):
            check.keys()
