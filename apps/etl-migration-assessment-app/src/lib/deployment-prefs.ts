import type { ConflictBehavior, DeploymentProvider } from "@/lib/deployment-targets";

export interface DeployPrefs {
  provider?: DeploymentProvider;
  githubRepositoryUrl?: string;
  gitlabProjectUrl?: string;
  gitRef?: string;
  conflictBehavior?: ConflictBehavior;
}

const DEPLOY_PREFS_KEY = "etl-fabric-deploy-prefs";

export function readDeployPrefs(): DeployPrefs {
  try {
    const raw = sessionStorage.getItem(DEPLOY_PREFS_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    return typeof parsed === "object" && parsed !== null ? (parsed as DeployPrefs) : {};
  } catch {
    return {};
  }
}

export function writeDeployPrefs(prefs: DeployPrefs): void {
  try {
    sessionStorage.setItem(DEPLOY_PREFS_KEY, JSON.stringify(prefs));
  } catch {
    // ignore storage errors
  }
}
