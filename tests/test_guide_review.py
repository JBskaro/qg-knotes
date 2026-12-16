# SPDX-License-Identifier: GPL-3.0-only
import base64
import hashlib
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import numpy as np

from knotes import local_engine as engine, minutes, providers, settings, video_guide as video


class TestGuideReview(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = pathlib.Path(temp.name) / "meeting"
        self.folder.mkdir()
        self.enterContext(mock.patch.object(settings, "data_folder", return_value=self.folder))
        self.frame = video.Frame(self.folder, 1, b"example")
        service = providers.find("openrouter", "протоколы")
        self.params = minutes.Params(service, "dummy", service.model, "")

    def test_file_edited_before_background_start_does_not_trigger_a_paid_call(self):
        target = self.folder / video.FILE
        target.write_text("manual", encoding="utf8")
        with mock.patch.object(providers, "model_answer") as send, self.assertRaises(providers.ProviderError):
            video.compose(self.params, [self.frame], expected="")
        send.assert_not_called()
        self.assertEqual(target.read_text(encoding="utf8"), "manual")

    def test_review_uses_only_selected_images_and_resumes(self):
        def answer(text):
            row = {"line": 1, "title": "Title", "text": text, "chapter": "Part", "focus": [10, 15, 20, 10]}
            return json.dumps({"summary": "Result", "steps": [row]}), providers.Charge(1, "RUB")

        with mock.patch.object(
            minutes,
            "request_text",
            side_effect=[answer("draft"), providers.ProviderError("offline"), answer("verified")],
        ) as send:
            with self.assertRaises(providers.ProviderError):
                video.compose(self.params, [self.frame], review=True)
            self.assertFalse((self.folder / video.FILE).exists())
            result = video.compose(self.params, [self.frame], review=True)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(send.call_args_list[0].args[2], send.call_args_list[-1].args[2][:-1])
            self.assertIn("draft", send.call_args_list[-1].args[2][-1]["text"])
            html = result.read_text("utf8")
            self.assertIn("<p>verified</p>", html)
            self.assertIn("<strong>Part</strong>", html)
            self.assertIn("left:10%", html)
            self.assertFalse(list(self.folder.glob(".video-*.json")))

    def test_untrusted_markup_and_script_integrity(self):
        msg = "</script><img src=x onerror=alert(1)>"
        step = video.Step("00:01", msg, msg, self.frame, msg, msg)
        doc = video._document(msg, msg, [step])
        self.assertNotIn(msg, doc)
        script = doc.split('<script type="module">')[1].split("</script>")[0]
        self.assertIn("sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode(), doc)
        self.assertEqual(doc.count("<img "), 1)
        for bad in ([1, 2, 0, 3], [1, False, 2, 3], [1, 1, 100, 10], "a", [3, 5]):
            self.assertFalse(video.details({"focus": bad})["focus"])

    def test_stable_detail_beats_blank_loading_screen(self):
        def score(data):
            if data == b"blank":
                return 0.1, np.zeros(100)
            return 5.0, np.full(100, 255)

        with mock.patch.object(video, "_quality", side_effect=score):
            samples = [(1, b"blank"), (2, b"readable"), (3, b"readable")]
            self.assertEqual(video._best(samples), samples[1])

    def test_device_cache_and_startup_cost(self):
        timings = dict(cpu=2.0, directml=1.0, overhead=5, seconds=20)
        model = engine.Model({}, "nemo_ctc", "", "GigaAM", id_="gigaam-v3-ctc-punct-int8", use_gpu=None)
        with mock.patch.object(engine, "_benchmark", return_value=timings) as run:
            self.assertFalse(engine._auto_device(model, np.zeros(30 * engine.SAMPLE_RATE)))
            self.assertTrue(engine._auto_device(model, np.zeros(150 * engine.SAMPLE_RATE)))
            run.assert_called_once()
            (file,) = self.folder.glob("device-*.json")
            self.assertEqual(json.loads(file.read_text()), timings)

    def test_gpu_error_defaults_to_cpu(self):
        model = engine.Model({}, "nemo_ctc", "", "GigaAM", id_="gigaam-v3-ctc-punct-int8", use_gpu=None)
        with (
            mock.patch.object(engine, "_benchmark", side_effect=RuntimeError("driver")),
            self.assertLogs(level="WARNING"),
        ):
            self.assertFalse(engine._auto_device(model, np.zeros(10)))
