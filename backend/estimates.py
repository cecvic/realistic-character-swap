"""Hardware-specific runtime estimates for the H3 swap queue."""
import re
import statistics


def hardware_profile(stats):
    # ComfyUI puts the primary torch device first. Free memory varies during a run.
    devices = stats.get("devices") or []
    if not isinstance(devices, list) or not devices or not devices[0].get("name"):
        return None
    device = devices[0]
    name = re.sub(r"^(?:cuda|xpu|hip):\d+\s+", "", device["name"]).split(" : ")[0].strip()
    return {
        "name": name,
        "vram_gib": round(device.get("vram_total", 0) / 2**30),
        "ram_gib": round(stats.get("system", {}).get("ram_total", 0) / 2**30),
    }


def timing_key(job):
    settings = job.get("settings", {})
    seconds = settings.get("seconds")
    if job.get("source_duration"):
        available = job["source_duration"] - settings.get("start", 0)
        seconds = min(seconds, available) if seconds else available
    device = job.get("hardware")
    if not seconds or not device:
        return None
    frames = (round(min(seconds * 24, 362)) - 5) // 17 * 17 + 5
    if frames < 5:
        return None
    return (frames, settings["short_side"], settings["steps"], settings.get("model"),
            settings.get("text_encoder"), settings.get("lora"), settings.get("video_vae"),
            settings.get("describer"), settings.get("motion", 512), settings.get("lipsync", False),
            job["comfy"], tuple(job.get("cached", [])),
            device["name"], device["vram_gib"], device["ram_gib"])


# Warm H3 Singularity INT8 runs, in seconds, from this project's local and
# rented hosts. The two 480p anchors use the same v0.1 LoRA and NVFP4 encoder.
BENCHMARKS = {
    ("RTX 3060", 12): {(56, 480): 214, (107, 736): 647, (243, 736): 1835},
    ("RTX 4090", 24): {(56, 480): 312},
}


def benchmark(job, frames):
    device = job["hardware"]
    settings = job["settings"]
    name = re.fullmatch(r"(?:NVIDIA )?(?:GeForce )?(RTX 3060|RTX 4090)", device["name"], re.I)
    model = settings.get("model") or "Minimax-h3_Singularity_ref2va_v2_pruned_int8.safetensors"
    if not name or settings["steps"] != 6 or "singularity_ref2va_v2_pruned_int8" not in model.lower():
        return None
    if settings.get("lora") and settings["lora"] != "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors":
        return None
    if settings.get("text_encoder") and settings["text_encoder"] != "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors":
        return None
    anchors = BENCHMARKS.get((name[1].upper(), device["vram_gib"]))
    if not anchors:
        return None
    side = settings["short_side"]
    if (frames, side) in anchors:
        return anchors[frames, side], "GPU benchmark"
    # Prefer the same resolution, interpolating only between measured lengths.
    points = sorted((f, seconds) for (f, s), seconds in anchors.items() if s == side)
    for (a, low), (b, high) in zip(points, points[1:]):
        if a <= frames <= b:
            return low + (high - low) * (frames - a) / (b - a), "Approximate · GPU benchmark"
    if points:
        count, seconds = min(points, key=lambda point: abs(point[0] - frames))
        return seconds * frames / count, "Approximate · scaled by length"
    return None


def estimate(job, row, history):
    """Return estimated runtime and evidence, keeping stage ETA separate."""
    key = timing_key(job)
    if not key:
        return None
    samples = history.get(key, [])[:10]
    basis = " · cache hits" if job.get("cached") else ""
    if samples:
        tails = [j["finished"] - j["sample_end"] for j in samples if j.get("sample_end")]
        sample_end = job.get("sample_end")
        if job.get("node") == "94:76" and row.get("stage_eta"):
            sample_end = row["stage_eta"]
        if tails and sample_end:
            finish = sample_end + statistics.median(tails)
            return finish - job["started"], "Live sampling + past output times"
        seconds = statistics.median(j["finished"] - j["started"] for j in samples)
        return seconds, f"{len(samples)} matching run{'s' if len(samples) != 1 else ''}{basis}"
    # Reuse nearby lengths only on the same machine with the same settings.
    matches = [k for k in history if k[1:] == key[1:]]
    if matches:
        nearest = min(matches, key=lambda other: abs(other[0] - key[0]))
        seconds = statistics.median(j["finished"] - j["started"] for j in history[nearest][:10])
        return seconds * key[0] / nearest[0], "Approximate · scaled from past runs" + basis
    if job.get("cached"):
        # Subtract only measured costs of nodes ComfyUI actually skipped.
        cold = history.get(timing_key({**job, "cached": []}), [])[:10]
        adjusted = []
        for prior in cold:
            saved = sum(prior.get("stage_times", {}).get(node, 0) for node in job["cached"])
            elapsed = prior["finished"] - prior["started"]
            if 0 < saved < elapsed:
                adjusted.append(elapsed - saved)
        if adjusted:
            return statistics.median(adjusted), "Approximate · measured cache savings"
    return benchmark(job, key[0])
