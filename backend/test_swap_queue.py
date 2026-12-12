import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from swap_queue import QueueConflict, SwapQueue, timing_key


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.canceled = []
        self.queue = self.restore()

    def restore(self):
        return SwapQueue(self.folder, None, lambda job: self.canceled.append(job["prompt_id"]) or True)

    def add(self, **overrides):
        settings = {"video_name": "clip.mp4", "image_name": "photo.png", "short_side": 480,
                    "steps": 6, "seconds": 3, **overrides}
        return self.queue.enqueue(settings, "http://example.invalid", b"video", b"photo")

    def test_pause_reorder_cancel_and_resume_survive_restart(self):
        self.queue.control("pause")
        first, second, third = self.add(), self.add(), self.add()
        self.queue.control("first", third)
        self.queue.control("cancel", second)
        self.queue = self.restore()
        self.assertIsNone(self.queue._next())
        rows = self.queue.snapshot()["jobs"]
        self.assertEqual([(j["id"], j["position"]) for j in rows], [(third, 1), (first, 2), (second, None)])
        self.assertEqual(self.canceled, [])
        self.queue.control("retry", second)
        self.assertEqual(self.queue.lookup(second)["position"], 3)
        self.queue.control("resume")
        self.assertEqual(self.restore()._next()["id"], third)
        self.assertEqual((self.folder / second / "video").read_bytes(), b"video")
        with self.assertRaises(QueueConflict):
            self.queue.control("retry", second)

    def test_reattach_and_cancel_only_own_prompt(self):
        active, waiting = self.add(), self.add()
        job = self.queue.jobs[active]
        job.update(status="running", started=100)
        self.queue.submitted(job, "specific-prompt", "app-test")
        self.queue.control("pause")
        self.queue = self.restore()
        self.assertEqual(self.queue._next()["prompt_id"], "specific-prompt")
        self.queue.control("cancel", active)
        self.assertEqual(self.canceled, ["specific-prompt"])
        self.assertEqual(self.queue.lookup(waiting)["position"], 1)
        self.assertFalse(self.queue.lookup(active)["can_cancel"])
        self.assertNotIn("prompt_id", json.dumps(self.queue.snapshot()))

    def test_stage_and_completion_estimates_are_distinct(self):
        active, waiting = self.add(), self.add()
        job = self.queue.jobs[active]
        job.update(status="running", started=100)
        with patch("swap_queue.time.time", return_value=110):
            self.queue.progress(job, "94:76", "Sampling", None, None)
        with patch("swap_queue.time.time", return_value=120):
            self.queue.progress(job, "94:76", "Sampling", 2, 6)
            row = self.queue.snapshot()["jobs"][0]
            self.assertEqual(row["stage_eta"], 140)
            self.assertNotIn("eta", row)
            previous = self.queue.jobs[self.add()]
            previous.update(status="done", started=1, finished=81)
            rows = self.queue.snapshot()["jobs"]
            self.assertEqual([row["eta"] for row in rows[:2]], [180, 260])
            self.queue.control("pause")
            self.assertNotIn("eta", self.queue.snapshot()["jobs"][1])
            self.queue.progress(job, "94:77", "Decoding", None, None)
            self.assertNotIn("stage_eta", self.queue.lookup(active))
            self.assertNotIn("eta", self.queue.lookup(waiting))

    def test_whole_clip_uses_source_duration_when_known(self):
        job = self.queue.jobs[self.add(seconds=0)]
        self.assertIsNone(timing_key(job))
        job["source_duration"] = 3
        self.assertEqual(timing_key(job), timing_key(self.queue.jobs[self.add(seconds=3)]))
        self.assertNotEqual(timing_key(job), timing_key(self.queue.jobs[self.add(short_side=736)]))


if __name__ == "__main__":
    unittest.main()
