import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import type {
  ConflictBehavior,
  DeploymentProvider,
  DeploymentSelection,
  DeploymentSelectionInput,
  DeploymentTarget,
} from "./types.js";

export function parseProvider(value: string): DeploymentProvider {
  if (value !== "github" && value !== "gitlab") {
    throw new UserThrownError("Choose GitHub Actions or GitLab CI.");
  }
  return value;
}

export function parseConflictBehavior(value: string): ConflictBehavior {
  if (value !== "Fail" && value !== "Skip" && value !== "Update") {
    throw new UserThrownError("Choose a supported conflict behavior.");
  }
  return value;
}

export function parseDeploymentSelections(value: string): DeploymentSelection[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    throw new UserThrownError("The selected workflow manifest is not valid JSON.");
  }
  if (!Array.isArray(parsed) || parsed.length === 0 || parsed.length > 10) {
    throw new UserThrownError("Select between one and ten ready workflows.");
  }

  return parsed.map((item): DeploymentSelection => {
    if (!isDeploymentSelectionInput(item)) {
      throw new UserThrownError("A selected workflow has invalid deployment metadata.");
    }
    const target = resolveSelectionTarget(item.recommendedTarget, item.target);
    return {
      workflowPath: item.workflowPath,
      artifactPath: artifactPathFor(
        item.sourcePlatform,
        item.workflowPath,
        item.nativeId,
      ),
      target,
    };
  });
}

function isDeploymentSelectionInput(value: unknown): value is DeploymentSelectionInput {
  if (!value || typeof value !== "object") return false;
  const item = value as Record<string, unknown>;
  const validOptionalTarget =
    item.target === undefined ||
    item.target === "notebook" ||
    item.target === "dataflow" ||
    item.target === "pipeline" ||
    item.target === "bundle";
  return (
    typeof item.workflowPath === "string" &&
    typeof item.sourcePlatform === "string" &&
    typeof item.nativeId === "string" &&
    typeof item.recommendedTarget === "string" &&
    validOptionalTarget
  );
}

function resolveSelectionTarget(
  recommendedTarget: string,
  requestedTarget?: DeploymentTarget,
): DeploymentTarget {
  const allowedByRecommendation: Record<string, readonly DeploymentTarget[]> = {
    "Dataflow Gen2": ["dataflow"],
    "Fabric Notebook": ["notebook"],
    "Fabric Pipeline": ["pipeline"],
    "Mixed Fabric solution": ["bundle", "dataflow", "notebook", "pipeline"],
  };
  const allowed = allowedByRecommendation[recommendedTarget];
  if (!allowed) {
    throw new UserThrownError(`Workflow target ${recommendedTarget || "<empty>"} is not dispatchable.`);
  }
  if (requestedTarget === undefined) {
    return allowed[0];
  }
  if (!allowed.includes(requestedTarget)) {
    throw new UserThrownError(
      `Deployment target ${requestedTarget} is not allowed for ${recommendedTarget}.`,
    );
  }
  return requestedTarget;
}

export function artifactPathFor(
  sourcePlatform: string,
  workflowPath: string,
  nativeId: string,
): string {
  const roots: Record<string, string> = {
    alteryx: "",
    informatica_powercenter: "informatica-powercenter",
    informatica_idmc: "informatica-idmc",
  };
  const root = roots[sourcePlatform];
  if (root === undefined) {
    throw new UserThrownError(`Source platform ${sourcePlatform || "<empty>"} is not dispatchable.`);
  }
  const normalized = workflowPath.replaceAll("\\", "/");
  if (
    normalized.startsWith("/") ||
    normalized.includes("../") ||
    normalized.includes("/./") ||
    !/^[A-Za-z0-9][A-Za-z0-9._ !/-]{0,499}$/.test(normalized)
  ) {
    throw new UserThrownError("A selected workflow path is unsafe.");
  }
  const segments = normalized.split("/").filter(Boolean);
  if (segments.length === 0) {
    throw new UserThrownError("A selected workflow path is empty.");
  }
  const sourceValue =
    sourcePlatform === "alteryx"
      ? normalized
      : nativeId.trim() || normalized.split("!").at(-1) || "";
  const artifactSegments = sourceValue
    .split(/[\\/!]+/)
    .filter(Boolean)
    .map((segment, index, values) => {
      const value =
        index === values.length - 1
          ? segment.replace(/\.[^.]+$/, "")
          : segment;
      return value
        .replace(/[^A-Za-z0-9_-]+/g, "-")
        .replace(/^-+|-+$/g, "")
        .slice(0, 80) || "workflow";
    });
  if (artifactSegments.length === 0) {
    throw new UserThrownError("A selected workflow does not resolve to an artifact path.");
  }
  return [...(root ? [root] : []), ...artifactSegments].join("/");
}

export function validateRef(value: string): string {
  if (!/^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/.test(value) || value.includes("..")) {
    throw new UserThrownError("The Git ref contains unsupported characters.");
  }
  return value;
}

export function parseAllowedList(value: string): Set<string> {
  const entries = value
    .split(",")
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
  if (entries.length === 0) {
    throw new Error("The deployment provider allow-list is empty.");
  }
  return new Set(entries);
}

export function ciTarget(target: DeploymentTarget): string {
  if (target === "pipeline") return "DataPipeline";
  return target.charAt(0).toUpperCase() + target.slice(1);
}
