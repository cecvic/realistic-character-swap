import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app import DEFAULT_COMFY, run_swap, upload_to_comfy
from performance import input_name, local_match, read_host
from swap_queue import SwapQueue
from verify_swap import fingerprint


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.queue = SwapQueue(self.root, None, None)

    def add(self, clip):
        settings = dict(video_name="video.mp4", image_name="photo.png", short_side=480, steps=6, seconds=3)
        key = self.queue.enqueue(settings, DEFAULT_COMFY, clip, b"photo",
                                 hardware=dict(name="test", vram_gib=12, ram_gib=48))
        return self.queue.jobs[key]

    def test_input_identity_and_verified_local_reuse(self):
        name = input_name(b"video", "video.mp4")
        self.assertEqual(name, input_name(b"video", "renamed.MP4"))
        self.assertNotEqual(name, input_name(b"other", "video.mp4"))
        with patch.dict(os.environ, SWAP_COMFY_INPUT_DIR=str(self.root)):
            self.assertFalse(local_match(name))
            (self.root / name).write_bytes(b"wrong")
            self.assertFalse(local_match(name))
            (self.root / name).write_bytes(b"video")
            with patch("app.urllib.request.urlopen") as request:
                self.assertEqual(upload_to_comfy(DEFAULT_COMFY, b"video", name, reuse=True), name)
                request.assert_not_called()

    def test_only_input_paths_change(self):
        def graph(reuse):
            with patch.dict(os.environ, SWAP_REUSE_INPUTS=reuse), \
                    patch("app.upload_to_comfy", side_effect=lambda url, data, name, **kwargs: name), \
                    patch("app.monitor_swap", side_effect=lambda job, graph, prefix: graph):
                return run_swap(DEFAULT_COMFY, b"clip", "v.mp4", b"photo", "i.png",
                                seed=10, prefix="same", job={"id": "test"})
        old, new = graph("0"), graph("1")
        self.assertEqual({key for key in new if new[key] != old[key]}, {"1", "2"})

    def test_group_preserves_running_job_and_survives_restart(self):
        active, a, b, c = [self.add(clip) for clip in (b"B", b"A", b"B", b"A")]
        active.update(status="running", started=100)
        self.queue.submitted(active, "live", "test")
        self.queue.control("group")
        reopened = SwapQueue(self.root, None, None)
        self.assertEqual(reopened._next()["prompt_id"], "live")
        self.assertEqual([j["id"] for j in reopened._waiting()], [a["id"], c["id"], b["id"]])

    def test_confirmed_cache_savings_and_retry(self):
        prior, job = self.add(b"clip"), self.add(b"clip")
        prior.update(status="running", started=1)
        for node, stamp in [("94:43", 5), ("94:44", 15), ("94:76", 30)]:
            with patch("swap_queue.time.time", return_value=stamp):
                self.queue.progress(prior, node, node, None, None)
        prior.update(status="done", finished=101)
        job.update(status="running", started=105)
        self.assertEqual(self.queue.snapshot()["jobs"][0]["estimated_seconds"], 100)
        self.queue.cached(job, ["94:43", "94:44", "94:20"])
        row = self.queue.snapshot()["jobs"][0]
        self.assertEqual(row["estimated_seconds"], 75)
        self.assertEqual([s["cached"] for s in row["stages"]], [True, True])
        self.assertNotIn("source_key", row)
        job.update(status="error", finished=120)
        self.queue.control("retry", job["id"])
        self.assertEqual(self.queue.lookup(job["id"])["stages"], [])

    def test_monitoring_without_gpu_or_with_thermal_slowdown(self):
        with patch("performance.subprocess.check_output", side_effect=FileNotFoundError):
            self.assertEqual(read_host()["gpus"], [])
        with patch("performance.subprocess.check_output", return_value="RTX,95,83,100,200,Active,Not Active"):
            self.assertTrue(read_host()["gpus"][0]["thermal"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_decoded_equivalence(self):
        def fixture(color="black", tone=440, title="first"):
            path = self.root / "fixture.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            f"color={color}:s=32x32:r=4:d=1", "-f", "lavfi", "-i",
                            f"sine=frequency={tone}:duration=1", "-c:v", "ffv1", "-c:a", "pcm_s16le",
                            "-metadata", f"title={title}", str(path)], check=True)
            return fingerprint(path)
        reference = fixture()
        self.assertEqual(reference, fixture(title="other"))
        self.assertNotEqual(reference, fixture(color="white"))
        self.assertNotEqual(reference, fixture(tone=441))
