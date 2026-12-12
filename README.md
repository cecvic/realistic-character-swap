# Realistic Character Swap — workflow, app & cloud deployment

Replace one person in a 24 fps video with the person from a single reference
photo (or a generated character), using MiniMax H3 Singularity V2 inside
ComfyUI: SAM 3.1 tracks the subject, a grey mannequin carries the source
performance, and H3 regenerates only the masked person with the reference
identity/outfit. The source soundtrack is preserved.

```
Browser ─▶ OpenJutsu (Next.js, :3000) ─▶ swap backend (app.py, :7860) ─▶ ComfyUI (:8188) ─▶ GPU
                frontend/openjutsu         backend/                      ComfyUI + models
```

## Layout

| Path | What |
|---|---|
| `backend/workflow.json` | ComfyUI graph (drag into ComfyUI). Defaults to the exact upstream INT8 Singularity model. The graph's own **Quick start** note documents inputs. |
| `backend/app.py` | Python backend + web UI + CLI (generate character, run swap via ComfyUI API, poll, download result). |
| `backend/template_api.json` | API-format prompt the backend patches per run. |
| `frontend/openjutsu/` | [OpenJutsu](https://github.com/D3voz/openjutsu) UI (MIT), with Simple mode wired to the backend above. See `frontend/openjutsu/SWAP_BACKEND.md`. |
| `deploy/` | One-shot VM installer + model manifest + RunPod start script + systemd units. |

## Quick start (local machine with NVIDIA GPU)

Prereqs: NVIDIA driver + CUDA, Python 3.10+, Node 22+, ~60 GB free disk.

```bash
git clone https://github.com/cecvic/realistic-character-swap.git
cd realistic-character-swap
bash deploy/bootstrap.sh --start-services   # installs ComfyUI, nodes, models (~53 GB), builds frontend
# then open http://127.0.0.1:3000
```

Or use the pieces yourself: run ComfyUI (with the two custom-node packs from
`deploy/bootstrap.sh` installed and the models from `deploy/models.tsv` in
`ComfyUI/models/`), install `python3 -m pip install -r backend/requirements.txt` in your virtual environment. Run `python3 backend/app.py serve --port 7860`, then
`npm ci && npm run build && npm start` in `frontend/openjutsu`.

## Swap queue

Use **Simple motion transfer** with `SWAP_BACKEND_URL` configured. Select a video and a character, then choose **Add to queue**. Use **Add more videos** to submit a batch with the same character, settings and time range. You can edit the form and submit more jobs while the GPU is busy.

The queue runs one swap at a time. **Pause queue** holds waiting jobs while the current swap finishes. **Move to front** changes which swap goes next. **Cancel** targets only the selected job. **Recent** shows the last 30 finished jobs with downloads and retry controls for failed or canceled jobs.

Progress comes from ComfyUI events and refreshes every two seconds. Percentages and step counts describe the current stage. Each job shows the primary device and VRAM reported by ComfyUI. The backend checks hardware at submission and again at dispatch.

**Estimated finish** includes earlier jobs in the queue. The estimate uses the median of up to ten successful swaps on the same ComfyUI endpoint with matching GPU, VRAM, system RAM, frame count and workflow settings. During sampling, the queue combines live step speed with the time previous runs took to finish after sampling. When paused or blocked by an unknown finish time, waiting jobs show their estimated render duration if available.

For new clip lengths the queue scales nearby timings at the same resolution. With no matching history, six-step H3 INT8 swaps can use warm GPU benchmarks (RTX 3060 12 GiB at 480 or 736 px, RTX 4090 24 GiB at 480 px). The 56-frame 480 px runs with the v0.1 LoRA and NVFP4 encoder took 214 seconds locally and 312 seconds on the rented 4090. These timings reflect those hosts, including model loading and offloading. Cold starts and shared machines can take longer. Other setups learn from completed jobs. Until then, live stage estimates appear when step data is available.

Use one backend process per output directory. The queue stores job metadata and pending inputs under `backend/outputs/.jobs/`. A restart reconnects to submitted prompts. Successful swaps release their local input copies. Failed and canceled swaps retain inputs for retry. ComfyUI manages its own uploaded copies separately.

### Reusing work and measuring performance

Queued Simple swaps use SHA-256 filenames for video and photo inputs. Identical files with the same extension keep the same identity across jobs. ComfyUI checks dependencies before reusing tracking, masks, encoding or other outputs. A changed character, seed, clip range or prompt still invalidates the affected nodes. ComfyUI can evict cached results under memory pressure. The backend never forces a cache hit or changes the model, precision, sampler, resolution or step count.

- **Group by video** moves waiting jobs with the same video and endpoint together. It preserves order within each group and leaves the active job alone. Without this action, queue order stays manual.
- **Stage timings** shows observed wall time for selected H3 nodes and marks confirmed cache hits. Times can include initialization and omit work during a disconnect. The ETA adjusts after ComfyUI confirms hits, using comparable cached runs or subtracting previously measured stage costs. Waiting jobs assume no hits.
- **Backend host** reports Linux RAM and swap usage plus NVIDIA utilization, VRAM, temperature and active thermal throttling when available. These are host metrics, which can differ from the rendering device when using remote ComfyUI. Sampling is read-only and shared between queue viewers.
- For a local backend set `SWAP_COMFY_INPUT_DIR` to the configured ComfyUI server's actual input directory, for example `$HOME/ComfyUI/input`. The deployment scripts set this automatically. The backend skips a transfer only after verifying the local file's hash. Leave it unset for remote servers. Normal uploads use ComfyUI's duplicate detection to preserve file modification times.
- Set `SWAP_REUSE_INPUTS=0` on the backend to restore per-job upload names. ComfyUI still manages its own normal node cache.

### Checking an optimization before rollout

With the worker idle, render a baseline with reuse disabled. Enable reuse, warm the same source with a different photo, then repeat the baseline using its original photo, section, seed, settings and software. Check the confirmed stages and elapsed times in **Recent**. Run the following on the two original output files with FFmpeg and ffprobe installed.

```bash
python3 backend/verify_swap.py baseline.mp4 candidate.mp4
```

Exit 0 means matching decoded video frames, audio samples, timestamps and checked stream properties. Exit 1 indicates a difference. Exit 2 indicates verification could not run. The comparison is conservative and may reject differently packetized streams. Check baseline repeatability before attributing a mismatch to caching. No speedup or pixel identity is guaranteed across installations.

## CLI examples

```bash
python3 backend/app.py generate --prompt "Full-body photograph of a woman ..." --out character.png
python3 backend/app.py swap --video in_24fps.mp4 --image character.png \
  --who "woman in yellow puffer jacket" \
  --describe "Long blonde hair tied in a ponytail, round glasses, teal denim jacket, dark jeans, white sneakers." \
  --start 3 --duration 5 --short-side 736 --out swapped.mp4
```

Source video must be constant **24 fps** (`ffmpeg -vf fps=24` if needed).
Duration rounds to H3 frame counts: 3 s → 56f (2.3 s), 5 s → 107f (4.5 s),
10.5 s → 243f. One pass caps at ~15 s; split longer clips at cuts.

## Deploy on rented GPUs (Vast.ai / RunPod)

Both platforms run the same `deploy/bootstrap.sh`; the difference is how the
box is provisioned and exposed. **Only the frontend port (3000) should ever
be public** — ComfyUI (:8188) and the backend (:7860) stay on loopback and
are reached server-side. If you bind the frontend beyond loopback, set
`OPENJUTSU_PASSWORD` first (OpenJutsu refuses to start exposed without it).

### Vast.ai (bare VM, SSH in)

1. Rent an Ubuntu 22.04/24.04 instance with CUDA drivers, ≥80 GB disk.
   GPU: **RTX 4090 24 GB** recommended (fast, no model offloading);
   RTX 3090 24 GB / A40 48 GB also good. 12 GB cards work (models offload
   to RAM — that's how this was developed on an RTX 3060) but are slower.
2. SSH in and run:

   ```bash
   git clone https://github.com/cecvic/realistic-character-swap.git
   cd realistic-character-swap
   OPENJUTSU_PASSWORD='choose-a-long-password' BIND_FRONTEND=0.0.0.0 \
     sudo bash deploy/bootstrap.sh --systemd --with-character-gen
   ```

   This installs everything, downloads models (~53 GB, resumable), builds
   the frontend, and installs/enables three systemd services
   (`character-swap-comfyui`, `-swap-backend`, `-openjutsu`).
3. Open `http://<vm-ip>:3000` (or keep it private with an SSH tunnel:
   `ssh -L 3000:127.0.0.1:3000 user@<vm-ip>`, then skip `BIND_FRONTEND`
   and the password).

### RunPod (Pod)

1. Create a Pod from any CUDA base template with a ≥80 GB volume; set the
   start command (or run over SSH):

   ```bash
   bash deploy/runpod-start.sh
   ```

   It clones/updates the repo into `/workspace`, installs into
   `/workspace/cs-install` (persistent across pod restarts on the same
   volume), downloads models once, starts all services, and prints the
   frontend URL (`https://<pod-id>-3000.proxy.runpod.net`).
2. Add `--with-character-gen` via `WITH_CHARACTER_GEN=1` if you want the
   Qwen-Image character generator models too (~8 GB extra).

First boot is dominated by model downloads (~53 GB); later boots reuse them.
Generation itself is benchmarked below — on bigger GPUs expect the sampling
portion to scale roughly with GPU throughput vs. the 3060 figures.

## Measured timings (RTX 3060 12 GB, warm server)

| Job | Time |
|---|---|
| Character image (Qwen Image Turbo 768×1152) | ~24 s |
| Swap 3 s @ 480 px, INT8 (56f, v1.0 LoRA, INT4 encoder) | 137 s execution |
| Swap 3 s @ 736 px, INT8 (56f) | 220 s execution (INT4) |
| Swap 5 s @ 736 px, INT8 (107f) | 10:47 execution |
| Swap 10.5 s @ 736 px, INT8 (243f) | 30:35 execution |

Sharp edges worth knowing (all measured):

- **INT8 Singularity ≫ INT4 substitute** for grain (~29% less measured
  noise). FP16 VAE made no visible difference.
- **Steps > 6 with the turbo LoRA does nothing** (6 vs 12 steps: same grain,
  same time). Keep steps=6.
- Input resolution (1080p vs native 480p source) barely matters at the same
  output setting — the workflow rescales internally to 480/736. Keep the
  best-resolution source for 736 px finals.
- Large source files need ComfyUI's `--max-upload-size 1024` (already in the launch commands here).
- Outfit fidelity varies when a segment starts mid-turn/back-view (the model
  infers clothing from ambiguous frames); frontal starts keep the reference
  outfit. Be explicit in descriptions ("no hat", item lists).

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `COMFY_PORT` / `BACKEND_PORT` / `FRONTEND_PORT` | 8188 / 7860 / 3000 | Service ports |
| `INSTALL_ROOT` | `/opt/character-swap` (RunPod: `/workspace/cs-install`) | ComfyUI + logs location |
| `COMFY_REF` | `v0.46.0` | ComfyUI git tag to install |
| `BIND_FRONTEND` | `127.0.0.1` | Frontend bind address |
| `OPENJUTSU_PASSWORD` | _(empty)_ | Required if frontend is exposed beyond loopback |
| `SWAP_BACKEND_URL` | `http://127.0.0.1:7860` | Set in frontend `.env.local` by the installer |

## Credits & licenses

- Workflow adapted from [The_frizzy1's H3 Singularity Swap](https://huggingface.co/The-frizzy1/The_frizzy1-Workflows)
  (MIT notice embedded in `backend/workflow.json`).
- Frontend: [OpenJutsu](https://github.com/D3voz/openjutsu) by D3voz (MIT,
  see `frontend/openjutsu/LICENSE`), modified to run Simple mode on this backend.
- Custom nodes: [comfyui-h3-oneclick-swap](https://github.com/D3voz/comfyui-h3-oneclick-swap),
  [ComfyUI-Fantastic-MiniMaxH3-PromptBuilder](https://github.com/Adudeguyman/ComfyUI-Fantastic-MiniMaxH3-PromptBuilder).
- Models are downloaded from their Hugging Face repos (see `deploy/models.tsv`)
  under each repo's license; they are not redistributed here.
