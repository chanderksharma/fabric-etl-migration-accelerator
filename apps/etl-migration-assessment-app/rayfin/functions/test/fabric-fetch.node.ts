import assert from "node:assert/strict";
import test from "node:test";

import { fabricFetch, retryDelayMs } from "../src/http/fabric-fetch.js";
import { fabricRequest } from "../src/http/fabric-rest.js";
import { signJobHandle } from "../src/notebook/assessment-auth.js";
import { getAssessmentStatus } from "../src/notebook/assessment-jobs.js";

async function withFetch(
  handler: (input: string | URL | Request, init?: RequestInit) => Promise<Response>,
  body: () => Promise<void>,
): Promise<void> {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = handler as typeof fetch;
  try {
    await body();
  } finally {
    globalThis.fetch = originalFetch;
  }
}

test("fabricFetch retries throttling and caps Retry-After", async () => {
  const statuses = [429, 503, 200];
  const delays: number[] = [];
  let calls = 0;
  await withFetch(
    async (_input, init) => {
      assert.ok(init?.signal instanceof AbortSignal);
      const status = statuses[calls++];
      return new Response(status === 200 ? "ok" : "busy", {
        status,
        headers: status === 429 ? { "Retry-After": "120" } : {},
      });
    },
    async () => {
      const response = await fabricFetch("https://api.fabric.microsoft.com/v1/x", {}, {
        sleep: async (ms) => {
          delays.push(ms);
        },
      });
      assert.equal(response.status, 200);
    },
  );
  assert.equal(calls, 3);
  assert.deepEqual(delays, [60_000, 2_000]);
});

test("fabricFetch stops after the maximum attempts and does not retry other errors", async () => {
  let calls = 0;
  await withFetch(
    async () => {
      calls++;
      return new Response("busy", { status: 503 });
    },
    async () => {
      const response = await fabricFetch("https://onelake.dfs.fabric.microsoft.com/x", {}, {
        sleep: async () => undefined,
      });
      assert.equal(response.status, 503);
    },
  );
  assert.equal(calls, 4);

  calls = 0;
  await withFetch(
    async () => {
      calls++;
      return new Response("bad", { status: 500 });
    },
    async () => {
      const response = await fabricFetch("https://graph.microsoft.com/v1.0/x");
      assert.equal(response.status, 500);
    },
  );
  assert.equal(calls, 1);
});

test("fabricFetch aborts a request that exceeds its timeout", async () => {
  await withFetch(
    (_input, init) =>
      new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
      }),
    async () => {
      await assert.rejects(
        fabricFetch("https://api.fabric.microsoft.com/v1/x", {}, { timeoutMs: 10 }),
        (error: Error) => error.name === "TimeoutError",
      );
    },
  );
});

test("retryDelayMs accepts HTTP dates and falls back to exponential backoff", () => {
  const now = Date.parse("2026-01-01T00:00:00Z");
  assert.equal(retryDelayMs("Thu, 01 Jan 2026 00:00:05 GMT", 1, 60_000, now), 5_000);
  assert.equal(retryDelayMs("Thu, 01 Jan 2026 01:00:00 GMT", 1, 60_000, now), 60_000);
  assert.equal(retryDelayMs(null, 3), 4_000);
  assert.equal(retryDelayMs("not-a-date", 1), 1_000);
});

function fakeClock() {
  let time = Date.UTC(2026, 0, 1);
  const sleeps: number[] = [];
  return {
    sleeps,
    now: () => time,
    advance: (ms: number) => {
      time += ms;
    },
    sleep: async (ms: number) => {
      sleeps.push(ms);
      time += ms;
    },
  };
}

