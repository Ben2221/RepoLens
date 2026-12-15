import { messageFor } from "../api/client";
import type { Job } from "../api/queries";
import { plural } from "../lib/code";

const STAGES = [
  ["resolving", "Finding the latest commit"],
  ["downloading", "Downloading"],
  ["processing", "Reading files"],
  ["parsing", "Parsing code"],
  ["chunking", "Splitting into passages"],
  ["embedding", "Building the search index"],
  ["linking", "Linking calls to definitions"],
  ["finalizing", "Finishing"],
] as const;

export function JobStatus({ job }: { job: Job }) {
  if (job.status === "failed") {
    return (
      <p className="text-danger text-sm">
        Indexing failed. {messageFor(job.error_code ?? "unknown", job.error_detail)}
      </p>
    );
  }
  if (job.status === "succeeded") return null;

  const step = STAGES.findIndex(([stage]) => stage === job.stage);
  const label = STAGES[step]?.[1] ?? "Waiting to start";
  return (
    <div className="text-sm" role="status">
      <div
        className="bg-raised h-1.5 overflow-hidden rounded-full"
        role="progressbar"
        aria-label="Indexing"
        aria-valuemin={0}
        aria-valuemax={STAGES.length}
        aria-valuenow={step + 1}
      >
        <div
          className="bg-ink h-full"
          style={{ width: `${((step + 1) / STAGES.length) * 100}%` }}
        />
      </div>
      <p className="text-muted mt-1.5">
        {label}
        {job.files_processed > 0 && `, ${plural(job.files_processed, "file")} read`}
        {job.status === "queued" && job.error_code && `. Will retry: ${messageFor(job.error_code)}`}
      </p>
    </div>
  );
}
