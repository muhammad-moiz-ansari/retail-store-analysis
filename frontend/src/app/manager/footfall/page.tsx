"use client";

import { FormEvent, useState } from "react";
import { RetroButton, RetroInput } from "@/components/ui";
import { ManagerPage, ManagerHeader, ManagerPanel, ManagerTable } from "@/components/ui/ManagerLayout";
import { runBackendJob } from "@/lib/backend-job";

type Crossing = { time: number; track_id: number; direction: "in" | "out" };
type Result = { video: string; line: number; in_direction: string; in: number; out: number; crossings: Crossing[] };

const defaults = { video: "dummydataset/Copy of IMG_8890_part2_sq640.MOV", line: "0.6", direction: "right" };

export default function FootfallPage() {
  const [form, setForm] = useState(defaults);
  const [logs, setLogs] = useState("");
  const [result, setResult] = useState<Result | null>(null);
  const [runId, setRunId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [previewKey, setPreviewKey] = useState(0);

  const line = Number(form.line);
  const lineValid = Number.isFinite(line) && line >= 0.05 && line <= 0.95;
  const preview = `/api/backend/footfall/frame?video=${encodeURIComponent(form.video)}&line=${lineValid ? line : 0.5}`;

  async function run(event: FormEvent) {
    event.preventDefault();
    setBusy(true); setError(""); setLogs(""); setResult(null); setRunId("");
    try {
      const job = await runBackendJob<Result>("footfall/runs", "jobs",
        { video: form.video, line, in_direction: form.direction },
        (update) => setLogs(update.logs.join("\n")));
      setResult(job.result);
      setRunId(job.id);
    } catch (caught) { setError(caught instanceof Error ? caught.message : "Footfall run failed."); }
    finally { setBusy(false); }
  }

  const crossings = result?.crossings ?? [];
  return <ManagerPage>
    <ManagerHeader title="Footfall"><p>Count people crossing a line in a recording. Place the line, say which side is &quot;in&quot;, and the directional counter runs on the tracked people. The clip shows a live IN / OUT counter.</p></ManagerHeader>
    <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
      <ManagerPanel title="Configuration">
        <form onSubmit={run} className="space-y-4">
          <RetroInput label="Video (inside the project)" value={form.video} onChange={(event) => setForm({ ...form, video: event.target.value })} disabled={busy} />
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <RetroInput label="Line position (0.05 to 0.95 of the frame width)" value={form.line} onChange={(event) => setForm({ ...form, line: event.target.value })} disabled={busy} />
            <label className="flex flex-col gap-1 text-sm font-medium text-text">
              &quot;In&quot; is
              <select value={form.direction} onChange={(event) => setForm({ ...form, direction: event.target.value })} disabled={busy} className="border border-border-soft bg-surface px-3 py-2 text-sm text-text">
                <option value="right">moving right</option>
                <option value="left">moving left</option>
              </select>
            </label>
          </div>
          {!lineValid && <p role="alert" className="text-sm text-danger">The line must be a number from 0.05 to 0.95.</p>}
          <div className="flex flex-wrap gap-3">
            <RetroButton type="submit" disabled={busy || !lineValid}>{busy ? "Counting..." : "Count Footfall"}</RetroButton>
            <RetroButton type="button" variant="secondary" disabled={busy} onClick={() => setPreviewKey((key) => key + 1)}>Preview line</RetroButton>
          </div>
          <p className="text-xs text-text-muted">The line is placed by hand and the counter has not been validated on a labelled entrance clip, so treat counts as an illustration of the method, not store footfall.</p>
        </form>
      </ManagerPanel>
      <ManagerPanel title="Run Summary">
        <div className="grid grid-cols-3 gap-2 text-center">
          {([["in", result?.in], ["out", result?.out], ["net", result ? result.in - result.out : undefined]] as const).map(([label, value]) => <div key={label} className="rounded-lg bg-surface-alt p-3"><p className="font-heading text-3xl font-bold tabular-nums text-text">{value === undefined ? "-" : label === "net" ? (value > 0 ? `+${value}` : value) : value}</p><p className="text-xs text-text-muted">{label}</p></div>)}
        </div>
        {error && <p role="alert" className="mt-4 rounded-lg border border-danger bg-surface-alt p-3 text-sm text-danger">{error}</p>}
      </ManagerPanel>
    </div>
    {previewKey > 0 && !runId && <ManagerPanel title="Line Preview">
      {/* eslint-disable-next-line @next/next/no-img-element -- backend-rendered still, not a static asset */}
      <img key={previewKey} src={preview} alt="First frame of the video with the counting line" className="mx-auto block max-h-[60vh] w-auto max-w-full border border-border-soft" />
    </ManagerPanel>}
    {busy && <p className="text-sm text-text-muted">Tracking people, then rendering the clip. This takes about as long as the video.</p>}
    {runId && <ManagerPanel title="Footfall Clip">
      <video controls preload="metadata" src={`/api/backend/footfall/runs/${runId}/video`} className="mx-auto block max-h-[70vh] w-full max-w-2xl border border-border-soft bg-black" />
    </ManagerPanel>}
    <ManagerPanel title="Crossings">
      {crossings.length === 0 ? <p className="text-sm text-text-muted">{result ? "No crossings counted in this recording." : "Run a count to list crossings."}</p> : <ManagerTable label="Crossings">
        <table className="w-full text-left text-xs">
          <thead><tr className="border-b border-border-soft font-mono uppercase tracking-wider text-text-muted">
            <th scope="col" className="p-2">Time</th><th scope="col" className="p-2">Track</th><th scope="col" className="p-2">Direction</th>
          </tr></thead>
          <tbody>{crossings.map((item) => <tr key={`${item.time}-${item.track_id}`} className="border-b border-border-soft/50">
            <td className="p-2 font-mono">{item.time.toFixed(1)}s</td><td className="p-2 font-mono text-accent">#{item.track_id}</td>
            <td className="p-2 font-semibold uppercase text-text">{item.direction}</td>
          </tr>)}</tbody>
        </table>
      </ManagerTable>}
    </ManagerPanel>
    <ManagerPanel title="Processing Log"><pre className="max-h-56 overflow-auto whitespace-pre-wrap font-mono text-xs text-text-muted">{logs || "No run yet."}</pre></ManagerPanel>
  </ManagerPage>;
}
