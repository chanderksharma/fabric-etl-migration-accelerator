import { useState } from "react";

import { AssessmentRunPanel } from "@/components/intake/assessment-run-panel";
import { IntakeMethodInputs } from "@/components/intake/intake-method-inputs";
import { IntakeSourcePicker } from "@/components/intake/intake-source-picker";
import { StagedScopeReview } from "@/components/intake/staged-scope-review";
import { useAssessmentJob } from "@/hooks/use-assessment-job";
import { useIntakeStaging } from "@/hooks/use-intake-staging";
import { PageFrame } from "@/pages/portfolio.page";

export function IntakeRunPage({
  onOpenPortfolio,
}: {
  onOpenPortfolio?: () => void;
} = {}) {
  const [error, setError] = useState("");
  const job = useAssessmentJob({ setError });
  const staging = useIntakeStaging({ setError, onScopeCleared: job.reset });

  return (
    <PageFrame
      title="Intake and run"
      subtitle="Stage approved workflow exports in OneLake and start the governed assessment notebook."
    >
      <div className="grid gap-(--grid-gap) xl:grid-cols-5">
        <section className="rounded-xl border bg-card p-6 shadow-container-2 xl:col-span-3">
          <IntakeSourcePicker
            sourceFamily={staging.sourceFamily}
            intakeMode={staging.intakeMode}
            onSourceFamilyChange={staging.selectSourceFamily}
            onIntakeModeChange={staging.selectIntakeMode}
          />
          <IntakeMethodInputs
            intakeMode={staging.intakeMode}
            hasSourceFamily={Boolean(staging.sourceFamily)}
            fileCount={staging.files.length}
            sharePointUrl={staging.sharePointUrl}
            oneLakePath={staging.oneLakePath}
            isUploading={staging.isUploading}
            onFilesSelected={staging.selectFiles}
            onUpload={() => void staging.upload()}
            onSharePointUrlChange={staging.setSharePointUrl}
            onImportSharePoint={() => void staging.importSharePoint()}
            onOneLakePathChange={staging.setOneLakePath}
            onInspectOneLake={() => void staging.inspectOneLake()}
          />
          {staging.uploadedFiles.length > 0 && (
            <StagedScopeReview
              uploadedFiles={staging.uploadedFiles}
              duplicateFiles={staging.duplicateFiles}
              businessDomain={staging.businessDomain}
              businessOwner={staging.businessOwner}
              workflowMetadata={staging.workflowMetadata}
              scopeConfirmed={staging.scopeConfirmed}
              onBusinessDomainChange={staging.setBusinessDomain}
              onBusinessOwnerChange={staging.setBusinessOwner}
              onAddWorkflowMetadata={staging.addWorkflowMetadata}
              onUpdateWorkflowMetadata={staging.updateWorkflowMetadata}
              onScopeConfirmedChange={staging.setScopeConfirmed}
            />
          )}
        </section>

        <AssessmentRunPanel
          canStart={Boolean(staging.inputPath) && staging.scopeConfirmed}
          isStarting={job.isStarting}
          isActive={job.isActive}
          isCancelling={job.isCancelling}
          jobInstanceId={job.jobInstanceId}
          jobStatus={job.jobStatus}
          onStart={() => void job.start(staging.startRequest())}
          onCancel={() => void job.cancel()}
          onOpenPortfolio={onOpenPortfolio}
        />
      </div>
      {error && (
        <div role="alert" className="rounded-xl border border-destructive bg-card p-4 text-destructive">
          {error}
        </div>
      )}
    </PageFrame>
  );
}
