import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  assertGuid,
  listFiles,
  parseOptions,
  requireOut,
  writePayload,
} from "./payload-common.mjs";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const sourceDir = path.join(
  root,
  "powerbi",
  "ETL Migration Assessment Model.SemanticModel",
);
const workspaceToken = "__FABRIC_WORKSPACE_ID__";
const lakehouseToken = "__FABRIC_LAKEHOUSE_ID__";

const options = parseOptions(process.argv.slice(2), {
  flags: { "--force": "force", "--no-schema": "noSchema" },
  values: {
    "--workspace-id": "workspaceId",
    "--lakehouse-id": "lakehouseId",
    "--schema-name": "schemaName",
    "--display-name": "displayName",
    "--out": "out",
  },
});
assertGuid("workspace ID", options.workspaceId);
assertGuid("Lakehouse ID", options.lakehouseId);
requireOut(options.out);

const parts = [];
for (const filePath of await listFiles(sourceDir)) {
  const relativePath = path.relative(sourceDir, filePath).replaceAll("\\", "/");
  let content = await readFile(filePath, "utf8");
  content = content
    .replaceAll(workspaceToken, options.workspaceId)
    .replaceAll(lakehouseToken, options.lakehouseId);
  if (relativePath.startsWith("definition/tables/") && relativePath.endsWith(".tmdl")) {
    if (options.noSchema) {
      content = content.replace(/^\t*schemaName:\s*\S+\r?\n/gm, "");
    } else if (options.schemaName) {
      content = content.replace(
        /^(\t*schemaName:\s*)\S+/gm,
        `$1${options.schemaName}`,
      );
    }
  }
  if (content.includes(workspaceToken) || content.includes(lakehouseToken)) {
    throw new Error(`Unresolved deployment token in ${relativePath}`);
  }
  parts.push({
    path: relativePath,
    payload: Buffer.from(content, "utf8").toString("base64"),
    payloadType: "InlineBase64",
  });
}

const payload = {
  displayName: options.displayName || "ETL Migration Assessment Model",
  description:
    "Direct Lake semantic model for governed ETL migration assessment analytics.",
  definition: {
    format: "TMDL",
    parts,
  },
};

await writePayload(options.out, payload, options.force);
console.log(`Created semantic model payload with ${parts.length} parts.`);
