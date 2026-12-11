export function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") return value.toLocaleString();
  return String(value);
}

export function formatFailureReason(reason: unknown): string {
  if (!reason) return "";
  if (typeof reason === "string") return reason;
  if (typeof reason === "object") {
    const record = reason as Record<string, unknown>;
    if (typeof record.message === "string" && record.message) {
      return typeof record.errorCode === "string" && record.errorCode
        ? `${record.errorCode}: ${record.message}`
        : record.message;
    }
    return JSON.stringify(reason);
  }
  return String(reason);
}
