export type DeploymentProvider = "github" | "gitlab";
export type ConflictBehavior = "Fail" | "Skip" | "Update";
export type DeploymentTarget = "notebook" | "dataflow" | "pipeline" | "bundle";

export interface DeploymentSelectionInput {
  workflowPath: string;
  sourcePlatform: string;
  nativeId: string;
  recommendedTarget: string;
  target?: DeploymentTarget;
}

export interface DeploymentSelection {
  workflowPath: string;
  artifactPath: string;
  target: DeploymentTarget;
}

export interface DeploymentManifest {
  version: 3;
  /** Single-use token ID; a dispatched confirmation cannot be replayed. */
  jti: string;
  operatorId: string;
  provider: DeploymentProvider;
  repository: string;
  ref: string;
  conflictBehavior: ConflictBehavior;
  selections: DeploymentSelection[];
  expiresAt: string;
}

export interface DeploymentPreview {
  manifest: Omit<DeploymentManifest, "operatorId" | "jti">;
  confirmationToken: string;
}

export interface DeploymentDispatchItem {
  workflowPath: string;
  artifactPath: string;
  target: DeploymentTarget;
  status: "dispatched" | "failed";
  deploymentId?: string;
  runUrl?: string;
  error?: string;
}

export interface DeploymentDispatchResult {
  provider: DeploymentProvider;
  repository: string;
  ref: string;
  results: DeploymentDispatchItem[];
}

export interface DeploymentConfiguration {
  githubConfigured: boolean;
  gitlabConfigured: boolean;
  deploymentAuthorized: boolean;
  assessmentAuthorized: boolean;
  callerId: string;
}
