// Helpers shared by the build-*-payload.mjs Fabric item definition builders.
import { readdir, writeFile } from "node:fs/promises";
import path from "node:path";

const guidPattern =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

/**
 * Parse `--name value` options and boolean `--flag` switches.
 * `flags` and `values` map each command-line name to its result key.
 */
export function parseOptions(args, { flags = {}, values = {} }) {
  const result = Object.fromEntries(Object.values(flags).map((key) => [key, false]));
  for (let index = 0; index < args.length; index += 1) {
    const name = args[index];
    if (Object.hasOwn(flags, name)) {
      result[flags[name]] = true;
      continue;
    }
    const value = args[index + 1];
    if (!name?.startsWith("--") || value === undefined) {
      throw new Error(`Invalid argument sequence near ${name ?? "<end>"}`);
    }
    index += 1;
    if (!Object.hasOwn(values, name)) {
      throw new Error(`Unsupported option: ${name}`);
    }
    result[values[name]] = value;
  }
  return result;
}

export function assertGuid(label, value) {
  if (!guidPattern.test(value ?? "")) {
    throw new Error(`Provide a valid ${label}.`);
  }
}

export function requireOut(out) {
  if (!out) {
    throw new Error("Provide --out <path> for the generated deployment payload.");
  }
}

/** Every file below `directory`, depth first in name order. */
export async function listFiles(directory) {
  const entries = await readdir(directory, { withFileTypes: true });
  const files = [];
  for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      files.push(...(await listFiles(entryPath)));
    } else if (entry.isFile()) {
      files.push(entryPath);
    }
  }
  return files;
}

/** Write the payload JSON; refuse to overwrite an existing file unless `force` is set. */
export async function writePayload(out, payload, force) {
  await writeFile(path.resolve(out), `${JSON.stringify(payload, null, 2)}\n`, {
    encoding: "utf8",
    flag: force ? "w" : "wx",
  });
}
