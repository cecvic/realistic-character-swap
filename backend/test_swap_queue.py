import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from estimates import hardware_profile, timing_key
from swap_queue import QueueConflict, SwapQueue


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.canceled = []
        self.hardware = {"name": "Test GPU", "vram_gib": 12, "ram_gib": 48}
        self.queue = self.restore()

    def restore(self):
        return SwapQueue(self.folder, None, lambda job: self.canceled.append(job["prompt_id"]) or True)

    def add(self, **overrides):
        settings = {"video_name": "clip.mp4", "image_name": "photo.png", "short_side": 480,
                    "steps": 6, "seconds": 3, **overrides}
        return self.queue.enqueue(settings, "http://example.invalid", b"video", b"photo", hardware=self.hardware)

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

    @patch("swap_queue.time.time", return_value=100)
    def test_hardware_change_updates_waiting_jobs_and_cumulative_finish(self, clock):
        self.hardware = hardware_profile({
            "devices": [{"name": "cuda:0 NVIDIA GeForce RTX 3060 : cudaMallocAsync",
                         "vram_total": 11908 * 2**20}, {"name": "other"}],
            "system": {"ram_total": 48 * 2**30, "argv": ["private"]},
        })
        first, second = self.add(), self.add()
        rows = self.queue.snapshot()["jobs"]
        self.assertEqual([r["eta"] for r in rows], [314, 528])
        self.assertNotIn("private", json.dumps(rows))
        gpu = dict(self.hardware, name="RTX 4090", vram_gib=24)
        self.queue.set_hardware(self.queue.jobs[first], gpu)
        rows = self.restore().snapshot()["jobs"]
        self.assertEqual([r["eta"] for r in rows], [412, 724])
        self.assertEqual(rows[0]["estimate_basis"], "GPU benchmark")
        self.queue.control("pause")
        self.assertNotIn("eta", self.queue.lookup(second))
        self.queue.set_hardware(self.queue.jobs[first], None)
        self.assertNotIn("estimated_seconds", self.queue.snapshot()["jobs"][0])

    def test_history_is_machine_specific_and_takes_priority(self):
        self.hardware = dict(self.hardware, name="RTX 3060")
        past = self.queue.jobs[self.add()]
        past.update(status="done", started=1, finished=91)
        job = self.queue.jobs[self.add()]
        def runtime():
            return self.queue.snapshot()["jobs"][0].get("estimated_seconds")
        self.assertEqual(runtime(), 90)
        job["hardware"] = dict(self.hardware, ram_gib=64)
        self.assertEqual(runtime(), 214)
        job["hardware"] = dict(self.hardware, name="Other GPU")
        self.assertIsNone(runtime())
        job["hardware"] = self.hardware
        job["settings"]["seconds"] = 5
        self.assertAlmostEqual(runtime(), 90 * 107 / 56)
        job["settings"]["text_encoder"] = "other"
        self.assertIsNone(runtime())

    def test_live_sampling_uses_measured_output_time(self):
        past = self.queue.jobs[self.add()]
        past.update(status="running", started=1)
        with patch("swap_queue.time.time", return_value=80):
            self.queue.progress(past, "94:76", "Sampling", 6, 6)
        past.update(status="done", finished=95)
        current = self.queue.jobs[self.add()]
        current.update(status="running", started=100)
        with patch("swap_queue.time.time", return_value=110):
            self.queue.progress(current, "94:76", "Sampling", None, None)
        with patch("swap_queue.time.time", return_value=120):
            self.queue.progress(current, "94:76", "Sampling", 2, 6)
            row = self.queue.snapshot()["jobs"][0]
            self.assertEqual(row["stage_eta"], 140)
            self.assertEqual(row["eta"], 155)
        with patch("swap_queue.time.time", return_value=145):
            self.queue.progress(current, "94:76", "Sampling", 6, 6)
            self.queue.progress(current, "94:77", "Decoding", None, None)
            self.assertEqual(self.queue.snapshot()["jobs"][0]["eta"], 160)

    def test_whole_clip_uses_source_duration_when_known(self):
        job = self.queue.jobs[self.add(seconds=0)]
        self.assertIsNone(timing_key(job))
        job["source_duration"] = 3
        self.assertEqual(timing_key(job), timing_key(self.queue.jobs[self.add(seconds=3)]))
        self.assertNotEqual(timing_key(job), timing_key(self.queue.jobs[self.add(short_side=736)]))


if __name__ == "__main__":
    unittest.main()
