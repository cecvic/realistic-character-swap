# Realistic Character Swap — reusable workflow + local app

Two ways to reuse the same pipeline:

1. **`workflow.json`** — the ComfyUI graph (drag into ComfyUI). Defaults to the
   exact upstream INT8 Singularity V2 diffusion model.
2. **`app.py`** — a dependency-free wrapper (web UI + CLI) that generates a
   character image, uploads a source video + reference photo to your running
   ComfyUI, runs the swap via its API, and saves the result.

## Prerequisites

- ComfyUI running locally (default `http://127.0.0.1:8188`)
- Custom node packs in `ComfyUI/custom_nodes/`:
  [comfyui-h3-oneclick-swap](https://github.com/D3voz/comfyui-h3-oneclick-swap) ·
  [ComfyUI-Fantastic-MiniMaxH3-PromptBuilder](https://github.com/Adudeguyman/ComfyUI-Fantastic-MiniMaxH3-PromptBuilder)
- Models (filenames must match `template_api.json` / `workflow.json`):
  - `Minimax-h3_Singularity_ref2va_v2_pruned_int8.safetensors` (diffusion)
  - `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` (turbo LoRA)
  - `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` (text encoder)
  - `qwen3vl_8b_int8_convrot.safetensors` (describer)
  - `minimax_h3_video_vae_int8_convrot.safetensors`,
    `minimax_h3_audio_vae_fp32.safetensors`
  - `sam3.1_multiplex_fp16.safetensors` (SAM tracking)
  - For character generation: `qwen_image_2.1_turbo_int8_convrot.safetensors`,
    `qwen_image_2.1_vae_bf16.safetensors`
  Put them in ComfyUI's `models/` folders (or register a shared models
  directory in `extra_model_paths.yaml`). See `deploy/models.tsv` in the
  repo root for exact download URLs.

## Web app

```bash
python3 app.py serve --port 7860
# open http://127.0.0.1:7860
```

1. Generate a character (full-body prompt works best) or upload your own photo.
2. Choose a source video (upload, or a path on this machine), tracking prompt
   ("Person to replace"), appearance/outfit description, start time, duration,
   resolution, steps, seed.
3. Run swap → the result video is shown inline and saved under `outputs/`.

## CLI

```bash
# generate a character
python3 app.py generate --prompt "Full-body photograph of a woman ..." \
    --seed 777 --out character.png

# swap (example: the measured 5 s test)
python3 app.py swap --video stock_24fps.mp4 --image character.png \
    --who "woman in yellow puffer jacket" \
    --describe "Long blonde hair tied in a ponytail, round glasses, teal denim jacket over a white t-shirt, dark blue jeans and white sneakers." \
    --start 3 --duration 5 --short-side 736 --seed 42 --out swapped_5s.mp4
```

Source video should be constant **24 fps** (convert with
`ffmpeg -vf fps=24` if needed). Duration rounds down to H3's supported frame
counts: 3 s → 56 frames (2.3 s), 5 s → 107 frames (4.5 s), 4.5 s → 107 frames.

## Measured timings (RTX 3060 12 GB, warm server)

| Job | Time |
|---|---|
| Character image (Qwen Image Turbo, 768×1152) | ~24 s |
| Swap 3 s @ 480 px, INT8 (56f) | 137 s execution |
| Swap 5 s @ 736 px, INT8 (107f) | **10:47 execution, 11.0 min wall** |
| Swap 3 s @ 736 px, INT4 (56f) | 220 s execution |

Notes from testing:

- Use the **INT8 Singularity** model: measured ~29% less grain than the INT4
  substitute on identical settings. FP16 VAE made no visible difference.
- **Steps > 6 with the turbo LoRA does nothing** (6 vs 12 steps: same grain,
  same time). Keep steps=6.
- 736 px costs more time but is visibly sharper, especially for close-ups.
- Starting a clip mid-turn/back-view can drift the *outfit* (the model infers
  clothing from ambiguous frames); starting on a clear frontal segment keeps
  the reference outfit. Be explicit in the description ("no hat", item list).
- Long clips: render in segments (split at hard cuts) — see the workflow's
  built-in Quick start note.
