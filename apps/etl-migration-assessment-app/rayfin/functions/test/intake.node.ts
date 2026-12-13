import assert from "node:assert/strict";
import test from "node:test";

import {
  clientSafeErrorMessage,
  decodeUploadContent,
  downloadGraphContent,
  isNotebookJobInstanceId,
  parseInputPath,
  parseRelativeFilePath,
  parseSourceFamily,
  parseWorkflowMetadata,
  requireStrongConfirmationKey,
  resolveSharePointFolder,
  responseError,
  sanitizeFailureReason,
  uploadFile,
  validateFileSignature,
  validateSharePointUrl,
} from "../src/function_app.js";

async function quietly<T>(body: () => Promise<T>): Promise<T> {
  const originalError = console.error;
  console.error = () => undefined;
  try {
    return await body();
  } finally {
    console.error = originalError;
  }
}

test("upload content is bounded before decoding and must match its file type", () => {
  assert.equal(decodeUploadContent(Buffer.from("<a/>").toString("base64")).length, 4);
  assert.throws(
    () => decodeUploadContent("A".repeat(Math.ceil((10 * 1024 * 1024) / 3) * 4 + 4)),
    /between 1 byte and 10 MiB/,
  );
  assert.throws(() => decodeUploadContent("not base64!"), /not valid base64/);

  const zipHeader = Buffer.from([0x50, 0x4b, 0x03, 0x04, 0x14, 0x00]);
  assert.doesNotThrow(() => validateFileSignature("flow.yxzp", zipHeader));
  assert.doesNotThrow(() => validateFileSignature("mapping.xlsx", zipHeader));
  assert.doesNotThrow(() => validateFileSignature("flow.yxmd", Buffer.from("\uFEFF\n <?xml?>")));
  assert.doesNotThrow(() =>
    validateFileSignature("export.xml", Buffer.from("\uFEFF<x/>", "utf16le")),
  );
  assert.doesNotThrow(() => validateFileSignature("export.json", Buffer.from(" [1]")));
  assert.throws(
    () => validateFileSignature("export.zip", Buffer.from("<html>")),
    /does not match its file type/,
  );
  assert.throws(
    () => validateFileSignature("flow.yxmd", zipHeader),
    /does not match its file type/,
  );
  assert.throws(
    () => validateFileSignature("export.json", Buffer.from("<x/>")),
    /does not match its file type/,
  );
});

test("job ids and the confirmation key are validated strictly", () => {
  assert.equal(isNotebookJobInstanceId("22222222-2222-2222-2222-222222222222"), true);
  assert.equal(isNotebookJobInstanceId("22222222-----------------------------"), false);
  assert.equal(isNotebookJobInstanceId("22222222-2222-2222-2222-2222222222223"), false);
  assert.throws(() => requireStrongConfirmationKey("short-key"), /at least 32 bytes/);
  assert.equal(requireStrongConfirmationKey("k".repeat(32)), "k".repeat(32));
});

test("upstream failures are logged server-side and returned generically", async () => {
  const logged: unknown[][] = [];
  const originalError = console.error;
  console.error = (...args: unknown[]) => {
    logged.push(args);
  };
  try {
    const error = await responseError(
      "OneLake could not inspect the intake folder",
      new Response("secret upstream detail Bearer abc.def", { status: 403 }),
    );
    assert.match(error.message, /^OneLake could not inspect the intake folder \(HTTP 403\)\. Reference: [0-9a-f-]{36}$/);
    assert.doesNotMatch(error.message, /secret upstream detail/);
    assert.match(String(logged[0][1]), /secret upstream detail Bearer \[redacted\]/);

    assert.match(
      clientSafeErrorMessage(new TypeError("fetch failed: internal host"), "The deployment dispatch failed"),
      /^The deployment dispatch failed\. Reference: [0-9a-f-]{36}$/,
    );
    assert.deepEqual(
      Object.keys(sanitizeFailureReason({ errorCode: "SparkError", message: "raw stack" }) as object),
      ["errorCode", "message"],
    );
    assert.equal(
      (sanitizeFailureReason({ errorCode: "SparkError", message: "raw stack" }) as { errorCode: string })
        .errorCode,
      "SparkError",
    );
    assert.doesNotMatch(
      JSON.stringify(sanitizeFailureReason({ errorCode: "SparkError", message: "raw stack" })),
      /raw stack/,
    );
  } finally {
    console.error = originalError;
  }
});

