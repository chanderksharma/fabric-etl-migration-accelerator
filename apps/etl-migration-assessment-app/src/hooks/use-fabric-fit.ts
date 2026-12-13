import { useEffect, useState } from "react";

import type { AssessmentRunContextValue } from "@/hooks/assessment-run.context";
import { formatFailureReason } from "@/lib/format-value";
import { errorMessage, isJobActive, isTerminalJobStatus } from "@/lib/job-status";
import { getRayfinClient } from "@/lib/rayfin-client";

/** Starts and polls the compiler-confirmed Fabric fit notebook job for the selected run. */
export function useFabricFit({
  inputPath,
  refreshRuns,
  setFeedback,
}: {
  inputPath: string | undefined;
  refreshRuns: AssessmentRunContextValue["refreshRuns"];
  setFeedback: (message: string) => void;
}) {
  const [fitJobInstanceId, setFitJobInstanceId] = useState("");
  const [fitStatus, setFitStatus] = useState("");
  const [isStartingFit, setIsStartingFit] = useState(false);

  useEffect(() => {
    if (!fitJobInstanceId || isTerminalJobStatus(fitStatus)) {
      return;
    }
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const status = await getRayfinClient().functions.getAssessmentStatus.invoke(
          { jobInstanceId: fitJobInstanceId },
          { timeoutMs: 120_000 },
        );
        if (cancelled) return;
        setFitStatus(status.status);
        if (status.status === "Completed") {
          await refreshRuns({ selectLatest: true });
        } else if (status.status === "Failed" || status.status === "Cancelled") {
          setFeedback(formatFailureReason(status.failureReason) || `Fabric fit ${status.status.toLowerCase()}.`);
        } else {
          timer = setTimeout(poll, 5_000);
        }
      } catch (reason) {
        if (!cancelled) {
          setFeedback(errorMessage(reason));
        }
      }
    };
    timer = setTimeout(poll, 3_000);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [fitJobInstanceId, fitStatus, refreshRuns, setFeedback]);

  const confirmFabricFit = async () => {
    if (!inputPath) {
      setFeedback("This assessment run does not retain an input path. Run a new static assessment first.");
      return;
    }
    setFeedback("");
    setIsStartingFit(true);
    try {
      const result = await getRayfinClient().functions.startFabricFit.invoke(
        { inputPath },
        { timeoutMs: 120_000 },
      );
      setFitJobInstanceId(result.jobInstanceId);
      setFitStatus("Submitted");
      setFeedback("Compiler-confirmed Fabric fit submitted. Dispatch remains disabled until it completes.");
    } catch (reason) {
      setFeedback(errorMessage(reason));
    } finally {
      setIsStartingFit(false);
    }
  };

  return {
    fitStatus,
    isStartingFit,
    isFitRunning: isJobActive(fitJobInstanceId, fitStatus),
    confirmFabricFit,
  };
}
