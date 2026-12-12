#!/usr/bin/env python3
"""Reusable local app around the Realistic Character Swap ComfyUI workflow.

Install backend/requirements.txt for live ComfyUI progress. Requires a running
ComfyUI server (default http://127.0.0.1:8188) with:
  - custom node packs: comfyui-h3-oneclick-swap,
    ComfyUI-Fantastic-MiniMaxH3-PromptBuilder
  - models listed in workflow.json / template_api.json

Usage:
  python3 app.py serve [--port 7860] [--comfy http://127.0.0.1:8188]
  python3 app.py generate --prompt "..." --out character.png [--seed 777]
  python3 app.py swap --video in.mp4 --image character.png --who "woman" \
      --describe "Nowearing..." --duration 5 --short-side 736 --start 3 \
      --out swapped.mp4
"""
from estimates import hardware_profile
from swap_queue import Canceled, QueueConflict, SwapQueue, watch_prompt

import argparse
import base64
import http.client
import json
import math
import mimetypes
import os
from performance import host_metrics, input_name, local_match
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = APP_DIR / "template_api.json"
OUTPUTS_DIR = APP_DIR / "outputs"
DEFAULT_COMFY = "http://127.0.0.1:8188"


# --------------------------------------------------------------------------
# ComfyUI HTTP helpers
# --------------------------------------------------------------------------

def http_json(method, url, payload=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def http_bytes(url, timeout=120):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def detect_hardware(comfy):
    try:
        return hardware_profile(http_json("GET", comfy.rstrip("/") + "/system_stats", timeout=3))
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError):
        # Missing telemetry must never prevent a render.
        return None


def comfy_alive(comfy):
    try:
        d = http_json("GET", comfy.rstrip("/") + "/system_stats", timeout=10)
        return True, [x.get("name", "?") for x in d.get("devices", [])]
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def sanitize_name(name, fallback):
    base = Path(name or "").name
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or fallback
    return base


