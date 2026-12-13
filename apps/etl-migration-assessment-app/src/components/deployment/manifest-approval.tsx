import { CheckCircle2, ExternalLink, LoaderCircle, Rocket, ShieldCheck, XCircle } from "lucide-react";

import type {
  DeploymentPreview,
  DeploymentResult,
  PreviewRequirement,
} from "@/lib/deployment-targets";
import { isHttpsUrl } from "@/lib/deployment-validation";

export function ManifestApproval({
  requirements,
  isPreviewing,
  onPreview,
  preview,
  confirmed,
  onConfirmedChange,
  providerName,
  isDispatching,
  onDispatch,
  message,
  result,
}: {
  requirements: PreviewRequirement[];
  isPreviewing: boolean;
  onPreview: () => void;
  preview: DeploymentPreview | undefined;
  confirmed: boolean;
  onConfirmedChange: (value: boolean) => void;
  providerName: string;
  isDispatching: boolean;
  onDispatch: () => void;
  message: string;
  result: DeploymentResult | undefined;
}) {
  const previewReady = requirements.every((requirement) => requirement.ready);
  return (
    <section className="rounded-xl border bg-card p-6 shadow-container-2">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="font-visual-title text-visual-title font-semibold">Manifest approval</h2>
          <p className="mt-1 text-200 text-muted-foreground">Preview validates the provider, repository allow-list, CI definition, ref, and artifact paths without dispatching.</p>
        </div>
        <button
          className="inline-flex items-center gap-2 rounded-lg border bg-background px-4 py-2 text-300 font-semibold hover:bg-hover focus:outline-none focus:ring-2 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
          type="button"
          disabled={!previewReady || isPreviewing}
          onClick={onPreview}
        >
          {isPreviewing ? <LoaderCircle className="icon-size-200 animate-spin" /> : <ShieldCheck className="icon-size-200" />}
          Preview manifest
        </button>
      </div>

      <div className="mt-5 grid gap-2 md:grid-cols-2" aria-label="Manifest prerequisites">
        {requirements.map((requirement) => (
          <div
            className={`flex items-start gap-2 rounded-lg border p-3 text-200 ${
              requirement.ready ? "text-success" : "text-muted-foreground"
            }`}
            key={requirement.label}
          >
            {requirement.ready
              ? <CheckCircle2 className="icon-size-200 shrink-0" />
              : <XCircle className="icon-size-200 shrink-0" />}
            <span>
              <strong>{requirement.label}</strong>
              {!requirement.ready && <span className="block">{requirement.action}</span>}
            </span>
          </div>
        ))}
      </div>

      {preview && (
        <ManifestPreview preview={preview} confirmed={confirmed} onConfirmedChange={onConfirmedChange} />
      )}

      <div className="mt-5 flex flex-wrap items-center gap-3 rounded-lg border p-4">
        <button
          className="inline-flex items-center gap-2 rounded-lg bg-brand px-4 py-3 text-300 font-semibold text-on-brand focus:outline-none focus:ring-2 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
          type="button"
          disabled={!preview || !confirmed || isDispatching}
          onClick={onDispatch}
        >
          {isDispatching
            ? <LoaderCircle className="icon-size-200 animate-spin" />
            : <Rocket className="icon-size-200" />}
          Trigger {providerName}
        </button>
        <p className="text-200 text-muted-foreground">
          {!preview
            ? "Available after all prerequisites pass and Preview manifest succeeds."
            : !confirmed
              ? "Review the manifest and select the confirmation checkbox."
              : `Ready to trigger ${providerName}.`}
        </p>
      </div>

      {message && <p className="mt-4 text-200" role="status">{message}</p>}
      {result && <DispatchResults result={result} />}
    </section>
  );
}

function ManifestPreview({
  preview,
  confirmed,
  onConfirmedChange,
}: {
  preview: DeploymentPreview;
  confirmed: boolean;
  onConfirmedChange: (value: boolean) => void;
}) {
  return (
    <div className="mt-6 space-y-4">
      <dl className="grid gap-3 rounded-lg bg-muted p-4 sm:grid-cols-2 lg:grid-cols-4">
        <div><dt className="text-100 uppercase text-muted-foreground">Provider</dt><dd className="font-semibold">{preview.manifest.provider}</dd></div>
        <div><dt className="text-100 uppercase text-muted-foreground">Repository</dt><dd className="break-all font-semibold">{preview.manifest.repository}</dd></div>
        <div><dt className="text-100 uppercase text-muted-foreground">Ref</dt><dd className="font-semibold">{preview.manifest.ref}</dd></div>
        <div><dt className="text-100 uppercase text-muted-foreground">Expires</dt><dd className="font-semibold">{new Date(preview.manifest.expiresAt).toLocaleTimeString()}</dd></div>
      </dl>
      <div className="overflow-x-auto">
        <table className="w-full border-separate border-spacing-0 text-left text-200">
          <thead><tr><th className="border-b p-3">Workflow</th><th className="border-b p-3">Artifact path</th><th className="border-b p-3">Target</th></tr></thead>
          <tbody>
            {preview.manifest.selections.map((selection) => (
              <tr key={selection.workflowPath}>
                <td className="border-b p-3">{selection.workflowPath}</td>
                <td className="border-b p-3 font-monospace">{selection.artifactPath}</td>
                <td className="border-b p-3">{selection.target}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <label className="flex items-start gap-3 rounded-lg border border-brand p-4">
        <input className="mt-1" type="checkbox" checked={confirmed} onChange={(event) => onConfirmedChange(event.target.checked)} />
        <span>I reviewed the provider, ref, conflict behavior, workflow selections, artifact paths, and targets above.</span>
      </label>
    </div>
  );
}

function DispatchResults({ result }: { result: DeploymentResult }) {
  return (
    <ul className="mt-5 space-y-2">
      {result.results.map((item) => (
        <li key={item.workflowPath} className="flex items-start gap-3 rounded-lg border p-3">
          {item.status === "dispatched" ? (
            <CheckCircle2 className="icon-size-200 shrink-0 text-success" />
          ) : (
            <XCircle className="icon-size-200 shrink-0 text-destructive" />
          )}
          <div className="min-w-0 flex-1">
            <p className="font-semibold">{item.workflowPath}</p>
            <p className="text-200 text-muted-foreground">{item.status === "dispatched" ? `Dispatch ${item.deploymentId}` : item.error}</p>
          </div>
          {isHttpsUrl(item.runUrl) && (
            <a className="inline-flex items-center gap-1 text-brand-foreground underline" href={item.runUrl} target="_blank" rel="noreferrer">
              Open <ExternalLink className="icon-size-100" />
            </a>
          )}
        </li>
      ))}
    </ul>
  );
}
