"""Input identity, per-node accounting and read-only backend host metrics."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import threading
import time

# Expensive H3 operations only. Cached constants/loaders aren't evidence of
# skipped computation. Never pass these IDs back to ComfyUI as cache policy.
STAGES = {
    "94:43": "Subject tracking", "94:44": "Face tracking", "94:48": "Mannequin",
    "94:70": "Video encoding", "94:87": "Description", "94:71": "Conditioning",
    "94:76": "Sampling", "94:77": "Decoding", "79": "Saving",
}


def input_name(data, original):
    suffix = Path(original).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
        suffix = ".bin"
    return "swap-" + hashlib.sha256(data).hexdigest() + suffix


def local_match(name):
    # Only for a deliberately configured, co-located ComfyUI input folder.
    root = os.getenv("SWAP_COMFY_INPUT_DIR")
    if not root or not re.fullmatch(r"swap-[0-9a-f]{64}\.[a-z0-9]{1,12}", name):
        return False
    path = Path(root) / name
    try:
        if path.is_symlink() or not path.is_file():
            return False
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return name[5:69] == digest.hexdigest()
    except OSError:
        return False


def end_stage(job, now):
    node = job.get("node")
    if node in STAGES and job.get("stage_started") is not None:
        times = job.setdefault("stage_times", {})
        times[node] = times.get(node, 0) + max(0, now - job["stage_started"])
    job.pop("stage_started", None)
    job.pop("node", None)


def breakdown(job, now):
    times = job.get("stage_times", {}).copy()
    current = job.get("node")
    if job["status"] == "running" and current in STAGES and job.get("stage_started"):
        times[current] = times.get(current, 0) + max(0, now - job["stage_started"])
    cached = job.get("cached", [])
    return [dict(name=title, seconds=round(times.get(node, 0), 2), cached=node in cached)
            for node, title in STAGES.items() if node in times or node in cached]


def read_host():
    result = {"gpus": []}
    try:
        mem = {line.split(":")[0]: int(line.split()[1])
               for line in Path("/proc/meminfo").read_text().splitlines()}
        for key, total, free in (("ram", "MemTotal", "MemAvailable"), ("swap", "SwapTotal", "SwapFree")):
            result[key] = [round((mem[total] - mem[free]) / 2**20, 1), round(mem[total] / 2**20, 1)]
    except (OSError, KeyError, ValueError, IndexError):
        pass
    fields = ("name,utilization.gpu,temperature.gpu,memory.used,memory.total,"
              "clocks_event_reasons.sw_thermal_slowdown,clocks_event_reasons.hw_thermal_slowdown")
    try:
        output = subprocess.check_output(["nvidia-smi", "--query-gpu=" + fields,
                                          "--format=csv,noheader,nounits"],
                                         timeout=2, text=True, stderr=subprocess.DEVNULL)
        for line in output.splitlines():
            name, load, temp, used, total, sw, hw = [v.strip() for v in line.split(",")]
            result["gpus"].append(dict(name=name, load=load, temp=temp, used=used,
                                       total=total, thermal="Active" in (sw, hw)))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return result


_lock = threading.Lock()
_sample = None
_next_sample = 0


def host_metrics():
    global _sample, _next_sample
    with _lock:
        if _sample is None or time.monotonic() >= _next_sample:
            _sample = read_host()
            _next_sample = time.monotonic() + 4
        return _sample