test("Graph downloads follow the pre-authenticated location without the bearer token", async () => {
  const originalFetch = globalThis.fetch;
  const requests: Array<{ url: string; init?: RequestInit }> = [];
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    requests.push({ url, init });
    if (url.startsWith("https://graph.microsoft.com/")) {
      return new Response(null, {
        status: 302,
        headers: { Location: "https://contoso.sharepoint.com/download?tempauth=x" },
      });
    }
    return new Response("<a/>");
  }) as typeof fetch;
  try {
    const bytes = await downloadGraphContent(
      "https://graph.microsoft.com/v1.0/drives/d/items/i/content",
      { Authorization: "Bearer token" },
      "flow.yxmd",
    );
    assert.equal(bytes.toString(), "<a/>");
    assert.equal(requests[0].init?.redirect, "manual");
    assert.equal(requests[1].url, "https://contoso.sharepoint.com/download?tempauth=x");
    assert.equal(requests[1].init?.headers, undefined);

    globalThis.fetch = (async () =>
      new Response(null, {
        status: 302,
        headers: { Location: "http://attacker.example/download" },
      })) as typeof fetch;
    await assert.rejects(
      downloadGraphContent(
        "https://graph.microsoft.com/v1.0/drives/d/items/i/content",
        { Authorization: "Bearer token" },
        "flow.yxmd",
      ),
      /untrusted download location/,
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("a failed OneLake append removes the partially created file", async () => {
  const originalFetch = globalThis.fetch;
  const methods: string[] = [];
  globalThis.fetch = (async (_input: string | URL | Request, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    methods.push(method);
    if (method === "PUT") return new Response(null, { status: 201 });
    if (method === "PATCH") return new Response("boom", { status: 500 });
    return new Response(null, { status: 200 });
  }) as typeof fetch;
  try {
    await quietly(() =>
      assert.rejects(
        uploadFile(
          "https://onelake.dfs.fabric.microsoft.com/w/l",
          "Files/app-intake/run/flow.yxmd",
          Buffer.from("<a/>"),
          { Authorization: "Bearer token" },
        ),
        /could not upload the workflow file \(HTTP 500\)/,
      ),
    );
    assert.deepEqual(methods, ["PUT", "PATCH", "DELETE"]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("intake paths reject traversal and preserve safe nested paths", () => {
  assert.equal(parseInputPath("Files/etl-assessment/input"), "etl-assessment/input");
  assert.equal(parseRelativeFilePath("nested/flow.yxmd"), "nested/flow.yxmd");
  assert.equal(
    parseRelativeFilePath("Data & Analytics/Orders (daily).yxmd"),
    "Data & Analytics/Orders (daily).yxmd",
  );
  assert.throws(() => parseInputPath("../private"), /invalid segment/);
  assert.throws(() => parseRelativeFilePath("nested/unsupported.txt"), /supported file/);
});

test("source families and workflow metadata fail closed", () => {
  assert.equal(parseSourceFamily("databricks"), "databricks");
  assert.throws(() => parseSourceFamily("mixed"), /Choose Alteryx/);
  assert.deepEqual(
    parseWorkflowMetadata(
      JSON.stringify([
        {
          workflowPath: "orders",
          businessDomain: "Sales",
          businessOwner: "Order Platform",
        },
      ]),
    ),
    [
      {
        workflowPath: "orders",
        businessDomain: "Sales",
        businessOwner: "Order Platform",
      },
    ],
  );
  assert.throws(
    () =>
      parseWorkflowMetadata(
        JSON.stringify([
          { workflowPath: "orders", businessDomain: "Sales", businessOwner: "" },
          { workflowPath: "ORDERS", businessDomain: "Finance", businessOwner: "" },
        ]),
      ),
    /duplicate key/,
  );
});

test("SharePoint direct folder URLs resolve through a site-scoped document library", async () => {
  const originalFetch = globalThis.fetch;
  const requests: string[] = [];
  globalThis.fetch = async (input) => {
    const url = String(input);
    requests.push(url);
    if (url.includes("/sites/contoso.sharepoint.com:/sites/migrations")) {
      return Response.json({
        id: "contoso.sharepoint.com,site-id,web-id",
        webUrl: "https://contoso.sharepoint.com/sites/migrations",
      });
    }
    if (url.includes("/drives?")) {
      return Response.json({
        value: [
          {
            id: "drive-id",
            name: "Documents",
            webUrl:
              "https://contoso.sharepoint.com/sites/migrations/Shared Documents",
          },
        ],
      });
    }
    if (url.includes("/root:/exports")) {
      return Response.json({
        id: "folder-id",
        name: "exports",
        folder: {},
        parentReference: { driveId: "drive-id" },
      });
    }
    return new Response("unexpected", { status: 404 });
  };

  try {
    const folderUrl = validateSharePointUrl(
      "https://contoso.sharepoint.com/sites/migrations/Shared%20Documents/exports",
    );
    const resolved = await resolveSharePointFolder(folderUrl, {
      Authorization: "Bearer token",
    });
    assert.equal(resolved.driveId, "drive-id");
    assert.equal(resolved.rootItem.id, "folder-id");
    assert.equal(requests.some((url) => url.includes("/shares/")), false);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("SharePoint root-site address-bar URLs resolve through the root site", async () => {
  const originalFetch = globalThis.fetch;
  const requests: string[] = [];
  globalThis.fetch = async (input) => {
    const url = String(input);
    requests.push(url);
    if (url.includes("/sites/contoso.sharepoint.com?")) {
      return Response.json({
        id: "contoso.sharepoint.com,root-site-id,web-id",
        webUrl: "https://contoso.sharepoint.com",
      });
    }
    if (url.includes("/drives?")) {
      return Response.json({
        value: [
          {
            id: "root-drive-id",
            name: "Documents",
            webUrl: "https://contoso.sharepoint.com/Shared Documents",
          },
        ],
      });
    }
    if (url.includes("/root:/alteryx-workflows")) {
      return Response.json({
        id: "root-folder-id",
        name: "alteryx-workflows",
        folder: {},
        parentReference: { driveId: "root-drive-id" },
      });
    }
    return new Response("unexpected", { status: 404 });
  };

  try {
    const resolved = await resolveSharePointFolder(
      "https://contoso.sharepoint.com/Shared%20Documents/Forms/AllItems.aspx" +
        "?id=%2FShared%20Documents%2Falteryx-workflows",
      { Authorization: "Bearer token" },
    );
    assert.equal(resolved.driveId, "root-drive-id");
    assert.equal(resolved.rootItem.id, "root-folder-id");
    assert.equal(
      requests.some((url) => url.includes(":/sites/")),
      false,
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

