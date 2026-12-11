import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { QueryDefinition } from "@/components/semantic-visuals";
import type { QueryRecord } from "@/hooks/use-query-records";
import { CapacityPage } from "@/pages/capacity.page";
import { workflows } from "@/queries";

const mocks = vi.hoisted(() => ({
  recordsByQuery: new Map<QueryDefinition, QueryRecord[]>(),
  downloadCsv: vi.fn(),
  downloadJson: vi.fn(),
}));

vi.mock("@/hooks/assessment-run.context", () => ({
  useAssessmentRunContext: () => ({
    activeRunId: "11111111-1111-4111-8111-111111111111",
    runs: [{ runId: "11111111-1111-4111-8111-111111111111" }],
    revision: 1,
  }),
}));

vi.mock("@/hooks/use-query-records", () => ({
  useQueryRecords: (definition: QueryDefinition) => ({
    records: mocks.recordsByQuery.get(definition) ?? [],
    isLoading: false,
    error: undefined,
    truncated: false,
    rowLimit: definition.rowLimit,
  }),
}));

vi.mock("@/lib/download", () => ({
  downloadCsv: mocks.downloadCsv,
  downloadJson: mocks.downloadJson,
}));

describe("CapacityPage", () => {
  beforeEach(() => {
    mocks.recordsByQuery.clear();
    mocks.downloadCsv.mockReset();
    mocks.downloadJson.mockReset();
  });

  it("declares run-only scoping on Databricks source-capacity queries", () => {
    expect(workflows.sourceCapacity.scopeByBusinessFilters).toBe(false);
    expect(workflows.sourceCapacityExcluded.scopeByBusinessFilters).toBe(false);
  });

  it("renders Databricks capacity, auto-excluded invalid rows, partial pricing SKUs, and exports", () => {
    mocks.recordsByQuery.set(workflows.sourceCapacity, [
      {
        SourcePath: "UBS_Databricks.xlsx",
        PlatformId: "fabric",
        ModelVersion: "1.3.0",
        Status: "provisional",
        StatusDetail: "PROVISIONAL (2 invalid rows auto-excluded)",
        ConfidenceWarning: "WARNING: 2 invalid rows auto-excluded",
        RecommendedTier: "F64",
        BalancedTier: "F64",
        PeakTier: "F128",
        BaseFitTier: "F256",
        AssetCount: 993,
        ModeledCount: 991,
        ExcludedCount: 2,
        InvalidRuns: 2,
        IncompleteRuns: 1,
        ManuallyExcludedRuns: 0,
        OptimizedRequiredCUs: 143.04,
        BalancedRequiredCUs: 175.34,
        PeakRequiredCUs: 207.65,
        ObservedSparkCuHours: 15968.74,
        PeakAverageCUs: 207.65,
        PeakMaximumCUs: 274,
        Rolling24hCuHours: 1117.09,
        ReportedDBUs: 4446.49,
        ScheduledHours: 719.82,
        PricingIncluded: "partial",
        PricingUnmappedRuns: 3,
        PricingUnmappedSkus: "Standard_F8s_v2",
        VmMappingMethod: "embedded_vm_catalog",
      },
    ]);
    mocks.recordsByQuery.set(workflows.sourceCapacityExcluded, [
      {
        SourcePath: "UBS_Databricks.xlsx",
        SourceRow: 995,
        AssetName: "bad_sku_job",
        Status: "Excluded - invalid input or VM mapping",
        Reason: "Unmapped driver VM SKU - auto-excluded",
        StartTime: "2026-09-20 01:00:00",
        EndTime: "2026-09-20 02:00:00",
        DriverNodeType: "Standard_D999_fake",
        MaxWorkers: "4",
        AvgWorkers: "2",
        DBUs: "50",
        CostUsd: "15",
      },
    ]);

    render(<CapacityPage />);

    expect(screen.getByText(/Projected F-SKU \(Balanced\): F64/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/2 invalid rows auto-excluded/);
    expect(screen.getByText(/1 incomplete input row ignored/)).toBeInTheDocument();
    expect(screen.getByText(/Standard_F8s_v2/)).toBeInTheDocument();
    expect(screen.getByText("Excluded Invalid Rows")).toBeInTheDocument();
    expect(screen.getByText(/Showing first 1 of 2 invalid rows/)).toBeInTheDocument();
    expect(screen.getByText("bad_sku_job")).toBeInTheDocument();
    expect(screen.getByText("Unmapped driver VM SKU - auto-excluded")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Export Invalid Rows CSV" }));
    expect(mocks.downloadCsv).toHaveBeenCalledWith(
      "databricks-invalid-rows.csv",
      expect.arrayContaining(["SourceRow", "AssetName", "Reason", "DriverNodeType"]),
      expect.arrayContaining([expect.objectContaining({ AssetName: "bad_sku_job" })]),
    );

    fireEvent.click(screen.getByRole("button", { name: "Export Source Capacity JSON" }));
    expect(mocks.downloadJson).toHaveBeenCalledWith(
      "databricks-source-capacity.json",
      expect.objectContaining({ runId: "11111111-1111-4111-8111-111111111111" }),
    );
  });

  it("renders complete UBS compute cost breakdown including 3-year VM rate", () => {
    mocks.recordsByQuery.set(workflows.sourceCapacity, [
      {
        SourcePath: "UBS_Databricks.xlsx",
        ModelVersion: "1.3.0",
        Status: "provisional",
        RecommendedTier: "F64",
        BalancedTier: "F64",
        PeakTier: "F128",
        BaseFitTier: "F256",
        ModeledCount: 991,
        ExcludedCount: 0,
        InvalidRuns: 0,
        IncompleteRuns: 0,
        PricingIncluded: "true",
        Fabric1YMonthlyUsd: 3178.24,
        FabricPaygMonthlyUsd: 6112.0,
        SourceTotal1YUsd: 1530.29,
        SourceTotalPaygUsd: 1733.22,
        SourceTotal3YUsd: 1224.92,
        VmMappingMethod: "embedded_vm_catalog",
      },
    ]);

    render(<CapacityPage />);

    expect(screen.getByText("$3,178.24")).toBeInTheDocument();
    expect(screen.getByText("$6,112.00")).toBeInTheDocument();
    expect(screen.getByText("$1,530.29")).toBeInTheDocument();
    expect(screen.getByText("$1,733.22")).toBeInTheDocument();
    expect(screen.getByText("$1,224.92")).toBeInTheDocument();
    expect(screen.queryByText("Excluded Invalid Rows")).not.toBeInTheDocument();
  });

  it("renders Blocked when Databricks capacity has empty RecommendedTier", () => {
    mocks.recordsByQuery.set(workflows.sourceCapacity, [
      {
        SourcePath: "UBS_Databricks.xlsx",
        ModelVersion: "1.3.0",
        Status: "blocked",
        StatusDetail: "BLOCKED - no valid runs",
        RecommendedTier: "",
        BalancedTier: "",
        PeakTier: "",
        BaseFitTier: "",
        ModeledCount: 0,
        ExcludedCount: 5,
        InvalidRuns: 5,
        IncompleteRuns: 0,
        PricingIncluded: "false",
      },
    ]);

    render(<CapacityPage />);

    expect(screen.getByText(/Projected F-SKU \(Balanced\): Blocked/)).toBeInTheDocument();
  });

  it("falls back to the Alteryx/Informatica capacity planner when no SourceCapacity exists", () => {
    mocks.recordsByQuery.set(workflows.register, [
      {
        WorkflowKey: "wf-1",
        WorkflowPath: "orders.yxmd",
        RecommendedTarget: "Dataflow Gen2",
        ToolCount: 5,
        ComplexityScore: 12,
      },
    ]);

    render(<CapacityPage />);

    expect(screen.getByText("Operational assumptions")).toBeInTheDocument();
    expect(screen.getByText("Workflow capacity contributions")).toBeInTheDocument();
  });
});
