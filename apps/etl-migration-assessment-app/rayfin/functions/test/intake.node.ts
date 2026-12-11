import assert from "node:assert/strict";
import test from "node:test";

import {
  parseInputPath,
  parseRelativeFilePath,
  parseSourceFamily,
  parseWorkflowMetadata,
  resolveSharePointFolder,
  validateSharePointUrl,
} from "../src/function_app.js";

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

