"""Single GPU worker, durable swap requests and prompt-scoped ComfyUI events."""
from contextlib import closing
import json
import logging
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import websocket

from estimates import estimate, timing_key


class QueueConflict(Exception):
    pass


class Canceled(Exception):
    pass


def watch_prompt(comfy, prompt_id, graph, update, stop, ready):
    url = urlsplit(comfy)
    endpoint = urlunsplit(("wss" if url.scheme == "https" else "ws", url.netloc,
                           url.path.rstrip("/") + "/ws", "clientId=" + prompt_id, ""))
    while not stop.is_set():
        try:
            with closing(websocket.create_connection(endpoint, timeout=5, suppress_origin=True)) as sock:
                ready.set()
                sock.settimeout(1)
                while not stop.is_set():
                    try:
                        raw = sock.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw:
                        break
                    if not isinstance(raw, str):
                        continue
                    event = json.loads(raw)
                    data = event.get("data", {})
                    if data.get("prompt_id") != prompt_id or event.get("type") not in ("executing", "progress"):
                        continue
                    node = str(data.get("node"))
                    if node not in graph:
                        continue
                    spec = graph[node]
                    title = spec.get("_meta", {}).get("title") or spec["class_type"]
                    update(node, title, data.get("value"), data.get("max"))
        except (OSError, ValueError, websocket.WebSocketException):
            # History is authoritative even while the socket reconnects.
            pass
        if not stop.is_set():
            update(None, "Reconnecting to live progress", None, None)
            stop.wait(2)


