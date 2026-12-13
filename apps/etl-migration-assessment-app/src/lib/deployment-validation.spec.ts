import { describe, expect, it } from "vitest";

import { isHttpsUrl, isValidGitRef, validateDeploymentTarget } from "@/lib/deployment-validation";

describe("deployment validation", () => {
  it("accepts only HTTPS run links", () => {
    expect(isHttpsUrl("https://github.com/owner/repository/actions")).toBe(true);
    expect(isHttpsUrl("javascript:alert(1)")).toBe(false);
    expect(isHttpsUrl("http://example.com")).toBe(false);
    expect(isHttpsUrl(undefined)).toBe(false);
  });

  it("validates GitHub repository URLs", () => {
    expect(validateDeploymentTarget("github", "https://github.com/owner/repository.git", "")).toBe("");
    expect(validateDeploymentTarget("github", "https://github.com/owner", "")).toMatch(/HTTPS GitHub repository URL/);
    expect(validateDeploymentTarget("github", "https://gitlab.com/owner/repository", "")).toMatch(/HTTPS GitHub repository URL/);
  });

  it("validates GitLab project URLs including nested groups", () => {
    expect(validateDeploymentTarget("gitlab", "https://gitlab.example.com/group/sub/project", "")).toBe("");
    expect(validateDeploymentTarget("gitlab", "https://gitlab.com/group/project?x=1", "")).toMatch(/HTTPS GitLab project URL/);
    expect(validateDeploymentTarget("gitlab", "https://user:pw@gitlab.com/group/project", "")).toMatch(/HTTPS GitLab project URL/);
    expect(validateDeploymentTarget("gitlab", "https://gitlab.com/group/-/project", "")).toMatch(/HTTPS GitLab project URL/);
  });

  it("rejects unsafe git refs", () => {
    expect(isValidGitRef("")).toBe(true);
    expect(isValidGitRef("release/2026.12")).toBe(true);
    expect(isValidGitRef("main..evil")).toBe(false);
    expect(isValidGitRef("-main")).toBe(false);
    expect(validateDeploymentTarget("github", "https://github.com/owner/repository", "bad ref"))
      .toBe("Git ref contains unsupported characters.");
  });
});
