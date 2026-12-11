/**
 * Function schema types for RayfinClient.
 *
 * AUTO-GENERATED — do not edit manually.
 * Re-generated automatically when function source files change.
 *
 * If this file is not updating automatically, run:
 *   rayfin dev functions apply
 *
 * The schema is a closed object type: only the function names listed
 * below are accepted by RayfinClient.functions.<name>.invoke(...).
 * Adding, renaming, or changing the signature of a udf.func() call
 * regenerates this file and surfaces type errors at every consumer.
 *
 * IMPORTANT: This file must NOT import any Node.js packages — it is
 * resolved by the frontend app's TypeScript compiler.
 */

export type AppFunctionsSchema = {
  uploadWorkflow: {
    input: { fileName: string; contentBase64: string; inputFolder: string; relativePath: string; sourceFamily: string };
    output: { fileName: string; inputPath: string; size: number };
  };
  importSharePointFolder: {
    input: { folderUrl: string; inputFolder: string; sourceFamily: string };
    output: { files: { fileName: string; inputPath: string; size: number }[]; inputPath: string };
  };
  inspectOneLakeFolder: {
    input: { inputPath: string; sourceFamily: string };
    output: { files: { fileName: string; inputPath: string; size: number }[]; inputPath: string };
  };
  getDeploymentConfiguration: {
    input: Record<string, never>;
    output: { githubConfigured: boolean; gitlabConfigured: boolean; deploymentAuthorized: boolean; callerId: string };
  };
  previewDeployment: {
    input: { providerValue: string; repositoryUrl: string; refValue: string; conflictBehaviorValue: string; selectionsJson: string };
    output: { manifest: { version: 2; provider: 'github' | 'gitlab'; repository: string; ref: string; conflictBehavior: 'Fail' | 'Skip' | 'Update'; selections: { workflowPath: string; artifactPath: string; target: 'notebook' | 'dataflow' | 'pipeline' | 'bundle' }[]; expiresAt: string }; confirmationToken: string };
  };
  dispatchDeployment: {
    input: { confirmationToken: string };
    output: { provider: 'github' | 'gitlab'; repository: string; ref: string; results: { workflowPath: string; artifactPath: string; target: 'notebook' | 'dataflow' | 'pipeline' | 'bundle'; status: 'dispatched' | 'failed'; deploymentId?: undefined | string; runUrl?: undefined | string; error?: undefined | string }[] };
  };
  startAssessment: {
    input: { inputPath: string; sourceFamily: string; businessDomain: string; businessOwner: string; workflowMetadataJson: string };
    output: { jobInstanceId: string; statusUrl: string };
  };
  startFabricFit: {
    input: { inputPath: string };
    output: { jobInstanceId: string; statusUrl: string };
  };
  cancelAssessment: {
    input: { jobInstanceId: string };
    output: { status: string };
  };
  getAssessmentStatus: {
    input: { jobInstanceId: string };
    output: { status: string; startTimeUtc?: undefined | string; endTimeUtc?: undefined | string; exitValue?: undefined | string; failureReason?: unknown };
  };
};
