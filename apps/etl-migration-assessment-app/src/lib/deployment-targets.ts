import type { AppFunctionsSchema } from "../../rayfin/functions/src/types";

export type DeploymentProvider = "github" | "gitlab";
export type ConflictBehavior = "Fail" | "Skip" | "Update";
export type DeploymentTarget = "notebook" | "dataflow" | "pipeline" | "bundle";
export type DeploymentPreview = AppFunctionsSchema["previewDeployment"]["output"];
export type DeploymentResult = AppFunctionsSchema["dispatchDeployment"]["output"];
export type DeploymentConfiguration = AppFunctionsSchema["getDeploymentConfiguration"]["output"];

export interface WorkflowOption {
  workflowKey: string;
  workflowPath: string;
  sourcePlatform: string;
  nativeId: string;
  recommendedTarget: string;
  targetComponents: string[];
  migrationWave: string;
  complexityScore: number;
}

export interface PreviewRequirement {
  ready: boolean;
  label: string;
  action: string;
}

type ComponentTarget = "dataflow" | "notebook" | "pipeline";

export const maxSelectedWorkflows = 10;

export function providerDisplayName(provider: DeploymentProvider): string {
  return provider === "github" ? "GitHub Actions" : "GitLab CI";
}

export function parseTargetComponents(raw: string): string[] {
  return raw
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
}

export function allowedTargetsFor(workflow: WorkflowOption): DeploymentTarget[] {
  const fromComponents: ComponentTarget[] = [];
  for (const component of workflow.targetComponents) {
    if (component === "Dataflow Gen2" && !fromComponents.includes("dataflow")) fromComponents.push("dataflow");
    if (component === "Fabric Notebook" && !fromComponents.includes("notebook")) fromComponents.push("notebook");
    if (component === "Fabric Pipeline" && !fromComponents.includes("pipeline")) fromComponents.push("pipeline");
  }
  if (workflow.recommendedTarget === "Mixed Fabric solution") {
    const components: ComponentTarget[] =
      fromComponents.length > 0 ? fromComponents : ["dataflow", "notebook", "pipeline"];
    return ["bundle", ...components];
  }
  if (workflow.recommendedTarget === "Dataflow Gen2") return ["dataflow"];
  if (workflow.recommendedTarget === "Fabric Notebook") return ["notebook"];
  if (workflow.recommendedTarget === "Fabric Pipeline") return ["pipeline"];
  return [];
}

/** Honors a user override only when it is one of the workflow's allowed targets. */
export function resolveDeploymentTarget(
  workflow: WorkflowOption,
  requested: DeploymentTarget | undefined,
): DeploymentTarget | undefined {
  const allowed = allowedTargetsFor(workflow);
  return requested && allowed.includes(requested) ? requested : allowed[0];
}

export function targetDisplayLabel(target: DeploymentTarget, components: string[]): string {
  if (target === "bundle") {
    const names = components.length > 0
      ? components.map((value) =>
          value === "Fabric Notebook"
            ? "Notebook"
            : value === "Fabric Pipeline"
              ? "Pipeline"
              : value,
        )
      : ["Dataflow Gen2", "Notebook", "Pipeline"];
    return names.join(" + ");
  }
  if (target === "dataflow") return "Dataflow Gen2";
  if (target === "pipeline") return "Fabric Data Pipeline";
  return "Notebook";
}

export function buildDeploymentSelections(
  workflowOptions: WorkflowOption[],
  selected: ReadonlySet<string>,
  targetOverrides: Record<string, DeploymentTarget>,
) {
  return workflowOptions
    .filter((workflow) => selected.has(workflow.workflowPath))
    .map((workflow) => {
      const target = resolveDeploymentTarget(workflow, targetOverrides[workflow.workflowPath]);
      return {
        workflowPath: workflow.workflowPath,
        sourcePlatform: workflow.sourcePlatform,
        nativeId: workflow.nativeId,
        recommendedTarget: workflow.recommendedTarget,
        ...(target ? { target } : {}),
      };
    });
}

export function buildPreviewRequirements({
  provider,
  configuration,
  fitConfirmed,
  selectedCount,
  repositoryUrl,
}: {
  provider: DeploymentProvider;
  configuration: DeploymentConfiguration | undefined;
  fitConfirmed: boolean;
  selectedCount: number;
  repositoryUrl: string;
}): PreviewRequirement[] {
  const providerConfigured =
    provider === "github" ? configuration?.githubConfigured : configuration?.gitlabConfigured;
  return [
    {
      ready: configuration?.deploymentAuthorized === true,
      label: "Deployment operator authorization",
      action: "Ask an administrator to add your caller ID to DEPLOYMENT_OPERATOR_IDS.",
    },
    {
      ready: fitConfirmed,
      label: "Compiler-confirmed Fabric fit",
      action: "Use Confirm Fabric fit above.",
    },
    {
      ready: providerConfigured === true,
      label: `${providerDisplayName(provider)} server-side secrets`,
      action: provider === "github"
        ? "Configure GITHUB_TOKEN and GITHUB_ALLOWED_REPOSITORIES."
        : "Configure GITLAB_TOKEN and GITLAB_ALLOWED_PROJECTS.",
    },
    {
      ready: selectedCount > 0,
      label: "At least one ready workflow selected",
      action: "Select a workflow in Ready workflows.",
    },
    {
      ready: Boolean(repositoryUrl.trim()),
      label: "Repository or project URL entered",
      action: "Enter the approved repository URL under CI/CD target.",
    },
  ];
}