def upload_to_comfy(comfy, data_bytes, filename, *, reuse=False):
    """Multipart-upload a file into ComfyUI's input dir; returns its name."""
    filename = sanitize_name(filename, "upload.bin")
    if reuse and comfy.rstrip("/") == Handler.comfy.rstrip("/") and local_match(filename):
        return filename
    boundary = "----swapapp" + uuid.uuid4().hex
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts = []
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\n{'false' if reuse else 'true'}\r\n".encode()
    )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
        f"filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n".encode()
    )
    parts.extend((data_bytes, b"\r\n"))
    parts.append(f"--{boundary}--\r\n".encode())
    # urllib streams the parts separately. Avoid materializing two more
    # video-sized buffers while ComfyUI is competing for host memory.
    req = urllib.request.Request(
        comfy.rstrip("/") + "/upload/image", data=parts, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Content-Length": str(sum(map(len, parts)))},
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            resp = json.load(r)
    except urllib.error.HTTPError as e:
        size_mb = len(data_bytes) / 1024 / 1024
        hint = (" This usually means the file exceeds ComfyUI's upload limit: "
                "restart ComfyUI with a larger --max-upload-size (e.g. --max-upload-size 1024)."
                if e.code == 413 else "")
        raise RuntimeError(
            f"ComfyUI rejected the upload of {filename} ({size_mb:.0f} MB) "
            f"with HTTP {e.code}: {e.reason}.{hint}") from e
    return resp.get("name", filename)


def submit_prompt(comfy, api, prompt_id=None):
    payload = {"prompt": api}
    if prompt_id:
        payload.update(prompt_id=prompt_id, client_id=prompt_id)
    resp = http_json("POST", comfy.rstrip("/") + "/prompt", payload, timeout=60)
    if resp.get("node_errors"):
        raise RuntimeError(f"ComfyUI rejected the prompt: {json.dumps(resp['node_errors'], indent=2)[:2000]}")
    return resp["prompt_id"]


def wait_history(comfy, prompt_id, timeout=7200, progress=None, job=None):
    t0 = time.time()
    last_msg = 0
    while True:
        elapsed = time.time() - t0
        if job is None and elapsed > timeout:
            raise TimeoutError(f"Timed out after {timeout}s waiting for prompt {prompt_id}")
        try:
            rec = http_json("GET", comfy.rstrip("/") + "/history/" + prompt_id, timeout=30).get(prompt_id)
            if job and not rec and (job.get("cancel_requested") or elapsed - last_msg >= 30):
                last_msg = elapsed
                queue = http_json("GET", comfy.rstrip("/") + "/queue", timeout=10)
                if not any(row[1] == prompt_id for rows in queue.values() for row in rows):
                    # It can finish between the history and queue reads.
                    rec = http_json("GET", comfy.rstrip("/") + "/history/" + prompt_id).get(prompt_id)
                    if not rec:
                        if job.get("cancel_requested"):
                            raise Canceled()
                        raise RuntimeError("ComfyUI lost this prompt. Check its output before retrying.")
        except (OSError, http.client.HTTPException) as error:
            if not job:
                raise
            SWAPS.progress(job, None, f"Reconnecting to ComfyUI ({error})", None, None)
            time.sleep(5)
            continue
        if rec:
            status = rec.get("status", {})
            for kind, payload in status.get("messages", []):
                if kind == "execution_cached" and job:
                    SWAPS.cached(job, payload.get("nodes", []))
                if kind == "execution_interrupted" and job:
                    raise Canceled()
                if kind == "execution_error":
                    raise RuntimeError(
                        f"ComfyUI execution error in node {payload.get('node_id')}: "
                        f"{payload.get('exception_message', '')[:1000]}"
                    )
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI prompt failed: {status.get('messages')}")
            return rec
        if progress and elapsed - last_msg >= 30:
            last_msg = elapsed
            progress(f"running… {elapsed/60:.1f} min elapsed")
        time.sleep(2 if job else 5)


def download_output(comfy, file_info, out_path):
    qs = urllib.parse.urlencode({
        "filename": file_info["filename"],
        "subfolder": file_info.get("subfolder", ""),
        "type": file_info.get("type", "output"),
    })
    data = http_bytes(comfy.rstrip("/") + "/view?" + qs, timeout=600)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return out_path


# --------------------------------------------------------------------------
# Core operations
# --------------------------------------------------------------------------

def patch_swap_template(video_name, image_name, who, describe, start, seconds,
                        short_side, steps, seed, lipsync, prefix,
                        motion=512, model=None, lora=None, lora_strength=None,
                        text_encoder=None, video_vae=None, describer=None):
    api = json.loads(TEMPLATE_PATH.read_text())
    api["1"]["inputs"]["file"] = video_name
    api["2"]["inputs"]["image"] = image_name
    if who:
        api["94:3"]["inputs"]["value"] = who
    if describe:
        api["94:4"]["inputs"]["value"] = describe
    api["94:95"]["inputs"]["start_time"] = float(start)
    api["94:6"]["inputs"]["value"] = float(seconds)
    api["94:7"]["inputs"]["value"] = int(short_side)
    api["94:8"]["inputs"]["value"] = int(steps)
    api["94:9"]["inputs"]["value"] = int(seed)
    api["94:10"]["inputs"]["value"] = bool(lipsync)
    if motion and "94:11" in api:
        api["94:11"]["inputs"]["value"] = int(motion)
    if model:
        api["94:20"]["inputs"]["unet_name"] = model
    if lora:
        api["94:21"]["inputs"]["lora_name"] = lora
    if lora_strength is not None:
        api["94:21"]["inputs"]["strength_model"] = float(lora_strength)
    if text_encoder:
        api["94:24"]["inputs"]["clip_name"] = text_encoder
    if video_vae:
        api["94:25"]["inputs"]["vae_name"] = video_vae
    if describer and "94:12" in api:
        api["94:12"]["inputs"]["clip_name"] = describer
    api["79"]["inputs"]["filename_prefix"] = f"Realistic Character Swap/{prefix}"
    return api


def run_swap(comfy, video_bytes, video_name, image_bytes, image_name,
             who="", describe="", start=0.0, seconds=3, short_side=480,
             steps=6, seed=42, lipsync=False, prefix=None, progress=None,
             motion=512, model=None, lora=None, lora_strength=None,
             text_encoder=None, video_vae=None, describer=None, job=None):
    if progress:
        progress("uploading inputs to ComfyUI…")
    reuse = job is not None and os.getenv("SWAP_REUSE_INPUTS", "1") != "0"
    if reuse:
        video_name = input_name(video_bytes, video_name)
        image_name = input_name(image_bytes, image_name)
    v_name = upload_to_comfy(comfy, video_bytes, video_name, reuse=reuse)
    i_name = upload_to_comfy(comfy, image_bytes, image_name, reuse=reuse)
    del video_bytes, image_bytes
    prefix = prefix or ("app-" + uuid.uuid4().hex[:8])
    api = patch_swap_template(v_name, i_name, who, describe, start, seconds,
                              short_side, steps, seed, lipsync, prefix,
                              motion=motion, model=model, lora=lora,
                              lora_strength=lora_strength,
                              text_encoder=text_encoder, video_vae=video_vae,
                              describer=describer)
    if job:
        return monitor_swap(job, api, prefix)
    pid = submit_prompt(comfy, api)
    return finish_swap(comfy, pid, prefix, progress)


def finish_swap(comfy, pid, prefix, progress, job=None):
    if progress:
        progress(f"submitted (prompt {pid[:8]}), generating…")
    rec = wait_history(comfy, pid, progress=progress, job=job)
    outputs = rec.get("outputs", {})
    if "79" in outputs:
        outputs = {"79": outputs["79"]}
    infos = []
    for node_out in outputs.values():
        for key in ("images", "gifs", "videos"):
            infos += node_out.get(key, []) or []
    # Prefer the SaveVideo output (largest / mp4)
    infos.sort(key=lambda x: (0 if x.get("filename", "").endswith(".mp4") else 1,
                              x.get("filename", "")))
    if not infos:
        raise RuntimeError("Prompt succeeded but produced no output files")
    out_path = OUTPUTS_DIR / f"{prefix}.mp4"
    download_output(comfy, infos[0], out_path)
    return {"path": str(out_path), "filename": infos[0]["filename"],
            "subfolder": infos[0].get("subfolder", "")}


def build_generate_api(prompt_text, seed=777, width=768, height=1152):
    return {
        "1": {"class_type": "UNETLoader", "inputs": {
            "unet_name": "qwen_image_2.1_turbo_int8_convrot.safetensors",
            "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
            "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {
            "vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt_text}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": ""}},
        "6": {"class_type": "EmptySD3LatentImage", "inputs": {
            "width": width, "height": height, "batch_size": 1}},
        "7": {"class_type": "KSampler", "inputs": {
            "seed": int(seed), "steps": 8, "cfg": 1.0, "sampler_name": "euler",
            "scheduler": "simple", "denoise": 1.0, "model": ["1", 0],
            "positive": ["4", 0], "negative": ["5", 0], "latent_image": ["6", 0]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {
            "filename_prefix": "app_character", "images": ["8", 0]}},
    }


def run_generate(comfy, prompt_text, seed=777, progress=None):
    api = build_generate_api(prompt_text, seed)
    pid = submit_prompt(comfy, api)
    rec = wait_history(comfy, pid, timeout=900, progress=progress)
    img = rec["outputs"]["9"]["images"][0]
    data = http_bytes(comfy.rstrip("/") + "/view?" + urllib.parse.urlencode(
        {"filename": img["filename"], "subfolder": img.get("subfolder", ""), "type": "output"}))
    out_path = OUTPUTS_DIR / sanitize_name(img["filename"], "character.png")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return {"path": str(out_path), "data": data,
            "filename": sanitize_name(img["filename"], "character.png")}


# --------------------------------------------------------------------------
# Web jobs
# --------------------------------------------------------------------------

JOB_DIR = OUTPUTS_DIR / ".jobs"


def monitor_swap(job, graph, prefix):
    comfy = job["comfy"]
    resume = bool(job.get("prompt_id"))
    pid = job.get("prompt_id") or str(uuid.uuid4())
    ready = threading.Event()
    stop = threading.Event()

    def update(node, title, step, steps):
        SWAPS.progress(job, node, title, step, steps)

    watcher = threading.Thread(target=watch_prompt, daemon=True,
                               args=(comfy, pid, graph, update, stop, ready, lambda nodes: SWAPS.cached(job, nodes)))
    watcher.start()
    try:
        if not resume:
            ready.wait(5)
            SWAPS.submitted(job, pid, prefix)
            try:
                actual = submit_prompt(comfy, graph, pid)
            except urllib.error.HTTPError:
                raise
            except (OSError, http.client.HTTPException):
                # A lost POST response does not mean the GPU rejected the job.
                actual = pid
            if actual != pid:
                SWAPS.submitted(job, actual, prefix)
                pid = actual
        return finish_swap(comfy, pid, prefix, None, job)
    finally:
        stop.set()


def execute_swap(job):
    if job.get("prompt_id"):
        return monitor_swap(job, json.loads(TEMPLATE_PATH.read_text()), job["prefix"])
    SWAPS.set_hardware(job, detect_hardware(job["comfy"]))
    folder = JOB_DIR / job["inputs"]
    settings = job["settings"].copy()
    video_name = job["id"] + "-" + settings.pop("video_name")
    image_name = job["id"] + "-" + settings.pop("image_name")
    return run_swap(job["comfy"], (folder / "video").read_bytes(), video_name,
                    (folder / "photo").read_bytes(), image_name, job=job, **settings)


def cancel_prompt(job):
    url = job["comfy"] + "/api/jobs/" + job["prompt_id"] + "/cancel"
    return http_json("POST", url, {}, timeout=5).get("cancelled")


SWAPS: SwapQueue
GENERATIONS = {}


def start_generation(comfy, prompt, seed):
    job_id = uuid.uuid4().hex[:12]
    GENERATIONS[job_id] = {"status": "running", "message": "Generating character"}

    def runner():
        try:
            result = run_generate(comfy, prompt, seed)
            result.pop("data")
            GENERATIONS[job_id] = {"status": "done", "kind": "generate", "result": result}
        except Exception as error:
            GENERATIONS[job_id] = {"status": "error", "error": str(error)}

    threading.Thread(target=runner, daemon=True).start()
    return job_id


def get_job(job_id, metadata_only=False):
    job = SWAPS.lookup(job_id) or GENERATIONS.get(job_id)
    if not job:
        return {"status": "error", "error": "unknown job"}
    if job["status"] != "done":
        return job
    path = Path(job["result"]["path"])
    if not path.is_file():
        return {"status": "error", "error": "unknown job"}
    if metadata_only:
        return job
    data = base64.b64encode(path.read_bytes()).decode()
    return {**job, "result": {**job["result"], "b64": data}}


def read_input_bytes(payload, b64_key, name_key, path_key, fallback_name):
    """Resolve an input (base64 upload, server-side path, or previous output)."""
    if payload.get(b64_key):
        return base64.b64decode(payload[b64_key]), sanitize_name(payload.get(name_key), fallback_name)
    path = payload.get(path_key, "")
    if path:
        p = Path(path)
        if p.is_file():
            return p.read_bytes(), sanitize_name(p.name, fallback_name)
        # Treat as a file previously saved into outputs/
        p2 = OUTPUTS_DIR / Path(path).name
        if p2.is_file():
            return p2.read_bytes(), sanitize_name(p2.name, fallback_name)
    raise ValueError(f"No file supplied for '{path_key or b64_key}'")


# --------------------------------------------------------------------------
# Web UI
# --------------------------------------------------------------------------

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Realistic Character Swap</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:860px;margin:24px auto;padding:0 16px;background:#14161a;color:#eee}
 h1{font-size:22px} h2{font-size:17px;margin-top:28px}
 label{display:block;margin:10px 0 4px;font-size:13px;color:#bbb}
 input,select,textarea{width:100%;padding:8px;border-radius:6px;border:1px solid #444;background:#1e2126;color:#eee;box-sizing:border-box}
 textarea{min-height:64px} button{background:#4f7cff;color:#fff;border:0;padding:10px 18px;border-radius:8px;cursor:pointer;margin-top:12px}
 button:disabled{opacity:.5} .row{display:flex;gap:16px} .row>div{flex:1}
 #status{margin-top:12px;color:#9db8ff;white-space:pre-wrap}
 img,video{max-width:100%;margin-top:14px;border-radius:8px;background:#000}
 .hint{font-size:12px;color:#888;margin-top:4px}
</style></head><body>
<h1>Realistic Character Swap</h1>
<p class="hint">Local app wrapping your ComfyUI workflow. ComfyUI must be running (default http://127.0.0.1:8188).</p>

<h2>1 · Generate character</h2>
<label>Character prompt (full-body, head to shoes in frame works best)</label>
<textarea id="genPrompt">Full-body photograph of a woman in her early 30s standing facing the camera, long blonde hair tied in a ponytail, wearing round glasses, a teal denim jacket over a white t-shirt, dark blue jeans and white sneakers, plain light grey studio background, soft even lighting, photorealistic, sharp focus, head to shoes fully in frame</textarea>
<label>Seed</label><input id="genSeed" type="number" value="777">
<button id="genBtn">Generate character</button>
<img id="charPreview" style="display:none">
<div class="hint" id="charName"></div>

<h2>2 · Swap into video</h2>
<label>Source video file (upload) — or path on this machine below</label>
<input id="videoFile" type="file" accept="video/*">
<label>…or server-side video path</label>
<input id="videoPath" type="text" placeholder="/path/to/video.mp4">
<label>Replacement photo (upload; overrides generated character)</label>
<input id="imageFile" type="file" accept="image/*">
<label>Person to replace (tracking prompt, e.g. &ldquo;woman in yellow puffer jacket&rdquo;)</label>
<input id="who" type="text" value="woman">
<label>Replacement appearance and outfit</label>
<textarea id="describe">Long blonde hair tied in a ponytail, round glasses, teal denim jacket over a white t-shirt, dark blue jeans and white sneakers.</textarea>
<div class="row">
 <div><label>Start time (s)</label><input id="start" type="number" step="0.1" value="0"></div>
 <div><label>Duration setting (s; 0 = rest of clip, max ~15)</label><input id="seconds" type="number" step="0.5" value="3"></div>
 <div><label>Short side (px)</label><select id="shortSide"><option value="480">480 (fast)</option><option value="736">736 (sharper)</option></select></div>
</div>
<div class="row">
 <div><label>Steps</label><input id="steps" type="number" value="6"></div>
 <div><label>Seed</label><input id="seed" type="number" value="42"></div>
 <div><label><input id="lipsync" type="checkbox" style="width:auto"> Match mouth to source speech</label></div>
</div>
<button id="swapBtn">Run swap</button>
<div id="status"></div>
<video id="resultVideo" controls style="display:none"></video>

<script>
const $ = id => document.getElementById(id);
let generatedName = null;
async function fileB64(file){
  if(!file) return null;
  const buf = await file.arrayBuffer();
  let bin = ''; const bytes = new Uint8Array(buf);
  for(let i=0;i<bytes.length;i+=0x8000){ bin += String.fromCharCode.apply(null, bytes.subarray(i,i+0x8000)); }
  return {b64: btoa(bin), name: file.name};
}
async function pollJob(id, onDone){
  while(true){
    const r = await fetch('/api/jobs/'+id); const j = await r.json();
    if(j.status==='done') return onDone(j.result);
    if(j.status==='canceled') throw new Error('Job canceled');
    if(j.status==='error') throw new Error(j.error);
    $('status').textContent = j.status==='queued' ? 'Queued #'+j.position : j.message || 'running…';
    await new Promise(r=>setTimeout(r,5000));
  }
}
async function postJSON(path, payload){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
  const j = await r.json();
  if(j.error) throw new Error(j.error);
  return j;
}
$('genBtn').onclick = async () => {
  $('genBtn').disabled = true; $('status').textContent = 'Generating character…';
  try{
    const j = await postJSON('/api/generate', {prompt: $('genPrompt').value, seed: parseInt($('genSeed').value||'777')});
    await pollJob(j.job_id, res => {
      generatedName = res.filename;
      $('charPreview').src = 'data:image/png;base64,' + res.b64;
      $('charPreview').style.display = 'block';
      $('charName').textContent = 'Saved as: ' + res.filename;
    });
    $('status').textContent = 'Character ready.';
  }catch(e){ $('status').textContent = 'Error: ' + e.message; }
  $('genBtn').disabled = false;
};
$('swapBtn').onclick = async () => {
  $('swapBtn').disabled = true; $('status').textContent = 'Uploading + submitting…';
  try{
    const payload = {
      who: $('who').value, describe: $('describe').value,
      start: parseFloat($('start').value||'0'), seconds: parseFloat($('seconds').value||'3'),
      short_side: parseInt($('shortSide').value), steps: parseInt($('steps').value||'6'),
      seed: parseInt($('seed').value||'42'), lipsync: $('lipsync').checked,
      comfy: window.__COMFY || ''
    };
    const vf = await fileB64($('videoFile').files[0]);
    if(vf){ payload.video_b64 = vf.b64; payload.video_name = vf.name; }
    else payload.video_path = $('videoPath').value;
    const imf = await fileB64($('imageFile').files[0]);
    if(imf){ payload.image_b64 = imf.b64; payload.image_name = imf.name; }
    else if(generatedName){ payload.image_path = generatedName; }
    const j = await postJSON('/api/swap', payload);
    await pollJob(j.job_id, res => {
      const v = $('resultVideo');
      v.src = 'data:video/mp4;base64,' + res.b64; v.style.display = 'block';
      $('status').textContent = 'Done. Saved to: ' + res.path;
    });
  }catch(e){ $('status').textContent = 'Error: ' + e.message; }
  $('swapBtn').disabled = false;
};
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    comfy = DEFAULT_COMFY

    def log_message(self, fmt, *args):  # quieter logs
        sys.stderr.write("[app] " + (fmt % args) + "\n")

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            body = INDEX_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/health":
            ok, info = comfy_alive(self.comfy)
            self.send_json({"comfy_ok": ok, "comfy": self.comfy, "info": info})
        elif parsed.path == "/api/queue":
            self.send_json({**SWAPS.snapshot(), "host": host_metrics()})
        elif parsed.path.startswith("/api/jobs/"):
            job_id = parsed.path.split("/")[-1]
            metadata_only = urllib.parse.parse_qs(parsed.query).get("metadata") == ["1"]
            self.send_json(get_job(job_id, metadata_only))
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode() or "{}")
        except Exception:
            return self.send_json({"error": "invalid JSON body"}, 400)
        if not isinstance(payload, dict):
            return self.send_json({"error": "Expected a JSON object."}, 400)
        comfy = (payload.get("comfy") or self.comfy).rstrip("/")
        if parsed.path == "/api/generate":
            prompt_text = (payload.get("prompt") or "").strip()
            if not prompt_text:
                return self.send_json({"error": "prompt is required"}, 400)
            seed = int(payload.get("seed", 777))
            return self.send_json({"job_id": start_generation(comfy, prompt_text, seed)})
        if parsed.path == "/api/queue":
            if payload.get("id") is not None and not isinstance(payload["id"], str):
                return self.send_json({"error": "Invalid job ID."}, 400)
            try:
                SWAPS.control(payload.get("action"), payload.get("id"))
                return self.send_json(SWAPS.snapshot())
            except QueueConflict as error:
                return self.send_json({"error": str(error)}, 409)
            except OSError as error:
                return self.send_json({"error": str(error)}, 502)
        if parsed.path == "/api/swap":
            try:
                video, video_name = read_input_bytes(payload, "video_b64", "video_name", "video_path", "video.mp4")
                photo, image_name = read_input_bytes(payload, "image_b64", "image_name", "image_path", "character.png")
                settings = dict(video_name=video_name, image_name=image_name,
                                who=payload.get("who", "woman"), describe=payload.get("describe", ""),
                                start=float(payload.get("start", 0)), seconds=float(payload.get("seconds", 3)),
                                short_side=int(payload.get("short_side", 480)), steps=int(payload.get("steps", 6)),
                                seed=int(payload.get("seed", 42)), lipsync=bool(payload.get("lipsync", False)),
                                motion=int(payload.get("motion", 512)))
                for key in ("model", "lora", "lora_strength", "text_encoder", "video_vae", "describer"):
                    if payload.get(key) is not None:
                        if key != "lora_strength" and not isinstance(payload[key], str):
                            raise ValueError(f"Invalid {key} filename.")
                        settings[key] = payload[key]
                duration = float(payload.get("source_duration") or 0)
                if not all(math.isfinite(v) and v >= 0 for v in (duration, settings["seconds"], settings["start"])):
                    raise ValueError("Invalid clip timing.")
                job_id = SWAPS.enqueue(settings, comfy, video, photo, duration, detect_hardware(comfy))
                return self.send_json({"job_id": job_id})
            except (OSError, ValueError, TypeError) as error:
                return self.send_json({"error": str(error)}, 400)
        return self.send_json({"error": "not found"}, 404)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main():
    global SWAPS
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--comfy", default=DEFAULT_COMFY, help="ComfyUI base URL")
    sub = ap.add_subparsers(dest="cmd")

    sp = sub.add_parser("serve", help="run the web UI")
    sp.add_argument("--port", type=int, default=7860)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--comfy", dest="comfy_sub", default=None, help="ComfyUI base URL (overrides global)")

    gp = sub.add_parser("generate", help="generate a character image")
    gp.add_argument("--comfy", dest="comfy_sub", default=None, help="ComfyUI base URL (overrides global)")
    gp.add_argument("--prompt", required=True)
    gp.add_argument("--out", required=True)
    gp.add_argument("--seed", type=int, default=777)

    wp = sub.add_parser("swap", help="swap a character into a video")
    wp.add_argument("--comfy", dest="comfy_sub", default=None, help="ComfyUI base URL (overrides global)")
    wp.add_argument("--video", required=True)
    wp.add_argument("--image", required=True)
    wp.add_argument("--out", required=True)
    wp.add_argument("--who", default="woman")
    wp.add_argument("--describe", default="")
    wp.add_argument("--start", type=float, default=0.0)
    wp.add_argument("--duration", type=float, default=3.0)
    wp.add_argument("--short-side", type=int, default=480, choices=[480, 736])
    wp.add_argument("--steps", type=int, default=6)
    wp.add_argument("--seed", type=int, default=42)
    wp.add_argument("--lipsync", action="store_true")
    wp.add_argument("--motion", type=int, default=512)
    wp.add_argument("--model", default=None, help="UNET filename override")
    wp.add_argument("--lora", default=None)
    wp.add_argument("--lora-strength", type=float, default=None)
    wp.add_argument("--text-encoder", default=None)
    wp.add_argument("--video-vae", default=None)
    wp.add_argument("--describer", default=None)

    args = ap.parse_args()
    if getattr(args, "comfy_sub", None):
        args.comfy = args.comfy_sub
    if not args.cmd:
        ap.print_help()
        return 2

    ok, info = comfy_alive(args.comfy)
    if not ok and args.cmd != "serve":
        print(f"ERROR: cannot reach ComfyUI at {args.comfy}: {info}", file=sys.stderr)
        print("Start it first, e.g.: /path/to/ComfyUI/venv/bin/python "
              "/path/to/ComfyUI/main.py --listen 127.0.0.1 --port 8188 --max-upload-size 1024", file=sys.stderr)
        return 1
    if ok:
        print(f"ComfyUI OK: {info}")
    else:
        # serve: keep running so /api/health reports the outage and it recovers when ComfyUI is up.
        print(f"WARNING: ComfyUI not reachable yet at {args.comfy} ({info}); serving anyway.", file=sys.stderr)

    if args.cmd == "serve":
        Handler.comfy = args.comfy
        server = ThreadingHTTPServer((args.host, args.port), Handler)
        SWAPS = SwapQueue(JOB_DIR, execute_swap, cancel_prompt)
        threading.Thread(target=SWAPS.run, daemon=True).start()
        print(f"Serving http://{args.host}:{args.port}  (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0

    if args.cmd == "generate":
        res = run_generate(args.comfy, args.prompt, args.seed,
                           progress=lambda m: print(m, flush=True))
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(Path(res["path"]).read_bytes())
        print(f"character saved: {out} ({out.stat().st_size/1e6:.1f} MB)")
        return 0

    if args.cmd == "swap":
        res = run_swap(
            args.comfy,
            Path(args.video).read_bytes(), Path(args.video).name,
            Path(args.image).read_bytes(), Path(args.image).name,
            who=args.who, describe=args.describe, start=args.start,
            seconds=args.duration, short_side=args.short_side,
            steps=args.steps, seed=args.seed, lipsync=args.lipsync,
            motion=args.motion, model=args.model, lora=args.lora,
            lora_strength=args.lora_strength, text_encoder=args.text_encoder,
            video_vae=args.video_vae, describer=args.describer,
            progress=lambda m: print(m, flush=True),
        )
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(Path(res["path"]).read_bytes())
        print(f"swapped video saved: {out} ({out.stat().st_size/1e6:.1f} MB)")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
