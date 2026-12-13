import type {
  ConflictBehavior,
  DeploymentConfiguration,
  DeploymentProvider,
} from "@/lib/deployment-targets";

const fieldClass =
  "w-full rounded-lg border bg-background p-3 text-300 focus:outline-none focus:ring-2 focus:ring-ring";

export function DeploymentTargetForm({
  provider,
  configuration,
  configurationError,
  providerConfigured,
  repositoryUrl,
  gitRef,
  conflictBehavior,
  onProviderChange,
  onRepositoryUrlChange,
  onGitRefChange,
  onConflictBehaviorChange,
}: {
  provider: DeploymentProvider;
  configuration: DeploymentConfiguration | undefined;
  configurationError: string;
  providerConfigured: boolean | undefined;
  repositoryUrl: string;
  gitRef: string;
  conflictBehavior: ConflictBehavior;
  onProviderChange: (value: DeploymentProvider) => void;
  onRepositoryUrlChange: (value: string) => void;
  onGitRefChange: (value: string) => void;
  onConflictBehaviorChange: (value: ConflictBehavior) => void;
}) {
  return (
    <section className="space-y-5 rounded-xl border bg-card p-6 shadow-container-2 xl:col-span-2">
      <h2 className="font-visual-title text-visual-title font-semibold">CI/CD target</h2>
      <label className="block text-200 font-semibold" htmlFor="deployment-provider">
        CI/CD provider
      </label>
      <select
        id="deployment-provider"
        className={fieldClass}
        value={provider}
        onChange={(event) => onProviderChange(event.target.value as DeploymentProvider)}
      >
        <option value="github">GitHub Actions</option>
        <option value="gitlab">GitLab CI</option>
      </select>

      {configurationError && (
        <p role="alert" className="rounded-lg border border-destructive p-3 text-200 text-destructive">
          Deployment configuration could not be checked: {configurationError}
        </p>
      )}
      {configuration && !configuration.deploymentAuthorized && (
        <p role="alert" className="rounded-lg border border-destructive p-3 text-200 text-destructive">
          Deployment access is not granted for caller <code>{configuration.callerId}</code>.
          Ask an administrator to add this ID to DEPLOYMENT_OPERATOR_IDS.
        </p>
      )}
      {configuration && !providerConfigured && (
        <p role="status" className="rounded-lg border border-brand p-3 text-200 text-muted-foreground">
          {provider === "github"
            ? "Configure GITHUB_TOKEN and GITHUB_ALLOWED_REPOSITORIES as Fabric App secrets before previewing."
            : "Configure GITLAB_TOKEN and GITLAB_ALLOWED_PROJECTS as Fabric App secrets before previewing."}
        </p>
      )}

      <label className="block text-200 font-semibold" htmlFor="repository-url">
        {provider === "github" ? "GitHub repository URL" : "GitLab project URL"}
      </label>
      <input
        id="repository-url"
        className={fieldClass}
        type="url"
        placeholder={provider === "github" ? "https://github.com/owner/repository" : "https://gitlab.com/group/project"}
        value={repositoryUrl}
        onChange={(event) => onRepositoryUrlChange(event.target.value)}
      />

      <label className="block text-200 font-semibold" htmlFor="git-ref">
        Git ref
      </label>
      <input
        id="git-ref"
        className={fieldClass}
        placeholder="Repository default branch"
        value={gitRef}
        onChange={(event) => onGitRefChange(event.target.value)}
      />

      <label className="block text-200 font-semibold" htmlFor="conflict-behavior">
        Existing item behavior
      </label>
      <select
        id="conflict-behavior"
        className={fieldClass}
        value={conflictBehavior}
        onChange={(event) => onConflictBehaviorChange(event.target.value as ConflictBehavior)}
      >
        <option value="Fail">Fail</option>
        <option value="Skip">Skip</option>
        <option value="Update">Update</option>
      </select>
    </section>
  );
}
