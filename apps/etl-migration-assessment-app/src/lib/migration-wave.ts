export const waveDefinitions = [
  {
    rawValue: "Wave 1",
    label: "Wave 1",
    guidance: "Low-complexity Dataflow route; resolve prerequisites and source bindings.",
  },
  {
    rawValue: "Pilot",
    label: "Wave 2",
    guidance: "Notebook/Pipeline, Low combined, Medium Dataflow, or minor unsupported work.",
  },
  {
    rawValue: "Wave 2",
    label: "Wave 3",
    guidance: "High-complexity native route or Medium/High combined Fabric solution.",
  },
  {
    rawValue: "Redesign",
    label: "Wave 4",
    guidance: "Manual redesign route or three or more unsupported component types.",
  },
] as const;

const labelByRaw = new Map<string, string>(
  waveDefinitions.map((item) => [item.rawValue.toLowerCase(), item.label]),
);

const guidanceByLabel = new Map<string, string>(
  waveDefinitions.map((item) => [item.label.toLowerCase(), item.guidance]),
);

export function waveLabel(value: unknown): string {
  const raw = String(value ?? "").trim();
  if (!raw) return "Unassigned";
  return labelByRaw.get(raw.toLowerCase()) ?? raw;
}

export function waveGuidance(value: unknown): string {
  const normalized = waveLabel(value);
  return (
    guidanceByLabel.get(normalized.toLowerCase()) ??
    "Apply reviewed patterns with measured exit evidence."
  );
}
