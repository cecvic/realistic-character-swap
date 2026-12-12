# Simple mode on the local character-swap backend

This checkout wires Openjutsu's **Simple motion transfer** mode to the local
character-swap backend (`backend/app.py`) instead of the Comfy
SDK/proxy path. Simple swaps use the persistent queue in the Python service.

```
Browser ─▶ Next (/api/jobs, /api/jobs/[id], .../events, .../outputs, /api/setup)
              │  lib/swapBackend.ts (when SWAP_BACKEND_URL is set)
              ▼
        swap backend :7860  ──▶  ComfyUI :8188 (template_api.json workflow)
```

All other modes (Advanced, Object, Face, Colour, Montage, …) still use the
upstream SDK path and need `comfy-api-proxy` on :8189 as described in the
README. Model pickers still read ComfyUI directly (`COMFYUI_URL`, default
:8188).

## Run it (three processes)

```bash
# 1. ComfyUI on :8188 (already configured with the swap models/nodes)
# 2. Swap backend
cd ../../backend
python3 -m pip install -r requirements.txt
python3 app.py serve --port 7860
# 3. Openjutsu (this folder; .env.local already sets SWAP_BACKEND_URL)
npm ci && npm run build && npm start   # http://127.0.0.1:3000
```

`.env.local` keys: `SWAP_BACKEND_URL=http://127.0.0.1:7860`,
`COMFYUI_URL=http://127.0.0.1:8188`. Unset `SWAP_BACKEND_URL` to return
Simple mode to the upstream SDK path.

## Field mapping (Simple settings → backend)

| Openjutsu | Backend |
|---|---|
| What to replace (`target`, SAM prompt) | `who` |
| Role after `" - "` (appearance) | `describe` (blank role part = backend describer) |
| Part start/length | `start` / `seconds` (whole clip = 0, one pass up to ~15 s) |
| Resolution preset/custom | `short_side` 480 or 736 (nearest) |
| Motion reference size | `motion` (512/768/1376) |
| Base model / first LoRA / text encoder / video VAE / describer | same-named template overrides |
| Steps / seed / No lip-sync | `steps` / `seed` / `lipsync` (inverted) |

Defaults in `lib/model.ts` point at the local install
(INT8 Singularity + ref2v turbo v1.0), not the workflow exports' files.

## Limitations

- Simple mode only; single-pass rendering (no clip chaining — parts longer
  than ~15 s are capped by the backend workflow).
- Hat fix, mask margin and clip-seconds chunking are ignored in this mode.
- Only the first enabled LoRA is passed (the backend workflow has one LoRA node).
- Queue controls cover Simple swaps. Other modes use the SDK job manager.
- The server reads progress from ComfyUI's WebSocket and reconciles completion with prompt history. See the [queue guide](../../README.md#swap-queue) for timing and restart behavior.
