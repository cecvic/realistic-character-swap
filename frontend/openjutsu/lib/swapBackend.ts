// Simple-mode adapter: run Openjutsu's Simple motion transfer on the local
// character-swap backend (character-swap-app/app.py) instead of the Comfy SDK.
// Enabled by setting SWAP_BACKEND_URL (e.g. http://127.0.0.1:7860) in .env.local.
// When unset, every mode uses the upstream SDK/proxy path unchanged.
//
// Field mapping (Openjutsu Simple -> swap backend):
//   target ("What to replace", SAM prompt)      -> who
//   role after " - " (appearance text)          -> describe ("" = backend describer)
//   section start/length                        -> start / seconds (0 = whole clip)
//   resolution preset/custom short edge         -> short_side 480 or 736 (nearest)
//   motion size                                 -> motion reference size
//   model/lora/text encoder/video VAE/describer -> same-named backend overrides
//   steps/seed/noLipSync                        -> steps/seed/lipsync (inverted)
// Only the first enabled LoRA is passed: the backend workflow has one LoRA node.
// Hat fix, mask margin and clip chunking have no backend equivalent and are ignored;
// the backend renders one pass up to ~15 s.

import { HttpError, type StoredFile } from "./http.ts";
import { readFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import type { PublicJob } from "./comfy.ts";
import type { ModelSettings } from "./model.ts";
import type { Resolution, Section, SimpleSettings } from "./simple.ts";

export function swapBackendUrl(): string {
  return (process.env.SWAP_BACKEND_URL?.trim() || "http://127.0.0.1:7860").replace(/\/+$/, "");
}

export function swapBackendEnabled(): boolean {
  return !!process.env.SWAP_BACKEND_URL?.trim();
}

export const SWAP_BACKEND_UNAVAILABLE =
  "Could not reach the character-swap backend. Start it with `python3 app.py serve --port 7860` " +
  "in character-swap-app (and ComfyUI on :8188), then try again.";

type BackendJob =
  | { status: "running" | "queued" | "canceled"; message?: string; position?: number; step?: number; steps?: number }
  | { status: "done"; result?: { filename?: string; path?: string; b64?: string } }
  | { status: "error"; error?: string };

// Simple jobs use the Python backend's 12-hex IDs. The SDK uses UUIDs.
// Routing must survive server restarts and separate Next.js workers.
export function isSwapJob(id: string): boolean {
  return swapBackendEnabled() && /^[a-f0-9]{12}$/.test(id);
}

function describeFromRole(role: string): string {
  const text = (role ?? "").replace(/\s+/g, " ").trim();
  const dash = text.indexOf(" - ");
  return dash >= 0 ? text.slice(dash + 3).trim() : "";
}

function shortSideFor(resolution: Resolution): number {
  const shortEdge = typeof resolution === "string" ? parseInt(resolution, 10) : Math.min(resolution.width, resolution.height);
  return shortEdge <= 608 ? 480 : 736;
}

async function backendFetch(path: string, init?: RequestInit): Promise<Response> {
  return fetch(`${swapBackendUrl()}${path}`, { ...init, signal: AbortSignal.timeout(30000) });
}

export async function swapBackendHealthy(): Promise<boolean> {
  try {
    const response = await backendFetch("/api/health");
    return response.ok;
  } catch {
    return false;
  }
}

export async function submitSimpleBackend(
  video: StoredFile,
  section: Section,
  picture: StoredFile,
  settings: SimpleSettings,
  model: ModelSettings,
): Promise<PublicJob> {
  const [videoBytes, pictureBytes] = await Promise.all([readFile(video.path), readFile(picture.path)]);
  const lora = model.loras.find((l) => l.enabled !== false && l.strength !== 0);
  let response: Response;
  try {
    response = await backendFetch("/api/swap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        video_b64: videoBytes.toString("base64"),
        video_name: video.name,
        image_b64: pictureBytes.toString("base64"),
        image_name: picture.name,
        who: settings.target?.trim() || "person",
        describe: describeFromRole(settings.role),
        start: section.start,
        source_duration: section.sourceDuration,
        seconds: section.length > 0 ? section.length : 0,
        short_side: shortSideFor(settings.resolution),
        motion: settings.motion,
        steps: model.steps,
        seed: settings.seed,
        lipsync: !settings.noLipSync,
        model: model.model,
        lora: lora?.name,
        lora_strength: lora?.strength,
        text_encoder: model.textEncoder,
        video_vae: model.videoVae,
        describer: model.describer,
      }),
    });
  } catch {
    throw new Error(SWAP_BACKEND_UNAVAILABLE);
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok || !body.job_id) {
    throw new Error(typeof body.error === "string" && body.error ? body.error : SWAP_BACKEND_UNAVAILABLE);
  }
  const id = String(body.job_id);
  return { id, status: "queued", queuePosition: null, error: null, video: null, data: null };
}