test("fabricFetch stops retrying when the next wait would pass the deadline", async () => {
  const clock = fakeClock();
  let calls = 0;
  const response = await fabricFetch(
    "https://api.fabric.microsoft.com/v1/x",
    {},
    {
      retryPolicy: "fabric-rest",
      deadlineMs: 60_000,
      sleep: clock.sleep,
      now: clock.now,
      fetch: async () => {
        calls++;
        return new Response("busy", { status: 503, headers: { "Retry-After": "30" } });
      },
    },
  );
  assert.equal(response.status, 503);
  assert.equal(await response.text(), "busy");
  assert.equal(calls, 2);
  assert.deepEqual(clock.sleeps, [30_000]);
});

test("fabricFetch clips each attempt timeout to the remaining deadline", async () => {
  const started = Date.now();
  await assert.rejects(
    fabricFetch(
      "https://api.fabric.microsoft.com/v1/x",
      {},
      {
        timeoutMs: 30_000,
        deadlineMs: 20,
        fetch: (_url, init) =>
          new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener("abort", () => reject(init.signal?.reason));
          }),
      },
    ),
    (error: Error) => error.name === "TimeoutError",
  );
  assert.ok(Date.now() - started < 5_000);
});

test("fabricRequest raises the last error when retries would pass the deadline", async () => {
  const clock = fakeClock();
  let calls = 0;
  await assert.rejects(
    fabricRequest("GET", "https://api.fabric.microsoft.com/v1/workspaces", {
      token: "deadline-token",
      skillName: "deadline-test",
      maxAttempts: 3,
      deadlineMs: 10_000,
      sleep: clock.sleep,
      now: clock.now,
      fetch: async () => {
        calls++;
        clock.advance(1_000);
        return new Response("throttled", { status: 429, headers: { "Retry-After": "5" } });
      },
    }),
    /Fabric request failed \(429\): throttled/,
  );
  // 0s: attempt 1 (1s), wait 5s, 6s: attempt 2 (1s), a 5s wait would end at 12s > 10s.
  assert.equal(calls, 2);
  assert.deepEqual(clock.sleeps, [5_000]);
});

test("fabricRequest stops polling an operation at the deadline", async () => {
  const clock = fakeClock();
  const statuses: number[] = [];
  await assert.rejects(
    fabricRequest("POST", "https://api.fabric.microsoft.com/v1/workspaces/ws-1/items", {
      token: "deadline-token",
      skillName: "deadline-test",
      deadlineMs: 50_000,
      sleep: clock.sleep,
      now: clock.now,
      fetch: async (url) => {
        if (url.endsWith("/items")) {
          statuses.push(202);
          return new Response(null, {
            status: 202,
            headers: { Location: "/v1/operations/op-1", "Retry-After": "20" },
          });
        }
        statuses.push(200);
        return Response.json({ status: "Running" });
      },
    }),
    /Fabric operation did not finish within the deadline in status 'Running'/,
  );
  assert.deepEqual(statuses, [202, 200, 200]);
  assert.deepEqual(clock.sleeps, [20_000, 20_000]);
});

test("notebook status reads give up instead of waiting past their deadline", async () => {
  const key = "k".repeat(32);
  const ctx = {
    user: { id: "caller-1" },
    Tokens: { Fabric: "fabric-token", Storage: "storage-token" },
    getSecret: (name: string) =>
      ({
        ASSESSMENT_JOB_HANDLE_KEY: key,
        FABRIC_WORKSPACE_ID: "11111111-1111-4111-8111-111111111111",
        FABRIC_NOTEBOOK_ID: "22222222-2222-4222-8222-222222222222",
      })[name],
  };
  const handle = signJobHandle("33333333-3333-4333-8333-333333333333", "caller-1", key);
  let calls = 0;
  const originalError = console.error;
  console.error = () => undefined;
  try {
    await withFetch(
      async (_input, init) => {
        calls++;
        assert.equal(init?.redirect, "manual");
        return new Response("throttled", { status: 429, headers: { "Retry-After": "60" } });
      },
      async () => {
        await assert.rejects(
          getAssessmentStatus(handle, ctx),
          /Fabric could not read the notebook run \(HTTP 429\)/,
        );
      },
    );
  } finally {
    console.error = originalError;
  }
  assert.equal(calls, 1);
});
