import { DeploymentRoutingStatus, DeploymentSecurityNotice } from "@/components/deployment/deployment-routing-status";
import { DeploymentTargetForm } from "@/components/deployment/deployment-target-form";
import { ManifestApproval } from "@/components/deployment/manifest-approval";
import { ReadyWorkflowList } from "@/components/deployment/ready-workflow-list";
import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { useDeploymentConfiguration } from "@/hooks/use-deployment-configuration";
import { useDeploymentDispatch } from "@/hooks/use-deployment-dispatch";
import { useDeploymentWorkflows } from "@/hooks/use-deployment-workflows";
import { useFabricFit } from "@/hooks/use-fabric-fit";
import { buildPreviewRequirements, providerDisplayName } from "@/lib/deployment-targets";
import { PageFrame } from "@/pages/portfolio.page";

export function DeploymentPage({
  preselectedWorkflowPath,
}: {
  preselectedWorkflowPath?: string;
}) {
  const { activeRunId, runs, refreshRuns } = useAssessmentRunContext();
  const selectedRun = activeRunId
    ? runs.find((run) => run.runId === activeRunId)
    : runs[0];
  const readyWorkflows = useDeploymentWorkflows(preselectedWorkflowPath);
  const { configuration, configurationError } = useDeploymentConfiguration();
  const deployment = useDeploymentDispatch({
    workflowOptions: readyWorkflows.workflowOptions,
    preselectedWorkflowPath,
  });
  const fabricFit = useFabricFit({
    inputPath: selectedRun?.inputPath,
    refreshRuns,
    setFeedback: deployment.setFeedback,
  });

  const { provider } = deployment;
  const providerConfigured =
    provider === "github"
      ? configuration?.githubConfigured
      : configuration?.gitlabConfigured;
  const fitConfirmed = Boolean(
    selectedRun && selectedRun.routingBasis !== "static_mapping",
  );
  const previewRequirements = buildPreviewRequirements({
    provider,
    configuration,
    fitConfirmed,
    selectedCount: deployment.validSelected.size,
    repositoryUrl: deployment.repositoryUrl,
  });

  return (
    <PageFrame
      title="CI/CD dispatch"
      subtitle="Dispatch existing generated-fabric-workflows definitions through approved GitHub Actions or GitLab CI controls."
    >
      <DeploymentSecurityNotice />
      <DeploymentRoutingStatus
        fitConfirmed={fitConfirmed}
        fitStatus={fabricFit.fitStatus}
        isStartingFit={fabricFit.isStartingFit}
        isFitRunning={fabricFit.isFitRunning}
        onConfirmFit={() => void fabricFit.confirmFabricFit()}
      />

      <div className="grid gap-(--grid-gap) xl:grid-cols-5">
        <DeploymentTargetForm
          provider={provider}
          configuration={configuration}
          configurationError={configurationError}
          providerConfigured={providerConfigured}
          repositoryUrl={deployment.repositoryUrl}
          gitRef={deployment.gitRef}
          conflictBehavior={deployment.conflictBehavior}
          onProviderChange={deployment.setProvider}
          onRepositoryUrlChange={deployment.setRepositoryUrl}
          onGitRefChange={deployment.setGitRef}
          onConflictBehaviorChange={deployment.setConflictBehavior}
        />
        <ReadyWorkflowList
          workflowOptions={readyWorkflows.workflowOptions}
          validSelected={deployment.validSelected}
          targetOverrides={deployment.targetOverrides}
          error={readyWorkflows.error}
          isLoading={readyWorkflows.isLoading || !readyWorkflows.hasData}
          onToggleWorkflow={deployment.toggleWorkflow}
          onTargetChange={deployment.setTargetOverride}
        />
      </div>

      <ManifestApproval
        requirements={previewRequirements}
        isPreviewing={deployment.isPreviewing}
        onPreview={() => void deployment.previewManifest()}
        preview={deployment.preview}
        confirmed={deployment.confirmed}
        onConfirmedChange={deployment.setConfirmed}
        providerName={providerDisplayName(provider)}
        isDispatching={deployment.isDispatching}
        onDispatch={() => void deployment.dispatch()}
        message={deployment.feedback || readyWorkflows.preselectionNotice}
        result={deployment.result}
      />
    </PageFrame>
  );
}
