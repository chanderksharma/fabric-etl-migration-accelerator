const routeLabels: Record<string, string> = {
  "Mixed Fabric solution": "Combined Fabric solution",
  "Manual rework": "Manual redesign required",
};

export function implementationRoute(value: unknown): string {
  const route = String(value ?? "");
  return routeLabels[route] ?? route;
}
