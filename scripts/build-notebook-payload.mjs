import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  assertGuid,
  parseOptions,
  requireOut,
  writePayload,
} from "./payload-common.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const defaultSource = path.join(
  root,
  "notebooks",
  "fabric-portfolio-assessment.ipynb",
);

const options = parseOptions(process.argv.slice(2), {
  flags: { "--force": "force" },
  values: {
    "--workspace-id": "workspaceId",
    "--lakehouse-id": "lakehouseId",
    "--lakehouse-name": "lakehouseName",
    "--environment-id": "environmentId",
    "--display-name": "displayName",
    "--source": "source",
    "--out": "out",
  },
});
assertGuid("workspace ID", options.workspaceId);
assertGuid("Lakehouse ID", options.lakehouseId);
if (!options.lakehouseName) {
  throw new Error("Provide --lakehouse-name <name> for Lakehouse metadata binding.");
}
if (options.environmentId !== undefined) {
  assertGuid("environment ID", options.environmentId);
}
requireOut(options.out);

const notebookPath = options.source ? path.resolve(options.source) : defaultSource;
const notebook = JSON.parse(await readFile(notebookPath, "utf8"));
notebook.metadata = notebook.metadata && typeof notebook.metadata === "object" ? notebook.metadata : {};
const dependencies = {
  lakehouse: {
    default_lakehouse: options.lakehouseId,
    default_lakehouse_name: options.lakehouseName,
    default_lakehouse_workspace_id: options.workspaceId,
    known_lakehouses: [{ id: options.lakehouseId }],
  },
};
if (options.environmentId) {
  dependencies.environment = {
    environmentId: options.environmentId,
    workspaceId: options.workspaceId,
  };
}
notebook.metadata.dependencies = dependencies;

const displayName = options.displayName || "ETL Migration Assessment";
const platform = {
  $schema:
    "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/platformProperties/2.0.0/schema.json",
  metadata: {
    type: "Notebook",
    displayName,
    description:
      "Deterministic portfolio assessment and normalized Lakehouse persistence for Alteryx, Informatica, and Databricks estates.",
  },
  config: {
    version: "2.0",
    logicalId: "00000000-0000-0000-0000-000000000000",
  },
};

const payload = {
  displayName,
  description:
    "Deterministic portfolio assessment and normalized Lakehouse persistence for Alteryx, Informatica, and Databricks estates.",
  definition: {
    format: "ipynb",
    parts: [
      {
        path: "notebook-content.ipynb",
        payload: Buffer.from(`${JSON.stringify(notebook, null, 1)}\n`, "utf8").toString(
          "base64",
        ),
        payloadType: "InlineBase64",
      },
      {
        path: ".platform",
        payload: Buffer.from(`${JSON.stringify(platform, null, 2)}\n`, "utf8").toString(
          "base64",
        ),
        payloadType: "InlineBase64",
      },
    ],
  },
};

await writePayload(options.out, payload, options.force);
console.log(`Created notebook payload '${displayName}' with Lakehouse binding.`);
