# SPDX-License-Identifier: GPL-3.0-only
import base64
import pathlib
import tempfile
import unittest
from unittest import mock

from knotes import ai_tools, guide_exchange as exchange, mcp, video_guide as v, transcript, settings


class TestGuideExchange(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.folders = [self.root / f"clip{i}" for i in range(50)]
        for folder in self.folders:
            folder.mkdir()
        self.ticket = exchange.begin(self.folders)
        self.addCleanup(exchange.close, self.ticket)
        self.frames = [v.Frame(f, 12, bytes([i + 1])) for i, f in enumerate(self.folders)]
        self.enterContext(mock.patch.object(settings, "load", return_value=settings.Settings()))
        self.enterContext(mock.patch.object(settings, "data_folder", return_value=self.root))

    def test_cancel_releases_capacity(self):
        for _ in range(10):
            ticket = exchange.begin(self.folders)
            self.addCleanup(exchange.close, ticket)
            exchange.cancel(ticket)
            with self.assertRaises(mcp.ToolError):
                exchange.task(ticket)

    def test_share_50_and_save(self):
        with self.assertRaises(mcp.ToolError):
            exchange.task(self.ticket)
        transcript.save(
            self.folders[0],
            [{"начало": 0, "конец": 10, "текст": "a@example.org", "кто": "A"}],
            {"стоимость": 0, "длительность": 10, "провайдер": "Local"},
            [],
        )
        exchange.share(self.ticket, self.frames, False)
        task = exchange.task(self.ticket)
        self.assertNotIn("a@example.org", str(task["frames"]))
        self.assertEqual(task["videos"], 50)
        self.assertEqual(exchange.task(self.ticket, 50)["frames"][0]["frame"], 50)
        with self.assertRaises(mcp.ToolError):
            exchange.picture(self.ticket, 51)
        steps = [dict(frame=i, title="Test", text="<script>") for i in range(1, 51)]
        with self.assertRaises(mcp.ToolError):
            exchange.save(self.ticket, "Title", "Result", steps)
        for i in range(1, 51):
            answer = mcp._call(ai_tools.TOOLS["get_video_guide_frame"], {"ticket": self.ticket, "frame": i})
            image = answer["content"][0]
            self.assertEqual(image["type"], "image")
            self.assertEqual(base64.b64decode(image["data"]), bytes([i]))
        exchange.save(self.ticket, "Title", "Result", steps)
        page = (self.folders[0] / v.COMBINED).read_text(encoding="utf8")
        self.assertEqual(page.count("<section>"), 50)
        self.assertNotIn("<script>", page)
        with self.assertRaises(mcp.ToolError):
            exchange.picture(self.ticket, 1)

    def test_reject_51(self):
        with self.assertRaises(mcp.ToolError):
            ai_tools.preview_video_guide(["x"] * 51)

    def test_changed_guide_not_replaced(self):
        exchange.share(self.ticket, self.frames, True)
        exchange.picture(self.ticket, 1)
        file = self.folders[0] / v.COMBINED
        file.write_text("changed")
        with self.assertRaises(mcp.ToolError):
            exchange.save(self.ticket, "title", "summary", [dict(frame=1, title="a", text="b")])
        self.assertEqual(file.read_text(), "changed")
