import { LoaderCircle } from "lucide-react";

import {
  allowedTargetsFor,
  maxSelectedWorkflows,
  resolveDeploymentTarget,
  targetDisplayLabel,
  type DeploymentTarget,
  type WorkflowOption,
} from "@/lib/deployment-targets";
import { implementationRoute } from "@/lib/implementation-route";

export function ReadyWorkflowList({
  workflowOptions,
  validSelected,
  targetOverrides,
  error,
  isLoading,
  onToggleWorkflow,
  onTargetChange,
}: {
  workflowOptions: WorkflowOption[];
  validSelected: ReadonlySet<string>;
  targetOverrides: Record<string, DeploymentTarget>;
  error: Error | undefined;
  isLoading: boolean;
  onToggleWorkflow: (workflowPath: string) => void;
  onTargetChange: (workflowPath: string, target: DeploymentTarget) => void;
}) {
  return (
    <section className="rounded-xl border bg-card p-6 shadow-container-2 xl:col-span-3">
      <div className="flex items-center justify-between gap-4">
        <div>
          <h2 className="font-visual-title text-visual-title font-semibold">Ready workflows</h2>
          <p className="mt-1 text-200 text-muted-foreground">Select up to ten compiler-confirmed workflows whose generated artifacts already exist in the repository.</p>
        </div>
        <span className="rounded-full bg-muted px-3 py-1 text-200 font-semibold">{validSelected.size} selected</span>
      </div>
      {error ? (
        <p role="alert" className="mt-5 text-destructive">{error.message}</p>
      ) : isLoading ? (
        <div className="mt-5 flex items-center gap-2 text-muted-foreground">
          <LoaderCircle className="icon-size-200 animate-spin" />
          Loading ready workflows
        </div>
      ) : (
        <div className="mt-5 max-h-96 space-y-2 overflow-auto pr-2">
          {workflowOptions.map((workflow) => (
            <ReadyWorkflowItem
              key={workflow.workflowPath}
              workflow={workflow}
              isSelected={validSelected.has(workflow.workflowPath)}
              selectionFull={validSelected.size >= maxSelectedWorkflows}
              requestedTarget={targetOverrides[workflow.workflowPath]}
              onToggle={() => onToggleWorkflow(workflow.workflowPath)}
              onTargetChange={(target) => onTargetChange(workflow.workflowPath, target)}
            />
          ))}
        </div>
      )}
    </section>
  );
}

function ReadyWorkflowItem({
  workflow,
  isSelected,
  selectionFull,
  requestedTarget,
  onToggle,
  onTargetChange,
}: {
  workflow: WorkflowOption;
  isSelected: boolean;
  selectionFull: boolean;
  requestedTarget: DeploymentTarget | undefined;
  onToggle: () => void;
  onTargetChange: (target: DeploymentTarget) => void;
}) {
  const allowedTargets = allowedTargetsFor(workflow);
  const selectedTarget = resolveDeploymentTarget(workflow, requestedTarget);
  return (
    <div className="rounded-lg border p-3 hover:bg-hover">
      <label className="flex cursor-pointer items-start gap-3">
        <input
          className="mt-1"
          type="checkbox"
          checked={isSelected}
          disabled={!isSelected && selectionFull}
          onChange={onToggle}
        />
        <span className="min-w-0 flex-1">
          <span className="block truncate font-semibold">{workflow.workflowPath}</span>
          <span className="mt-1 block text-200 text-muted-foreground">
            {implementationRoute(workflow.recommendedTarget)} · {workflow.migrationWave} · complexity {workflow.complexityScore}
          </span>
        </span>
      </label>
      {isSelected && allowedTargets.length > 0 && (
        <div className="mt-2 flex flex-wrap items-center gap-2 pl-7 text-200">
          <span className="text-muted-foreground">Deployment target:</span>
          {allowedTargets.length === 1 ? (
            <span className="rounded-full bg-muted px-2.5 py-0.5 font-semibold">
              {targetDisplayLabel(allowedTargets[0], workflow.targetComponents)}
            </span>
          ) : (
            <select
              aria-label={`Deployment target for ${workflow.workflowPath}`}
              className="rounded border bg-background px-2 py-1 text-200 font-semibold"
              value={selectedTarget}
              onChange={(event) => onTargetChange(event.target.value as DeploymentTarget)}
            >
              {allowedTargets.map((option) => (
                <option key={option} value={option}>
                  {targetDisplayLabel(option, workflow.targetComponents)}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
    </div>
  );
}
