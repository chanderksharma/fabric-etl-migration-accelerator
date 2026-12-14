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

const options = parseOptions(process.argv.slice(2), {
  flags: { "--force": "force" },
  values: {
    "--semantic-model-id": "semanticModelId",
    "--display-name": "displayName",
    "--source-dir": "sourceDir",
    "--out": "out",
  },
});
const sourceDir = options.sourceDir
  ? path.resolve(options.sourceDir)
  : path.join(root, "powerbi", "ETL Migration Assessment.Report");
assertGuid("semantic model ID", options.semanticModelId);
requireOut(options.out);

const parts = [];
for (const filePath of await listFiles(sourceDir)) {
  const relativePath = path.relative(sourceDir, filePath).replaceAll("\\", "/");
  if (relativePath === ".pbi" || relativePath.startsWith(".pbi/")) {
    continue;
  }

  let payloadBuffer;
  if (relativePath === "definition.pbir") {
    const pbir = JSON.parse(await readFile(filePath, "utf8"));
    pbir.datasetReference = {
      byConnection: {
        connectionString: `semanticmodelid=${options.semanticModelId}`,
      },
    };
    payloadBuffer = Buffer.from(`${JSON.stringify(pbir, null, 2)}\n`, "utf8");
  } else {
    payloadBuffer = await readFile(filePath);
  }

  parts.push({
    path: relativePath,
    payload: payloadBuffer.toString("base64"),
    payloadType: "InlineBase64",
  });
}

const payload = {
  displayName: options.displayName || "ETL Migration Assessment",
  description:
    "Direct Lake analytical report for governed ETL migration assessment portfolios.",
  definition: {
    format: "PBIR",
    parts,
  },
};

await writePayload(options.out, payload, options.force);
console.log(`Created Power BI report payload with ${parts.length} parts.`);
