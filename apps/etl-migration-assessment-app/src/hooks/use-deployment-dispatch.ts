import { useEffect, useMemo, useState } from "react";

import { readDeployPrefs, writeDeployPrefs } from "@/lib/deployment-prefs";
import {
  buildDeploymentSelections,
  maxSelectedWorkflows,
  type ConflictBehavior,
  type DeploymentPreview,
  type DeploymentProvider,
  type DeploymentResult,
  type DeploymentTarget,
  type WorkflowOption,
} from "@/lib/deployment-targets";
import { validateDeploymentTarget } from "@/lib/deployment-validation";
import { errorMessage } from "@/lib/job-status";
import { getRayfinClient } from "@/lib/rayfin-client";

/**
 * Owns the CI/CD target form, workflow selection and the preview → confirm → dispatch flow.
 * Any change to the target or selection clears a previously validated manifest.
 */
export function useDeploymentDispatch({
  workflowOptions,
  preselectedWorkflowPath,
}: {
  workflowOptions: WorkflowOption[];
  preselectedWorkflowPath?: string;
}) {
  const [initialPrefs] = useState(readDeployPrefs);
  const [provider, setProviderState] = useState<DeploymentProvider>(
    initialPrefs.provider === "gitlab" ? "gitlab" : "github",
  );
  const [githubRepositoryUrl, setGithubRepositoryUrl] = useState(initialPrefs.githubRepositoryUrl ?? "");
  const [gitlabProjectUrl, setGitlabProjectUrl] = useState(initialPrefs.gitlabProjectUrl ?? "");
  const [gitRef, setGitRefState] = useState(initialPrefs.gitRef ?? "");
  const [conflictBehavior, setConflictBehaviorState] = useState<ConflictBehavior>(
    initialPrefs.conflictBehavior ?? "Update",
  );
  const [selected, setSelected] = useState<Set<string>>(() =>
    preselectedWorkflowPath ? new Set([preselectedWorkflowPath]) : new Set(),
  );
  const [targetOverrides, setTargetOverrides] = useState<Record<string, DeploymentTarget>>({});
  const [preview, setPreview] = useState<DeploymentPreview>();
  const [confirmed, setConfirmed] = useState(false);
  const [result, setResult] = useState<DeploymentResult>();
  const [feedback, setFeedback] = useState("");
  const [isPreviewing, setIsPreviewing] = useState(false);
  const [isDispatching, setIsDispatching] = useState(false);
  const repositoryUrl = provider === "github" ? githubRepositoryUrl : gitlabProjectUrl;

  useEffect(() => {
    writeDeployPrefs({ provider, githubRepositoryUrl, gitlabProjectUrl, gitRef, conflictBehavior });
  }, [conflictBehavior, gitRef, githubRepositoryUrl, gitlabProjectUrl, provider]);

  const validSelected = useMemo(() => {
    const readyPaths = new Set(workflowOptions.map((item) => item.workflowPath));
    return new Set([...selected].filter((path) => readyPaths.has(path)));
  }, [selected, workflowOptions]);

  const clearApproval = () => {
    setPreview(undefined);
    setConfirmed(false);
    setResult(undefined);
    setFeedback("");
  };

  const setProvider = (value: DeploymentProvider) => {
    setProviderState(value);
    clearApproval();
  };

  const setRepositoryUrl = (value: string) => {
    if (provider === "github") setGithubRepositoryUrl(value);
    else setGitlabProjectUrl(value);
    clearApproval();
  };

  const setGitRef = (value: string) => {
    setGitRefState(value);
    clearApproval();
  };

  const setConflictBehavior = (value: ConflictBehavior) => {
    setConflictBehaviorState(value);
    clearApproval();
  };

  const toggleWorkflow = (workflowPath: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(workflowPath)) next.delete(workflowPath);
      else if (next.size < maxSelectedWorkflows) next.add(workflowPath);
      return next;
    });
    clearApproval();
  };

  const setTargetOverride = (workflowPath: string, target: DeploymentTarget) => {
    setTargetOverrides((current) => ({ ...current, [workflowPath]: target }));
    clearApproval();
  };

  const previewManifest = async () => {
    setFeedback("");
    setResult(undefined);
    const validationError = validateDeploymentTarget(provider, repositoryUrl.trim(), gitRef.trim());
    if (validationError) {
      setFeedback(validationError);
      return;
    }
    setIsPreviewing(true);
    try {
      const selections = buildDeploymentSelections(workflowOptions, validSelected, targetOverrides);
      const nextPreview = await getRayfinClient().functions.previewDeployment.invoke(
        {
          providerValue: provider,
          repositoryUrl: repositoryUrl.trim(),
          refValue: gitRef.trim(),
          conflictBehaviorValue: conflictBehavior,
          selectionsJson: JSON.stringify(selections),
        },
        { timeoutMs: 120_000 },
      );
      setPreview(nextPreview);
      setConfirmed(false);
      setFeedback("Manifest validated. Review every selection before confirming dispatch.");
    } catch (reason) {
      setFeedback(errorMessage(reason));
    } finally {
      setIsPreviewing(false);
    }
  };

  const dispatch = async () => {
    if (!preview || !confirmed) return;
    setFeedback("");
    setIsDispatching(true);
    try {
      const dispatchResult = await getRayfinClient().functions.dispatchDeployment.invoke(
        { confirmationToken: preview.confirmationToken },
        { timeoutMs: 250_000 },
      );
      setResult(dispatchResult);
      const failures = dispatchResult.results.filter((item) => item.status === "failed").length;
      setFeedback(
        failures
          ? `${failures} deployment dispatch${failures === 1 ? "" : "es"} failed. Review the item results.`
          : `${dispatchResult.results.length} deployment dispatch${dispatchResult.results.length === 1 ? "" : "es"} accepted.`,
      );
    } catch (reason) {
      setFeedback(errorMessage(reason));
    } finally {
      setIsDispatching(false);
    }
  };

  return {
    provider,
    repositoryUrl,
    gitRef,
    conflictBehavior,
    validSelected,
    targetOverrides,
    preview,
    confirmed,
    result,
    feedback,
    isPreviewing,
    isDispatching,
    setProvider,
    setRepositoryUrl,
    setGitRef,
    setConflictBehavior,
    toggleWorkflow,
    setTargetOverride,
    setConfirmed,
    setFeedback,
    previewManifest,
    dispatch,
  };
}
