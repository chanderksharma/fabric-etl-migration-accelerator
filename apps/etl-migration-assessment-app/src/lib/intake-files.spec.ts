import { describe, expect, it } from "vitest";

import {
  bytesToBase64,
  bytesToHex,
  fileFamily,
  formatBytes,
  validateUploadBatch,
  workflowMetadataOverrides,
} from "@/lib/intake-files";

describe("intake file helpers", () => {
  it("classifies supported export extensions by source family", () => {
    expect(fileFamily("Flow.YXMD")).toBe("alteryx");
    expect(fileFamily("repository.xml")).toBe("informatica");
    expect(fileFamily("taskflow.zip")).toBe("informatica");
    expect(fileFamily("jobs.xlsx")).toBe("databricks");
    expect(fileFamily("notes.txt")).toBeNull();
  });

  it("formats byte sizes in binary units", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KiB");
    expect(formatBytes(3 * 1024 * 1024)).toBe("3.0 MiB");
  });

  it("encodes bytes as base64 and hex", () => {
    const bytes = new TextEncoder().encode("<AlteryxDocument/>");
    expect(atob(bytesToBase64(bytes))).toBe("<AlteryxDocument/>");
    expect(bytesToHex(new Uint8Array([0, 15, 255]).buffer)).toBe("000fff");
  });

  it("validates batch-level upload limits and source family consistency", () => {
    const flow = { name: "flow.yxmd", size: 12 };
    expect(validateUploadBatch([flow], "")).toBe("Choose a source family before staging files.");
    expect(validateUploadBatch(Array.from({ length: 101 }, () => flow), "alteryx"))
      .toBe("Select no more than 100 files per assessment batch.");
    expect(validateUploadBatch([{ name: "big.yxmd", size: 100 * 1024 * 1024 + 1 }], "alteryx"))
      .toBe("The assessment batch exceeds the 100 MiB staging limit.");
    expect(validateUploadBatch([flow, { name: "repository.xml", size: 12 }], "alteryx"))
      .toBe("Every selected file must match the alteryx source family.");
    expect(validateUploadBatch([flow], "informatica"))
      .toBe("Every selected file must match the informatica source family.");
    expect(validateUploadBatch([flow, { name: "other.yxmc", size: 12 }], "alteryx")).toBe("");
  });

  it("keeps only workflow metadata overrides that set a business attribute", () => {
    expect(workflowMetadataOverrides([
      { workflowPath: "flow.yxmd", businessDomain: "Sales", businessOwner: "" },
      { workflowPath: "other.yxmd", businessDomain: " ", businessOwner: "" },
      { workflowPath: " ", businessDomain: "Finance", businessOwner: "Team" },
    ])).toEqual([{ workflowPath: "flow.yxmd", businessDomain: "Sales", businessOwner: "" }]);
  });
});
