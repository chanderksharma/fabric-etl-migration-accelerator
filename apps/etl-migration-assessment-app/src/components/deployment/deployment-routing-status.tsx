import { RefreshCw, ShieldCheck } from "lucide-react";

export function DeploymentSecurityNotice() {
  return (
    <div className="flex items-start gap-3 rounded-xl border border-brand bg-card p-4">
      <ShieldCheck className="icon-size-300 shrink-0 text-brand-foreground" aria-hidden="true" />
      <div>
        <p className="font-semibold">Dispatch-only security boundary</p>
        <p className="mt-1 text-200 text-muted-foreground">
          The app validates an existing CI definition and sends one dispatch per confirmed workflow. It never accepts provider tokens in the browser or calls Fabric item deployment APIs directly.
        </p>
      </div>
    </div>
  );
}

export function DeploymentRoutingStatus({
  fitConfirmed,
  fitStatus,
  isStartingFit,
  isFitRunning,
  onConfirmFit,
}: {
  fitConfirmed: boolean;
  fitStatus: string;
  isStartingFit: boolean;
  isFitRunning: boolean;
  onConfirmFit: () => void;
}) {
  return (
    <div className="rounded-xl border bg-card p-5" role="note">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <strong>
            Routing basis: {fitConfirmed
              ? "compiler-confirmed Fabric fit"
              : "static mapping"}.
          </strong>
          <p className="mt-1 text-200 text-muted-foreground">
            {fitConfirmed
              ? "This run can proceed to manifest validation. Generated artifacts must already exist in the selected repository and ref."
              : "Confirm Fabric fit before dispatch. This runs the compilers in a separate notebook job and stores a new confirmed run; it does not generate repository artifacts."}
          </p>
          {fitStatus && (
            <p className="mt-2 text-200">
              Fabric fit status: <strong>{fitStatus}</strong>
            </p>
          )}
        </div>
        {!fitConfirmed && (
          <button
            className="inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-2 text-300 font-semibold text-on-brand disabled:cursor-not-allowed disabled:opacity-50"
            type="button"
            disabled={isStartingFit || isFitRunning}
            onClick={onConfirmFit}
          >
            {isStartingFit || isFitRunning
              ? <RefreshCw className="icon-size-200 animate-spin" />
              : <ShieldCheck className="icon-size-200" />}
            Confirm Fabric fit
          </button>
        )}
      </div>
    </div>
  );
}
