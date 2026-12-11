const latestCompletedRunFilter = "'AssessmentRun'[IsLatestCompletedRun] = TRUE()";
const runIdPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export function isAssessmentRunId(value: string): boolean {
  return runIdPattern.test(value);
}

export function scopeAssessmentRunQuery(
  query: string,
  runId: string | null,
  businessDomain = "",
  businessOwner = "",
): string {
  if (!query.includes(latestCompletedRunFilter)) {
    return query;
  }
  if (runId && !isAssessmentRunId(runId)) {
    throw new Error("Invalid assessment run ID.");
  }
  const filters = [
    runId
      ? `'AssessmentRun'[RunId] = "${runId}"`
      : latestCompletedRunFilter,
  ];
  if (businessDomain) {
    filters.push(
      `'WorkflowAssessment'[BusinessDomain] = "${escapeDaxString(businessDomain)}"`,
    );
  }
  if (businessOwner) {
    filters.push(
      `'WorkflowAssessment'[BusinessOwner] = "${escapeDaxString(businessOwner)}"`,
    );
  }
  return query.replaceAll(
    latestCompletedRunFilter,
    filters.join(",\n        "),
  );
}

function escapeDaxString(value: string): string {
  if (value.length > 256) {
    throw new Error("Business filter exceeds 256 characters.");
  }
  return value.replaceAll('"', '""');
}