async function fetchBackendJob(id: string, includeOutput = false): Promise<BackendJob> {
  let response: Response;
  try {
    response = await backendFetch(`/api/jobs/${encodeURIComponent(id)}${includeOutput ? "" : "?metadata=1"}`);
  } catch {
    throw new HttpError(502, SWAP_BACKEND_UNAVAILABLE);
  }
  return (await response.json()) as BackendJob;
}

function publicFromBackend(id: string, job: BackendJob): PublicJob {
  if (job.status === "done" && job.result) {
    return {
      id,
      status: "succeeded",
      queuePosition: null,
      error: null,
      video: { id: "0", name: job.result.filename ?? "swapped.mp4", url: `/api/jobs/${id}/outputs/0` },
      data: null,
    };
  }
  if (job.status === "error" && job.error === "unknown job") {
    return { id, status: "expired", queuePosition: null, error: null, video: null, data: null };
  }
  if (job.status === "error") {
    return { id, status: "failed", queuePosition: null, error: job.error ?? "The swap backend job failed.", video: null, data: null };
  }
  return { id, status: job.status, queuePosition: "position" in job ? job.position ?? null : null, error: null, video: null, data: null };
}

export async function getSwapJob(id: string): Promise<PublicJob> {
  return publicFromBackend(id, await fetchBackendJob(id));
}

export async function getSwapOutput(id: string, outputId: string, range: string | null) {
  if (outputId !== "0") throw new HttpError(404, "This job has no such output.");
  const job = await fetchBackendJob(id, true);
  if (job.status !== "done" || !job.result?.b64) throw new HttpError(404, "This job has no such output.");
  const bytes = Buffer.from(job.result.b64, "base64");
  const match = range?.match(/^bytes=(\d*)-(\d*)$/);
  if (match && (match[1] || match[2])) {
    const start = match[1] ? parseInt(match[1], 10) : Math.max(0, bytes.length - parseInt(match[2], 10));
    const end = match[2] ? Math.min(parseInt(match[2], 10), bytes.length - 1) : bytes.length - 1;
    if (!(start <= end)) throw new HttpError(404, "This job has no such output.");
    const slice = bytes.subarray(start, end + 1);
    return {
      name: job.result.filename ?? "swapped.mp4",
      response: new Response(new Uint8Array(slice), {
        status: 206,
        headers: {
          "Content-Type": "video/mp4",
          "Content-Length": String(slice.length),
          "Content-Range": `bytes ${start}-${end}/${bytes.length}`,
          "Accept-Ranges": "bytes",
        },
      }),
    };
  }
  return {
    name: job.result.filename ?? "swapped.mp4",
    response: new Response(new Uint8Array(bytes), {
      status: 200,
      headers: {
        "Content-Type": "video/mp4",
        "Content-Length": String(bytes.length),
        "Accept-Ranges": "bytes",
      },
    }),
  };
}

// SSE stream in the shape components/openjutsu.tsx consumes: {type:"job"|"progress"|"error", ...}.
export function swapJobEvents(request: Request, id: string): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream({
    async start(controller) {
      let closed = false;
      const send = (data: unknown) => {
        if (closed || request.signal.aborted) return;
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(data)}\n\n`));
      };
      try {
        controller.enqueue(encoder.encode("retry: 2000\n\n"));
        let lastMessage = "";
        for (;;) {
          if (request.signal.aborted) break;
          const job = await fetchBackendJob(id).catch((error: unknown) => {
            if (error instanceof HttpError && error.status === 502) return null;
            throw error;
          });
          if (job === null) {
            send({ type: "error", message: SWAP_BACKEND_UNAVAILABLE });
            break;
          }
          const pub = publicFromBackend(id, job);
          send({ type: "job", job: pub });
          if (job.status === "running" || job.status === "queued") {
            const message = job.message ?? "";
            if (message && (message !== lastMessage || job.steps)) {
              lastMessage = message;
              send({
                type: "progress",
                node: { title: message, classType: "SwapBackend", clip: null },
                step: job.step ?? null,
                steps: job.steps ?? null,
              });
            }
            await sleep(2000);
            continue;
          }
          break;
        }
      } catch (error) {
        if (!request.signal.aborted) {
          send({ type: "error", message: error instanceof Error ? error.message : "Lost the job stream." });
        }
      } finally {
        closed = true;
        if (!request.signal.aborted) controller.close();
      }
    },
  });
  return new Response(stream, {
    headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", Connection: "keep-alive" },
  });
}

export async function swapQueue(command?: { action: string; id?: string }): Promise<Response> {
  try {
    const response = await backendFetch("/api/queue", {
      cache: "no-store",
      ...(command && { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(command) }),
    });
    return Response.json(await response.json(), { status: response.status, headers: { "Cache-Control": "no-store" } });
  } catch {
    return Response.json({ error: SWAP_BACKEND_UNAVAILABLE }, { status: 502 });
  }
}
