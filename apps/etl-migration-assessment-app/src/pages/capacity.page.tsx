import { DataState } from "@/components/assessment-ui";
import {
  CapacityAssumptionsPanel,
  CapacityLimitationsPanel,
} from "@/components/capacity/capacity-assumptions-panel";
import {
  CapacityProjectionBanner,
  CapacityScenarioSummary,
} from "@/components/capacity/capacity-scenario-summary";
import { CapacityToolbar } from "@/components/capacity/capacity-toolbar";
import { DatabricksSourceCapacity } from "@/components/capacity/databricks-source-capacity";
import { WorkflowCapacityTable } from "@/components/capacity/workflow-capacity-table";
import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { useCapacityPlanning } from "@/hooks/use-capacity-planning";
import { PageFrame } from "@/pages/portfolio.page";

export function CapacityPage() {
  const { activeRunId, runs, revision } = useAssessmentRunContext();
  const runId = activeRunId ?? runs[0]?.runId ?? "latest";
  return <CapacityPageForRun key={`${runId}:${revision}`} runId={runId} />;
}

function CapacityPageForRun({ runId }: { runId: string }) {
  const capacity = useCapacityPlanning(runId);
  const {
    workflowQuery,
    sourceCapacityQuery,
    sourceExcludedQuery,
    settings,
    estimate,
    hasStaticProfiles,
    hasDatabricksWorkflows,
  } = capacity;

  if (sourceCapacityQuery.isLoading && (hasDatabricksWorkflows || !hasStaticProfiles)) {
    return (
      <PageFrame
        title="Capacity planning"
        subtitle="Loading capacity recommendations for the selected assessment run."
      >
        <DataState isLoading error={undefined} empty={false} />
      </PageFrame>
    );
  }

  if (sourceCapacityQuery.error && hasDatabricksWorkflows) {
    return (
      <PageFrame
        title="Capacity planning"
        subtitle="Databricks Spark capacity sizing and data-quality diagnostics."
      >
        <DataState isLoading={false} error={sourceCapacityQuery.error} empty={false} />
      </PageFrame>
    );
  }

  if (sourceCapacityQuery.records.length > 0) {
    return (
      <PageFrame
        title="Capacity planning"
        subtitle="Databricks job telemetry translated into an observed-period Fabric Spark starting capacity with automatic invalid-row exclusion."
      >
        <DatabricksSourceCapacity
          runId={runId}
          records={sourceCapacityQuery.records}
          excludedRows={sourceExcludedQuery.records}
          excludedTruncated={sourceExcludedQuery.truncated}
        />
      </PageFrame>
    );
  }

  return (
    <PageFrame
      title="Capacity planning"
      subtitle="Calibrated Fabric Dataflow Gen2, Notebook, and Pipeline sizing from static workflow profiles."
    >
      <CapacityToolbar
        canExport={capacity.rows.length > 0}
        savedNotice={capacity.savedNotice}
        onExportCsv={capacity.exportCsv}
        onExportJson={capacity.exportJson}
        onReset={capacity.resetAssumptions}
        onSave={capacity.saveAssumptions}
      />
      <CapacityProjectionBanner estimate={estimate} hasStaticProfiles={hasStaticProfiles} />
      <CapacityAssumptionsPanel settings={settings} setSettings={capacity.setSettings} />
      <DataState isLoading={workflowQuery.isLoading} error={workflowQuery.error} empty={!workflowQuery.records.length} />
      {!!workflowQuery.records.length && (
        <>
          <CapacityScenarioSummary
            estimate={estimate}
            settings={settings}
            hasStaticProfiles={hasStaticProfiles}
          />
          <WorkflowCapacityTable
            workflows={estimate.workflows}
            billingMode={settings.sparkBillingMode}
            onUpdateOverride={capacity.updateOverride}
          />
          <CapacityLimitationsPanel settings={settings} />
        </>
      )}
    </PageFrame>
  );
}
