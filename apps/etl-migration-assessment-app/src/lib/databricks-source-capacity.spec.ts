import { describe, expect, it } from "vitest";

import { parseDatabricksSourceCapacity } from "@/lib/databricks-source-capacity";

describe("parseDatabricksSourceCapacity", () => {
  it("normalizes a SourceCapacity row with pricing totals", () => {
    const summary = parseDatabricksSourceCapacity({
      SourcePath: "UBS_Databricks.xlsx",
      ModelVersion: "1.4.0",
      Status: "provisional",
      RecommendedTier: "F64",
      BalancedTier: "F64",
      PeakTier: "F128",
      BaseFitTier: "F256",
      OptimizedRequiredCUs: 143.04,
      ModeledCount: 991,
      ExcludedCount: 0,
      InvalidRuns: 0,
      PricingIncluded: "true",
      Fabric1YMonthlyUsd: 3178.24,
      FabricPaygMonthlyUsd: 6112.0,
      SourceTotal3YUsd: 1224.92,
    });

    expect(summary).toMatchObject({
      status: "provisional",
      recommendedTier: "F64",
      peakTier: "F128",
      optimizedCUs: 143.04,
      modeledCount: 991,
      pricingIncluded: "true",
      fabric1YMonthly: 3178.24,
      fabricPaygMonthly: 6112,
      sourceTotal1Y: null,
      sourceTotal3Y: 1224.92,
    });
  });

  it("falls back to Blocked/N/A tiers and derives invalid runs from the excluded count", () => {
    const summary = parseDatabricksSourceCapacity({
      Status: "",
      RecommendedTier: "",
      BalancedTier: "",
      PeakTier: "",
      BaseFitTier: "",
      ExcludedCount: 5,
    });

    expect(summary).toMatchObject({
      status: "provisional",
      recommendedTier: "Blocked",
      balancedTier: "N/A",
      peakTier: "N/A",
      baseFitTier: "N/A",
      invalidRuns: 5,
      pricingIncluded: "false",
      modelVersion: "1.4.0",
    });
  });
});
