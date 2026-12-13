import { useEffect, useState } from "react";

import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { formatFailureReason } from "@/lib/format-value";
import { errorMessage, isJobActive, isTerminalJobStatus } from "@/lib/job-status";
import { getRayfinClient } from "@/lib/rayfin-client";

export interface StartAssessmentRequest {
  inputPath: string;
  sourceFamily: string;
  businessDomain: string;
  businessOwner: string;
  workflowMetadataJson: string;
}

/** Starts, polls and cancels the assessment notebook job; selects the latest run when it completes. */
export function useAssessmentJob({ setError }: { setError: (message: string) => void }) {
  const { refreshRuns } = useAssessmentRunContext();
  const [jobInstanceId, setJobInstanceId] = useState("");
  const [jobStatus, setJobStatus] = useState("");
  const [isStarting, setIsStarting] = useState(false);
  const [isCancelling, setIsCancelling] = useState(false);

  useEffect(() => {
    if (!jobInstanceId || isTerminalJobStatus(jobStatus)) {
      return;
    }

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    let consecutiveErrors = 0;
    const poll = async () => {
      try {
        const status = await getRayfinClient().functions.getAssessmentStatus.invoke(
          { jobInstanceId },
          { timeoutMs: 120_000 },
        );
        if (cancelled) return;
        consecutiveErrors = 0;
        setJobStatus(status.status);
        if (status.status === "Completed") {
          await refreshRuns({ selectLatest: true });
        } else if (status.status === "Failed" || status.status === "Cancelled") {
          const reason = formatFailureReason(status.failureReason);
          if (reason) setError(reason);
        }
        if (!isTerminalJobStatus(status.status)) {
          timer = setTimeout(poll, 5_000);
        }
      } catch (reason) {
        if (cancelled) return;
        consecutiveErrors += 1;
        if (consecutiveErrors < 3) {
          timer = setTimeout(poll, 5_000);
        } else {
          setError(errorMessage(reason));
        }
      }
    };
    timer = setTimeout(poll, 3_000);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [jobInstanceId, jobStatus, refreshRuns, setError]);

  const reset = () => {
    setJobInstanceId("");
    setJobStatus("");
  };

  const start = async (request: StartAssessmentRequest) => {
    setError("");
    setIsStarting(true);
    try {
      const result = await getRayfinClient().functions.startAssessment.invoke(request, {
        timeoutMs: 120_000,
      });
      setJobInstanceId(result.jobInstanceId);
      setJobStatus("Submitted");
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setIsStarting(false);
    }
  };

  const cancel = async () => {
    if (!jobInstanceId) return;
    setError("");
    setIsCancelling(true);
    try {
      const result = await getRayfinClient().functions.cancelAssessment.invoke(
        { jobInstanceId },
        { timeoutMs: 120_000 },
      );
      setJobStatus(result.status);
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setIsCancelling(false);
    }
  };

  return {
    jobInstanceId,
    jobStatus,
    isActive: isJobActive(jobInstanceId, jobStatus),
    isStarting,
    isCancelling,
    start,
    cancel,
    reset,
  };
}
