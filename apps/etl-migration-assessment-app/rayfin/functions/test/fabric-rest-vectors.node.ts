/**
 * Replays the language-neutral Fabric REST vectors
 * (tests/fixtures/characterization/fabric-rest-sequences.json, see
 * docs/Architecture/fabric-rest-client-contract.md) against `fabricRequest`, with an
 * injected fetch, sleep and clock. tests/test_fabric_rest_vectors.py replays the same
 * file against the PowerShell and Python clients.
 */
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { FabricRestError, fabricRequest } from "../src/http/fabric-rest.js";

interface VectorResponse {
  status: number;
  headers: Record<string, string>;
  body?: string | null;
  repeat?: number;
}

interface Vector {
  name: string;
  now?: string;
  request: { method: string; uri: string; fetch_result?: boolean; no_lro_poll?: boolean };
  responses: VectorResponse[];
  expected: {
    outcome: "success" | "error";
    request_count: number;
    error_contains?: string;
    error_not_contains?: string;
    total_sleep_seconds?: number;
    sleep_seconds?: number[];
    request_uris?: string[];
    result?: unknown;
  };
}

const vectorFile = join("tests", "fixtures", "characterization", "fabric-rest-sequences.json");
const allowedPrefix = "https://api.fabric.microsoft.com/";
const token = "vector-token";
const skillName = "vector-skill";

/**
 * Vectors the TypeScript client intentionally does not replay, with the reason.
 * Every divergence must also be listed in the contract's per-language table.
 */
const notApplicable = new Map<string, string>();

function findVectorsPath(): string {
  if (process.env.FABRIC_REST_VECTORS) return resolve(process.env.FABRIC_REST_VECTORS);
  let directory = dirname(fileURLToPath(import.meta.url));
  for (;;) {
    const candidate = join(directory, vectorFile);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(directory);
    assert.notEqual(parent, directory, `Could not find ${vectorFile} above the test directory`);
    directory = parent;
  }
}

const vectors = (JSON.parse(readFileSync(findVectorsPath(), "utf8")) as { vectors: Vector[] })
  .vectors;

const bodylessStatuses = new Set([101, 103, 204, 205, 304]);

async function replay(vector: Vector) {
  const queue = vector.responses.flatMap((response) =>
    Array.from({ length: response.repeat ?? 1 }, () => response),
  );
  const uris: string[] = [];
  const sleeps: number[] = [];
  const violations: string[] = [];
  const pinned = vector.now === undefined ? undefined : Date.parse(vector.now);

  const fakeFetch = async (url: string, init: RequestInit): Promise<Response> => {
    uris.push(url);
    const headers = (init.headers ?? {}) as Record<string, string>;
    if (headers.Authorization !== `Bearer ${token}`) violations.push("Authorization header missing");
    if (headers["x-ms-fabric-skill"] !== skillName) violations.push("x-ms-fabric-skill header missing");
    if (init.redirect !== "manual") violations.push(`redirect=${String(init.redirect)}`);
    if (!(init.signal instanceof AbortSignal)) violations.push("timeout signal missing");
    const next = queue.shift();
    if (!next) throw new Error(`Vector responses exhausted at request ${uris.length}: ${url}`);
    const body = bodylessStatuses.has(next.status) ? null : (next.body ?? "");
    return new Response(body, { status: next.status, headers: next.headers });
  };

  let outcome: "success" | "error" = "success";
  let error: string | undefined;
  let result: unknown;
  try {
    result = await fabricRequest(vector.request.method, vector.request.uri, {
      token,
      skillName,
      pollLro: !vector.request.no_lro_poll,
      fetchResult: Boolean(vector.request.fetch_result),
      fetch: fakeFetch,
      sleep: async (ms) => {
        assert.equal(ms % 1_000, 0, `sleep of ${ms} ms is not whole seconds`);
        sleeps.push(ms / 1_000);
      },
      now: pinned === undefined ? Date.now : () => pinned,
    });
  } catch (reason) {
    assert.ok(reason instanceof FabricRestError, String(reason));
    outcome = "error";
    error = reason.message;
  }
  return { outcome, error, result, uris, sleeps, violations };
}

test("the shared Fabric REST vectors are loaded", () => {
  assert.ok(vectors.length > 0);
  for (const name of notApplicable.keys()) {
    assert.ok(
      vectors.some((vector) => vector.name === name),
      `not-applicable vector ${name} no longer exists`,
    );
  }
});

for (const vector of vectors) {
  const skip = notApplicable.get(vector.name);
  test(`fabric REST vector: ${vector.name}`, { skip }, async () => {
    const previousOverride = process.env.FABRIC_SKILL_TELEMETRY_OVERRIDE;
    delete process.env.FABRIC_SKILL_TELEMETRY_OVERRIDE;
    try {
      const actual = await replay(vector);
      const expected = vector.expected;

      assert.deepEqual(actual.violations, []);
      assert.ok(actual.uris.every((uri) => uri.startsWith(allowedPrefix)), actual.uris.join(", "));
      assert.equal(actual.outcome, expected.outcome, actual.error);
      assert.equal(actual.uris.length, expected.request_count);
      if (expected.outcome === "error") {
        assert.ok(
          actual.error?.includes(expected.error_contains ?? ""),
          `${actual.error} does not contain ${expected.error_contains}`,
        );
        if (expected.error_not_contains !== undefined) {
          assert.ok(!actual.error?.includes(expected.error_not_contains), actual.error);
        }
      } else {
        assert.equal(actual.error, undefined);
      }
      if (expected.total_sleep_seconds !== undefined) {
        assert.equal(
          actual.sleeps.reduce((total, seconds) => total + seconds, 0),
          expected.total_sleep_seconds,
        );
      }
      if (expected.sleep_seconds !== undefined) {
        assert.deepEqual(actual.sleeps, expected.sleep_seconds);
      }
      if (expected.request_uris !== undefined) {
        assert.deepEqual(actual.uris, expected.request_uris);
      }
      if ("result" in expected) {
        assert.deepEqual(actual.result, expected.result);
      }
    } finally {
      if (previousOverride !== undefined) {
        process.env.FABRIC_SKILL_TELEMETRY_OVERRIDE = previousOverride;
      }
    }
  });
}
