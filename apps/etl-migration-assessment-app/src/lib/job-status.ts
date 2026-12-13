const terminalJobStatuses = new Set(["Completed", "Failed", "Cancelled", "Deduped"]);

export function isTerminalJobStatus(status: string): boolean {
  return terminalJobStatuses.has(status);
}

/** True while a submitted notebook job has not yet reached a terminal status. */
export function isJobActive(jobInstanceId: string, status: string): boolean {
  return Boolean(jobInstanceId) && !isTerminalJobStatus(status);
}

export function errorMessage(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}