class SwapQueue:
    def __init__(self, folder, execute, cancel_prompt):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.condition = threading.Condition()
        self.execute = execute
        self.cancel_prompt = cancel_prompt
        self.paused = (self.folder / "paused").exists()
        self.jobs = {}
        for path in self.folder.glob("*.json"):
            try:
                job = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                logging.exception("Unable to restore job %s", path.stem)
                continue
            if job.get("kind") != "swap":
                continue
            job["id"] = path.stem
            job.setdefault("created", path.stat().st_mtime)
            if job["status"] == "running":
                job.update(message="Reconnecting to ComfyUI", node=None, step=None, steps=None)
            if job["status"] == "running" and not job.get("prompt_id"):
                job.update(status="error", error="Interrupted before submission. Retry this swap.")
                self._save(job)
            self.jobs[path.stem] = job

    def _save(self, job):
        path = self.folder / (job["id"] + ".json")
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(job))
        temp.replace(path)

    def enqueue(self, settings, comfy, video, photo, source_duration=None, hardware=None):
        job_id = uuid.uuid4().hex[:12]
        folder = self.folder / job_id
        folder.mkdir()
        try:
            for name, data in (("video", video), ("photo", photo)):
                (folder / name).write_bytes(data)
            with self.condition:
                now = time.time()
                job = dict(id=job_id, kind="swap", created=now, priority=now, status="queued",
                           settings=settings, comfy=comfy, inputs=job_id, source_duration=source_duration,
                           hardware=hardware)
                self._save(job)
                self.jobs[job_id] = job
                self.condition.notify()
        except Exception:
            for path in folder.iterdir():
                path.unlink()
            folder.rmdir()
            raise
        return job_id

    def _waiting(self):
        return sorted((j for j in self.jobs.values() if j["status"] == "queued"),
                      key=lambda j: j["priority"])

    def _next(self):
        # Reattach to a submitted prompt even when new dispatches are paused.
        for job in self.jobs.values():
            if job["status"] == "running":
                return job
        if not self.paused:
            return next(iter(self._waiting()), None)

    def run(self):
        while True:
            with self.condition:
                job = self.condition.wait_for(self._next)
                if job["status"] == "queued":
                    job.update(status="running", started=time.time(), message="Uploading inputs")
                    self._save(job)
            try:
                result = self.execute(job)
                outcome = dict(status="done", result=result)
            except Canceled:
                outcome = dict(status="canceled")
            except Exception as error:
                outcome = dict(status="error", error=str(error))
            with self.condition:
                job.update(outcome, finished=time.time())
                self._save(job)
            if outcome["status"] == "done" and job.get("inputs"):
                folder = self.folder / job["inputs"]
                try:
                    for name in ("video", "photo"):
                        (folder / name).unlink(missing_ok=True)
                    folder.rmdir()
                except OSError:
                    logging.exception("Could not clean up inputs for %s", job["id"])

    def set_hardware(self, job, hardware):
        with self.condition:
            for item in self.jobs.values():
                if item is job or (item["status"] == "queued" and item["comfy"] == job["comfy"]):
                    if item.get("hardware") != hardware:
                        item["hardware"] = hardware
                        self._save(item)

    def submitted(self, job, prompt_id, prefix):
        with self.condition:
            job.update(prompt_id=prompt_id, prefix=prefix, message="Waiting for ComfyUI")
            self._save(job)

    def progress(self, job, node, title, value, total):
        with self.condition:
            if job["status"] != "running":
                return
            now = time.time()
            if node != job.get("node") or (value is not None and value < (job.get("step") or 0)):
                job.update(node=node, stage_started=now)
            job.update(message=title, step=value, steps=total, updated=now)
            if node == "94:76" and total and value == total:
                job["sample_end"] = now

    def control(self, action, job_id=None):
        with self.condition:
            if action in ("pause", "resume"):
                marker = self.folder / "paused"
                if action == "pause":
                    marker.touch()
                else:
                    marker.unlink(missing_ok=True)
                self.paused = action == "pause"
                self.condition.notify()
                return
            job = self.jobs.get(job_id)
            if not job:
                raise QueueConflict("Job not found.")
            status = job["status"]
            if action == "first" and status == "queued":
                job["priority"] = self._waiting()[0]["priority"] - 1
            elif action == "cancel" and status == "queued":
                job.update(status="canceled", finished=time.time())
            elif action == "retry" and status in ("error", "canceled") and job.get("inputs"):
                for key in ("prompt_id", "prefix", "error", "started", "finished", "node",
                            "updated", "step", "steps", "stage_started", "message", "cancel_requested", "sample_end"):
                    job.pop(key, None)
                job.update(status="queued", priority=time.time())
            elif action == "cancel" and status == "running" and job.get("prompt_id") and not job.get("cancel_requested"):
                # The endpoint checks the prompt ID atomically; never interrupt the whole GPU.
                if not self.cancel_prompt(job):
                    raise QueueConflict("ComfyUI could not cancel this prompt. Refresh its status.")
                job["cancel_requested"] = True
            else:
                raise QueueConflict("This action is unavailable for the current job state.")
            self._save(job)
            self.condition.notify()

    def _summary(self, job, position=None):
        settings = job.get("settings", {})
        item = {k: job[k] for k in ("id", "status", "created", "started", "finished", "message",
                                     "step", "steps", "updated", "error", "hardware") if k in job}
        item.update(position=position, name=settings.get("video_name", "Swap"),
                    photo=settings.get("image_name"), short_side=settings.get("short_side"),
                    seconds=settings.get("seconds"), start=settings.get("start"),
                    can_retry=bool(job.get("inputs")) and job["status"] in ("error", "canceled"),
                    can_cancel=job["status"] == "queued" or
                    (job["status"] == "running" and bool(job.get("prompt_id")) and not job.get("cancel_requested")))
        if job["status"] == "running":
            if job.get("cancel_requested"):
                item["message"] = "Canceling"
                return item
            step, steps = job.get("step"), job.get("steps")
            if step and steps and 0 < step < steps and job.get("stage_started"):
                per_step = (job["updated"] - job["stage_started"]) / step
                if per_step > 0:
                    item["stage_eta"] = job["updated"] + per_step * (steps - step)
        return item

    def snapshot(self):
        with self.condition:
            active = [j for j in self.jobs.values() if j["status"] == "running"]
            waiting = self._waiting()
            recent = sorted((j for j in self.jobs.values() if j["status"] in ("done", "error", "canceled")),
                            key=lambda j: j.get("finished", j["created"]), reverse=True)
            history = {}
            for previous in recent:
                if previous["status"] == "done" and "started" in previous and "finished" in previous:
                    key = timing_key(previous)
                    if key:
                        history.setdefault(key, []).append(previous)
            rows = []
            now = finish = time.time()
            for job in active + waiting:
                position = len(rows) - len(active) + 1 if job["status"] == "queued" else None
                row = self._summary(job, position)
                prediction = estimate(job, row, history)
                if prediction and not job.get("cancel_requested"):
                    duration, basis = prediction
                    row.update(estimated_seconds=duration, estimate_basis=basis)
                    if finish is not None and not (position and self.paused):
                        finish = (job.get("started") or finish) + duration
                        if finish > now and finish >= row.get("stage_eta", 0):
                            row["eta"] = finish
                        else:
                            finish = None
                else:
                    finish = None
                rows.append(row)
            rows.extend(self._summary(j) for j in recent[:30])
            return {"paused": self.paused, "jobs": rows, "now": now}

    def lookup(self, job_id):
        with self.condition:
            job = self.jobs.get(job_id)
            if not job:
                return None
            position = self._waiting().index(job) + 1 if job["status"] == "queued" else None
            return {**self._summary(job, position), "kind": "swap", "result": job.get("result")}
