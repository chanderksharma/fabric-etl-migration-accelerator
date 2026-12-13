import { CheckCircle2, LoaderCircle, Play, RefreshCw, XCircle } from "lucide-react";

export function AssessmentRunPanel({
  canStart,
  isStarting,
  isActive,
  isCancelling,
  jobInstanceId,
  jobStatus,
  onStart,
  onCancel,
  onOpenPortfolio,
}: {
  canStart: boolean;
  isStarting: boolean;
  isActive: boolean;
  isCancelling: boolean;
  jobInstanceId: string;
  jobStatus: string;
  onStart: () => void;
  onCancel: () => void;
  onOpenPortfolio?: () => void;
}) {
  return (
    <section className="rounded-xl border bg-card p-6 shadow-container-2 xl:col-span-2">
      <h2 className="font-visual-title text-visual-title font-semibold">Assessment run</h2>
      <p className="mt-1 text-300 text-muted-foreground">
        The notebook validates fingerprints, assesses the staged folder, and persists a new latest-completed run.
      </p>
      <button
        className="mt-6 inline-flex w-full items-center justify-center gap-2 rounded-lg bg-brand px-4 py-3 text-300 font-semibold text-on-brand focus:outline-none focus:ring-2 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
        type="button"
        disabled={!canStart || isStarting || isActive}
        onClick={onStart}
      >
        {isStarting ? <LoaderCircle className="icon-size-200 animate-spin" /> : <Play className="icon-size-200" />}
        Run assessment
      </button>
      {isActive && (
        <button
          className="mt-3 inline-flex w-full items-center justify-center gap-2 rounded-lg border px-4 py-3 text-300 font-semibold hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50"
          type="button"
          disabled={isCancelling}
          onClick={onCancel}
        >
          {isCancelling ? <LoaderCircle className="icon-size-200 animate-spin" /> : <XCircle className="icon-size-200" />}
          Cancel assessment
        </button>
      )}
      <div className="mt-6 rounded-lg bg-muted p-4">
        <p className="text-200 text-muted-foreground">Status</p>
        <div className="mt-2 flex items-center gap-2 font-semibold">
          {jobStatus === "Completed" ? (
            <CheckCircle2 className="icon-size-200 text-success" />
          ) : jobStatus === "Failed" || jobStatus === "Cancelled" ? (
            <XCircle className="icon-size-200 text-destructive" />
          ) : jobStatus ? (
            <RefreshCw className="icon-size-200 animate-spin text-brand-foreground" />
          ) : null}
          <span>{jobStatus || "Waiting for staged files"}</span>
        </div>
        {jobInstanceId && <p className="mt-2 break-all font-monospace text-100 text-muted-foreground">{jobInstanceId}</p>}
        {jobStatus === "Completed" && onOpenPortfolio && (
          <button
            type="button"
            className="mt-4 inline-flex w-full items-center justify-center rounded-lg border bg-background px-4 py-2 text-200 font-semibold hover:bg-hover"
            onClick={onOpenPortfolio}
          >
            View Portfolio →
          </button>
        )}
      </div>
    </section>
  );
}
