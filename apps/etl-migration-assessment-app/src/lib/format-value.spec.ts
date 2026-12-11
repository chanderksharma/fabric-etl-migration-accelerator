import { describe, expect, it } from "vitest";

import { formatFailureReason, formatValue } from "./format-value";

describe("formatValue", () => {
  it("formats nullish, boolean, numeric, and string values", () => {
    expect(formatValue(null)).toBe("—");
    expect(formatValue(undefined)).toBe("—");
    expect(formatValue("")).toBe("—");
    expect(formatValue(true)).toBe("Yes");
    expect(formatValue(false)).toBe("No");
    expect(formatValue("Ready")).toBe("Ready");
  });
});

describe("formatFailureReason", () => {
  it("formats empty, string, structured error, and fallback objects", () => {
    expect(formatFailureReason(null)).toBe("");
    expect(formatFailureReason("")).toBe("");
    expect(formatFailureReason("Timed out")).toBe("Timed out");
    expect(formatFailureReason({ message: "Cluster failed" })).toBe("Cluster failed");
    expect(
      formatFailureReason({ errorCode: "SparkError", message: "Out of memory" }),
    ).toBe("SparkError: Out of memory");
    expect(formatFailureReason({ code: 500 })).toBe('{"code":500}');
  });
});
