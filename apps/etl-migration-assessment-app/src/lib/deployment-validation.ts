import type { DeploymentProvider } from "@/lib/deployment-targets";

/** Only render server-provided run links that use HTTPS (blocks `javascript:` and similar). */
export function isHttpsUrl(value: string | undefined): value is string {
  if (!value) return false;
  try {
    return new URL(value).protocol === "https:";
  } catch {
    return false;
  }
}

export function isValidGitHubRepositoryUrl(value: string): boolean {
  try {
    const url = new URL(value);
    const parts = url.pathname.replace(/\.git$/i, "").split("/").filter(Boolean);
    return (
      url.protocol === "https:" &&
      url.hostname.toLowerCase() === "github.com" &&
      parts.length === 2 &&
      parts.every((part) => /^[A-Za-z0-9_.-]+$/.test(part))
    );
  } catch {
    return false;
  }
}

export function isValidGitLabProjectUrl(value: string): boolean {
  try {
    const url = new URL(value);
    const parts = url.pathname.replace(/\/$/, "").replace(/\.git$/i, "").split("/").filter(Boolean);
    return (
      url.protocol === "https:" &&
      !url.username &&
      !url.password &&
      !url.search &&
      !url.hash &&
      parts.length >= 2 &&
      parts.every((part) => part !== "-" && /^[A-Za-z0-9_.-]+$/.test(part))
    );
  } catch {
    return false;
  }
}

export function isValidGitRef(value: string): boolean {
  return !value || (/^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/.test(value) && !value.includes(".."));
}

/** Returns a user-facing validation message, or an empty string when the CI/CD target is acceptable. */
export function validateDeploymentTarget(
  provider: DeploymentProvider,
  repositoryUrl: string,
  gitRef: string,
): string {
  if (provider === "github" && !isValidGitHubRepositoryUrl(repositoryUrl)) {
    return "Use an HTTPS GitHub repository URL such as https://github.com/owner/repository.";
  }
  if (provider === "gitlab" && !isValidGitLabProjectUrl(repositoryUrl)) {
    return "Use an HTTPS GitLab project URL such as https://gitlab.com/group/project.";
  }
  if (!isValidGitRef(gitRef)) {
    return "Git ref contains unsupported characters.";
  }
  return "";
}
