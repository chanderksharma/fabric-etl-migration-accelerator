import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { IntakeRunPage } from "@/pages/intake-run.page";

const mocks = vi.hoisted(() => ({
  uploadWorkflow: vi.fn(),
  importSharePointFolder: vi.fn(),
  inspectOneLakeFolder: vi.fn(),
  startAssessment: vi.fn(),
  getAssessmentStatus: vi.fn(),
  cancelAssessment: vi.fn(),
  refreshRuns: vi.fn(),
}));

vi.mock("@/lib/rayfin-client", () => ({
  getRayfinClient: () => ({
    functions: {
      uploadWorkflow: { invoke: mocks.uploadWorkflow },
      importSharePointFolder: { invoke: mocks.importSharePointFolder },
      inspectOneLakeFolder: { invoke: mocks.inspectOneLakeFolder },
      startAssessment: { invoke: mocks.startAssessment },
      getAssessmentStatus: { invoke: mocks.getAssessmentStatus },
      cancelAssessment: { invoke: mocks.cancelAssessment },
    },
  }),
}));

vi.mock("@/hooks/assessment-run.context", () => ({
  useAssessmentRunContext: () => ({
    refreshRuns: mocks.refreshRuns,
  }),
}));

describe("IntakeRunPage", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.uploadWorkflow.mockReset();
    mocks.importSharePointFolder.mockReset();
    mocks.inspectOneLakeFolder.mockReset();
    mocks.startAssessment.mockReset();
    mocks.getAssessmentStatus.mockReset();
    mocks.cancelAssessment.mockReset();
    mocks.refreshRuns.mockReset().mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("uses a fresh intake folder per upload batch and selects the latest completed run", async () => {
    mocks.uploadWorkflow
      .mockRejectedValueOnce(new Error("Transient upload failure"))
      .mockResolvedValueOnce({ fileName: "flow.yxmd", inputPath: "app-intake/run-2", size: 12 });
    mocks.startAssessment.mockResolvedValue({
      jobInstanceId: "11111111-1111-1111-1111-111111111111",
      statusUrl: "https://api.fabric.microsoft.com/status",
    });
    mocks.getAssessmentStatus.mockResolvedValue({ status: "Completed" });

    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "alteryx" },
    });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(["<AlteryxDocument/>"], "flow.yxmd", { type: "text/xml" });
    Object.defineProperty(file, "arrayBuffer", {
      value: async () => new TextEncoder().encode("<AlteryxDocument/>").buffer,
    });
    fireEvent.change(input, { target: { files: [file] } });

    fireEvent.click(screen.getByRole("button", { name: "Stage files" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Transient upload failure"));

    fireEvent.click(screen.getByRole("button", { name: "Stage files" }));
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.change(screen.getByLabelText("Business domain (optional)"), {
      target: { value: "Sales" },
    });
    fireEvent.change(screen.getByLabelText("Owner (optional)"), {
      target: { value: "Data Engineering" },
    });
    fireEvent.change(screen.getByLabelText("Business domain"), {
      target: { value: "Order Management" },
    });
    fireEvent.change(screen.getByLabelText("Owner"), {
      target: { value: "Order Platform" },
    });
    expect(screen.getByRole("button", { name: "Run assessment" })).toBeEnabled();

    const firstFolder = mocks.uploadWorkflow.mock.calls[0][0].inputFolder;
    const secondFolder = mocks.uploadWorkflow.mock.calls[1][0].inputFolder;
    expect(secondFolder).not.toBe(firstFolder);

    fireEvent.click(screen.getByRole("button", { name: "Run assessment" }));
    await waitFor(() => expect(mocks.startAssessment).toHaveBeenCalledWith(
      {
        inputPath: "app-intake/run-2",
        sourceFamily: "alteryx",
        businessDomain: "Sales",
        businessOwner: "Data Engineering",
        workflowMetadataJson: JSON.stringify([
          {
            workflowPath: "flow.yxmd",
            businessDomain: "Order Management",
            businessOwner: "Order Platform",
          },
        ]),
      },
      { timeoutMs: 120_000 },
    ));

    await vi.advanceTimersByTimeAsync(3_100);
    await waitFor(() => expect(mocks.refreshRuns).toHaveBeenCalledWith({ selectLatest: true }));
    expect(screen.getByText("Completed")).toBeInTheDocument();
  });

  it("surfaces notebook failureReason when an assessment run fails", async () => {
    mocks.uploadWorkflow.mockResolvedValue({
      fileName: "flow.yxmd",
      inputPath: "app-intake/run-1",
      size: 12,
    });
    mocks.startAssessment.mockResolvedValue({
      jobInstanceId: "22222222-2222-2222-2222-222222222222",
      statusUrl: "https://api.fabric.microsoft.com/status",
    });
    mocks.getAssessmentStatus.mockResolvedValue({
      status: "Failed",
      failureReason: { errorCode: "SparkError", message: "Statement failed" },
    });

    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "alteryx" },
    });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(["<AlteryxDocument/>"], "flow.yxmd", { type: "text/xml" });
    Object.defineProperty(file, "arrayBuffer", {
      value: async () => new TextEncoder().encode("<AlteryxDocument/>").buffer,
    });
    fireEvent.change(input, { target: { files: [file] } });

    fireEvent.click(screen.getByRole("button", { name: "Stage files" }));
    fireEvent.click(await screen.findByRole("checkbox"));
    expect(screen.getByRole("button", { name: "Run assessment" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Run assessment" }));
    await waitFor(() => expect(mocks.startAssessment).toHaveBeenCalledTimes(1));

    await vi.advanceTimersByTimeAsync(3_100);
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("SparkError: Statement failed"));
  });

  it("cancels an active notebook assessment", async () => {
    mocks.uploadWorkflow.mockResolvedValue({
      fileName: "flow.yxmd",
      inputPath: "app-intake/run-1",
      size: 12,
    });
    mocks.startAssessment.mockResolvedValue({
      jobInstanceId: "33333333-3333-4333-8333-333333333333",
      statusUrl: "https://api.fabric.microsoft.com/status",
    });
    mocks.cancelAssessment.mockResolvedValue({ status: "Cancelling" });

    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "alteryx" },
    });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(["<AlteryxDocument/>"], "flow.yxmd", { type: "text/xml" });
    Object.defineProperty(file, "arrayBuffer", {
      value: async () => new TextEncoder().encode("<AlteryxDocument/>").buffer,
    });
    fireEvent.change(input, { target: { files: [file] } });

    fireEvent.click(screen.getByRole("button", { name: "Stage files" }));
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Run assessment" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel assessment" }));

    await waitFor(() => expect(mocks.cancelAssessment).toHaveBeenCalledWith(
      { jobInstanceId: "33333333-3333-4333-8333-333333333333" },
      { timeoutMs: 120_000 },
    ));
    expect(screen.getByText("Cancelling")).toBeInTheDocument();
  });

  it("imports a SharePoint folder with the selected source family", async () => {
    mocks.importSharePointFolder.mockResolvedValue({
      files: [
        {
          fileName: "exports/repository.xml",
          inputPath: "app-intake/run-sharepoint",
          size: 1024,
        },
      ],
      inputPath: "app-intake/run-sharepoint",
    });

    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "informatica" },
    });
    fireEvent.click(screen.getByRole("button", { name: "SharePoint folder" }));
    fireEvent.change(screen.getByLabelText("SharePoint folder URL"), {
      target: {
        value:
          "https://contoso.sharepoint.com/sites/migrations/Shared%20Documents/exports",
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Import SharePoint folder" }));

    await waitFor(() => expect(mocks.importSharePointFolder).toHaveBeenCalledWith(
      expect.objectContaining({
        folderUrl:
          "https://contoso.sharepoint.com/sites/migrations/Shared%20Documents/exports",
        sourceFamily: "informatica",
      }),
      { timeoutMs: 250_000 },
    ));
    expect(await screen.findByText("exports/repository.xml")).toBeInTheDocument();
  });

  it("inspects an existing OneLake folder", async () => {
    mocks.inspectOneLakeFolder.mockResolvedValue({
      files: [
        {
          fileName: "jobs.xlsx",
          inputPath: "etl-assessment/databricks",
          size: 2048,
        },
      ],
      inputPath: "etl-assessment/databricks",
    });

    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "databricks" },
    });
    fireEvent.click(screen.getByRole("button", { name: "OneLake folder" }));
    fireEvent.change(screen.getByLabelText("Lakehouse Files path"), {
      target: { value: "etl-assessment/databricks" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect OneLake folder" }));

    await waitFor(() => expect(mocks.inspectOneLakeFolder).toHaveBeenCalledWith(
      {
        inputPath: "etl-assessment/databricks",
        sourceFamily: "databricks",
      },
      { timeoutMs: 120_000 },
    ));
    expect(await screen.findByText("jobs.xlsx")).toBeInTheDocument();
  });

  it("preserves nested paths for browser folder uploads", async () => {
    mocks.uploadWorkflow.mockResolvedValue({
      fileName: "nested/flow.yxmd",
      inputPath: "app-intake/run-folder",
      size: 12,
    });

    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "alteryx" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Browser folder" }));
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(["<AlteryxDocument/>"], "flow.yxmd", { type: "text/xml" });
    Object.defineProperties(file, {
      arrayBuffer: {
        value: async () => new TextEncoder().encode("<AlteryxDocument/>").buffer,
      },
      webkitRelativePath: { value: "nested/flow.yxmd" },
    });
    fireEvent.change(input, { target: { files: [file] } });
    fireEvent.click(screen.getByRole("button", { name: "Stage folder" }));

    await waitFor(() => expect(mocks.uploadWorkflow).toHaveBeenCalledWith(
      expect.objectContaining({
        fileName: "flow.yxmd",
        relativePath: "nested/flow.yxmd",
        sourceFamily: "alteryx",
      }),
      { timeoutMs: 250_000 },
    ));
  });

  it("enforces the documented 10 MiB browser upload limit", async () => {
    render(<IntakeRunPage />);
    fireEvent.change(screen.getByLabelText("Source family"), {
      target: { value: "alteryx" },
    });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(
      [new Uint8Array(10 * 1024 * 1024 + 1)],
      "oversized.yxmd",
      { type: "application/octet-stream" },
    );
    fireEvent.change(input, { target: { files: [file] } });
    fireEvent.click(screen.getByRole("button", { name: "Stage files" }));

    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "oversized.yxmd exceeds the 10 MiB upload limit",
      ),
    );
    expect(mocks.uploadWorkflow).not.toHaveBeenCalled();
  });
});
