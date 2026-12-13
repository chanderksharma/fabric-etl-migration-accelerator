import { describe, expect, it } from "vitest";

import {
  allowedTargetsFor,
  buildDeploymentSelections,
  buildPreviewRequirements,
  parseTargetComponents,
  resolveDeploymentTarget,
  targetDisplayLabel,
  type WorkflowOption,
} from "@/lib/deployment-targets";

function workflow(overrides: Partial<WorkflowOption>): WorkflowOption {
  return {
    workflowKey: "wf-1",
    workflowPath: "orders.yxmd",
    sourcePlatform: "alteryx",
    nativeId: "",
    recommendedTarget: "Dataflow Gen2",
    targetComponents: [],
    migrationWave: "Wave 1",
    complexityScore: 9,
    ...overrides,
  };
}

describe("deployment targets", () => {
  it("parses comma-separated profile target components", () => {
    expect(parseTargetComponents(" Dataflow Gen2, ,Fabric Notebook ")).toEqual(["Dataflow Gen2", "Fabric Notebook"]);
  });

  it("derives allowed targets from the recommended route", () => {
    expect(allowedTargetsFor(workflow({ recommendedTarget: "Dataflow Gen2" }))).toEqual(["dataflow"]);
    expect(allowedTargetsFor(workflow({ recommendedTarget: "Fabric Pipeline" }))).toEqual(["pipeline"]);
    expect(allowedTargetsFor(workflow({ recommendedTarget: "Manual rework" }))).toEqual([]);
    expect(allowedTargetsFor(workflow({ recommendedTarget: "Mixed Fabric solution" })))
      .toEqual(["bundle", "dataflow", "notebook", "pipeline"]);
    expect(allowedTargetsFor(workflow({
      recommendedTarget: "Mixed Fabric solution",
      targetComponents: ["Fabric Notebook", "Fabric Pipeline", "Fabric Notebook"],
    }))).toEqual(["bundle", "notebook", "pipeline"]);
  });

  it("honors only allowed target overrides", () => {
    const mixed = workflow({ recommendedTarget: "Mixed Fabric solution", targetComponents: ["Fabric Notebook"] });
    expect(resolveDeploymentTarget(mixed, "notebook")).toBe("notebook");
    expect(resolveDeploymentTarget(mixed, "dataflow")).toBe("bundle");
    expect(resolveDeploymentTarget(mixed, undefined)).toBe("bundle");
    expect(resolveDeploymentTarget(workflow({ recommendedTarget: "Manual rework" }), "notebook")).toBeUndefined();
  });

  it("labels bundle targets from their components", () => {
    expect(targetDisplayLabel("bundle", ["Dataflow Gen2", "Fabric Notebook", "Fabric Pipeline"]))
      .toBe("Dataflow Gen2 + Notebook + Pipeline");
    expect(targetDisplayLabel("bundle", [])).toBe("Dataflow Gen2 + Notebook + Pipeline");
    expect(targetDisplayLabel("pipeline", [])).toBe("Fabric Data Pipeline");
  });

  it("builds selections only for selected workflows and omits unresolved targets", () => {
    const options = [
      workflow({ workflowPath: "orders.yxmd" }),
      workflow({ workflowPath: "returns.yxmd", recommendedTarget: "Manual rework" }),
      workflow({ workflowPath: "skipped.yxmd" }),
    ];
    expect(buildDeploymentSelections(options, new Set(["orders.yxmd", "returns.yxmd"]), {})).toEqual([
      { workflowPath: "orders.yxmd", sourcePlatform: "alteryx", nativeId: "", recommendedTarget: "Dataflow Gen2", target: "dataflow" },
      { workflowPath: "returns.yxmd", sourcePlatform: "alteryx", nativeId: "", recommendedTarget: "Manual rework" },
    ]);
  });

  it("reports provider-specific preview prerequisites", () => {
    const requirements = buildPreviewRequirements({
      provider: "gitlab",
      configuration: { githubConfigured: true, gitlabConfigured: false, deploymentAuthorized: true, callerId: "caller-1" },
      fitConfirmed: true,
      selectedCount: 1,
      repositoryUrl: "   ",
    });
    expect(requirements.filter((item) => !item.ready).map((item) => item.label)).toEqual([
      "GitLab CI server-side secrets",
      "Repository or project URL entered",
    ]);
  });
});
