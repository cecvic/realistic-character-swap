"use client";

import { useEffect, useRef, useState } from "react";

type Swap = {
  id: string;
  name: string;
  photo?: string;
  created: number;
  started?: number;
  finished?: number;
  status: "queued" | "running" | "done" | "error" | "canceled";
  position?: number;
  message?: string;
  error?: string;
  step?: number;
  steps?: number;
  seconds?: number;
  start?: number;
  short_side?: number;
  eta?: number;
  stage_eta?: number;
  can_cancel: boolean;
  can_retry: boolean;
};

type Snapshot = { paused: boolean; jobs: Swap[]; now: number };
const labels = { queued: "Waiting", running: "Running", done: "Completed", error: "Failed", canceled: "Canceled" };

function duration(seconds: number) {
  const value = Math.max(0, Math.round(seconds));
  return value < 60 ? `${value}s` : `${Math.floor(value / 60)}m ${String(value % 60).padStart(2, "0")}s`;
}

function Timing({ job, now }: { job: Swap; now: number }) {
  const fraction = job.steps && job.step != null ? Math.min(1, Math.max(0, job.step / job.steps)) : null;
  const active = job.status === "running";
  return (
    <div className="queue-timing">
      <div>
        <strong>{job.position ? `#${job.position} in queue` : labels[job.status]}</strong>
        {job.started && <small>{duration((job.finished ?? now) - job.started)}{active && " elapsed"}</small>}
      </div>
      {active && <>
        <span>{job.message || "Preparing"}{fraction !== null && ` · ${job.step}/${job.steps} (${Math.round(fraction * 100)}%)`}</span>
        <progress aria-label="Current stage progress" max={1} value={fraction ?? undefined} />
      </>}
      {(active || job.position) && <small>
        {job.eta && job.eta > now ? `Estimated finish ${new Date(job.eta * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} · ~${duration(job.eta - now)} left`
          : active && job.stage_eta && job.stage_eta > now ? `~${duration(job.stage_eta - now)} left in this stage` : "ETA pending timing data"}
      </small>}
      {job.error && <span className="error">{job.error}</span>}
    </div>
  );
}

export function SwapQueue({ onOpen, refresh, onAvailable }: {
  onOpen: (id: string, created: number) => void;
  refresh: number;
  onAvailable: (enabled: boolean) => void;
}) {
  const [data, setData] = useState<Snapshot | null>(null);
  const [recent, setRecent] = useState(false);
  const [problem, setProblem] = useState("");
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const revision = useRef(0);

  useEffect(() => {
    if (refresh > 0) setRecent(false);
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      const request = revision.current;
      try {
        const response = await fetch("/api/queue", { cache: "no-store", signal: controller.signal });
        const body = await response.json();
        if (controller.signal.aborted) return;
        if (body.enabled === false) return;
        if (!response.ok || !Array.isArray(body.jobs)) throw new Error(body.error || "Queue unavailable.");
        if (request === revision.current) {
          onAvailable(true);
          setData(body);
          setProblem("");
        }
      } catch {
        if (controller.signal.aborted) return;
        setProblem("Queue disconnected. Retrying…");
      }
      if (!controller.signal.aborted) timer = setTimeout(poll, 2000);
    }
    poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [refresh, onAvailable]);

  async function command(action: string, id?: string) {
    if (busy) return;
    setBusy(true);
    setActionError("");
    try {
      const response = await fetch("/api/queue", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action, id }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || "Could not update the queue.");
      revision.current++;
      setData(body);
      if (action === "retry") setRecent(false);
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "Could not update the queue.");
    } finally {
      setBusy(false);
    }
  }

  if (!data) return problem ? <p role="status">{problem}</p> : null;
  const pending = data.jobs.filter(j => j.status === "queued" || j.status === "running");
  const finished = data.jobs.filter(j => j.status !== "queued" && j.status !== "running");
  const now = data.now;
  return (
    <section className="panel swap-queue" aria-label="Swap queue">
      <div className="queue-header">
        <h2>Swap queue <span>{pending.length}</span></h2>
        <div className="segmented">
          <button className={!recent ? "on" : ""} aria-pressed={!recent} onClick={() => setRecent(false)}>Active</button>
          <button className={recent ? "on" : ""} aria-pressed={recent} onClick={() => setRecent(true)}>Recent ({finished.length})</button>
        </div>
        <button className="secondary" disabled={busy} onClick={() => command(data.paused ? "resume" : "pause")}>
          {data.paused ? "Resume queue" : "Pause queue"}
        </button>
      </div>
      {data.paused && <span role="status">Paused. The current swap can finish. Waiting jobs will stay in order.</span>}
      {(problem || actionError) && <span className="error" role="alert">{problem || actionError}</span>}
      {!(recent ? finished : pending).length && <small>{recent ? "No finished swaps yet." : "No active swaps. Add a job from Simple motion transfer."}</small>}
      <div className="queue-list">
        {(recent ? finished : pending).map(job => (
          <article key={job.id}>
            <div className="queue-source">
              <strong title={job.name}>{job.name}</strong>
              {job.photo && <small title={job.photo}>{job.photo}</small>}
              <small>{job.short_side && `${job.short_side}px · `}{job.start ? `from ${job.start}s · ` : ""}{job.seconds ? `${job.seconds}s · ` : ""}{job.id}</small>
            </div>
            <Timing job={job} now={now} />
            <div className="queue-actions">
              {job.status === "done" && <>
                <button className="secondary" onClick={() => onOpen(job.id, job.created)}>View</button>
                <a href={`/api/jobs/${job.id}/outputs/0?download`} download>Download</a>
              </>}
              {(job.position ?? 0) > 1 && <button disabled={busy} onClick={() => command("first", job.id)}>Move to front</button>}
              {job.can_cancel && <button disabled={busy} onClick={() => command("cancel", job.id)}>Cancel</button>}
              {job.can_retry && <button disabled={busy} onClick={() => command("retry", job.id)}>Retry</button>}
            </div>
          </article>
        ))}
      </div>
    </section>
  );
}
