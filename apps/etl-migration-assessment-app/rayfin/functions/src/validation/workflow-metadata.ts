import { UserThrownError } from "@microsoft/fabric-user-data-functions";

export interface WorkflowMetadata {
  workflowPath: string;
  businessDomain: string;
  businessOwner: string;
}

export function parseWorkflowMetadata(value: string): WorkflowMetadata[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(value || "[]");
  } catch {
    throw new UserThrownError("Workflow metadata is not valid JSON.");
  }
  if (!Array.isArray(parsed) || parsed.length > 1_000) {
    throw new UserThrownError("Workflow metadata must contain at most 1,000 entries.");
  }
  const seen = new Set<string>();
  return parsed.map((entry): WorkflowMetadata => {
    if (!entry || typeof entry !== "object") {
      throw new UserThrownError("A workflow metadata entry is invalid.");
    }
    const record = entry as Record<string, unknown>;
    const workflowPath =
      typeof record.workflowPath === "string" ? record.workflowPath.trim() : "";
    const businessDomain =
      typeof record.businessDomain === "string" ? record.businessDomain.trim() : "";
    const businessOwner =
      typeof record.businessOwner === "string" ? record.businessOwner.trim() : "";
    if (
      !workflowPath ||
      workflowPath.length > 512 ||
      [...workflowPath].some((character) => character.charCodeAt(0) < 32) ||
      businessDomain.length > 256 ||
      businessOwner.length > 256
    ) {
      throw new UserThrownError("A workflow metadata entry exceeds its allowed bounds.");
    }
    const key = workflowPath.toLowerCase();
    if (seen.has(key)) {
      throw new UserThrownError(`Workflow metadata contains duplicate key: ${workflowPath}`);
    }
    seen.add(key);
    return { workflowPath, businessDomain, businessOwner };
  });
}
