import assert from "node:assert/strict";
import test from "node:test";

import {
  isAssessmentOperator,
  jobHandleKey,
  jobHandleTtlMs,
  requireAssessmentOperator,
  signJobHandle,
  StartRateLimiter,
  verifyJobHandle,
} from "../src/notebook/assessment-auth.js";
import {
  claimConfirmationToken,
  consumedConfirmationsFolder,
  MemoryConsumedTokenStore,
  OneLakeConsumedTokenStore,
} from "../src/deployment/confirmation-replay.js";

const jobId = "33333333-3333-4333-8333-333333333333";
const jti = "44444444-4444-4444-8444-444444444444";
const key = "k".repeat(32);

function secrets(values: Record<string, string>): { getSecret(name: string): string | undefined } {
  return { getSecret: (name: string) => values[name] };
}

test("assessment authorization fails closed and requires an exact caller match", () => {
  assert.equal(isAssessmentOperator("caller-1", undefined), false);
  assert.equal(isAssessmentOperator("caller-1", "caller-10,caller-2"), false);
  assert.equal(requireAssessmentOperator("caller-1", " caller-2 , caller-1 "), "caller-1");
  assert.throws(
    () => requireAssessmentOperator("caller-1", ""),
    /not authorized to run assessments/,
  );
});

test("job handles are bound to the caller, signed, and expire", () => {
  const now = Date.UTC(2026, 0, 1);
  const handle = signJobHandle(jobId, "caller-1", key, now);
  assert.equal(verifyJobHandle(handle, "caller-1", key, now + 1_000), jobId);

  const rejected = /invalid, expired, or belongs to a different caller/;
  assert.throws(() => verifyJobHandle(handle, "caller-2", key, now), rejected);
  assert.throws(() => verifyJobHandle(handle, "caller-1", "x".repeat(32), now), rejected);
  assert.throws(() => verifyJobHandle(handle, "caller-1", key, now + jobHandleTtlMs), rejected);
  assert.throws(() => verifyJobHandle(jobId, "caller-1", key, now), rejected);

  const [prefix, payload, signature] = handle.split(".");
  const forged = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
  forged.sub = "caller-2";
  const tampered = `${prefix}.${Buffer.from(JSON.stringify(forged)).toString("base64url")}.${signature}`;
  assert.throws(() => verifyJobHandle(tampered, "caller-2", key, now), rejected);
  assert.throws(() => signJobHandle("not-a-job", "caller-1", key, now), /job instance ID/);
});

test("the handle key is dedicated or derived from the confirmation key", () => {
  assert.equal(jobHandleKey(secrets({ ASSESSMENT_JOB_HANDLE_KEY: key })), key);
  assert.throws(
    () => jobHandleKey(secrets({ ASSESSMENT_JOB_HANDLE_KEY: "short" })),
    /at least 32 bytes/,
  );
  const derived = jobHandleKey(secrets({ DEPLOYMENT_CONFIRMATION_KEY: key }));
  assert.notEqual(derived, key);
  assert.equal(derived, jobHandleKey(secrets({ DEPLOYMENT_CONFIRMATION_KEY: key })));
  assert.throws(() => jobHandleKey(secrets({})), /ASSESSMENT_JOB_HANDLE_KEY/);
});

test("assessment starts are rate limited per caller in a sliding window", () => {
  let now = 0;
  const limiter = new StartRateLimiter(2, 10 * 60_000, () => now);
  limiter.consume("caller-1");
  limiter.consume("caller-1");
  limiter.consume("caller-2");
  assert.throws(() => limiter.consume("caller-1"), /Too many assessment runs/);
  now += 10 * 60_000 + 1;
  assert.doesNotThrow(() => limiter.consume("caller-1"));
});

test("deployment confirmations are single-use in memory and in OneLake", async () => {
  const memory = new MemoryConsumedTokenStore(() => 0);
  await claimConfirmationToken(jti, 60_000, [memory]);
  await assert.rejects(claimConfirmationToken(jti, 60_000, [memory]), /already used/);
  await assert.rejects(claimConfirmationToken("not-a-uuid", 60_000, [memory]), /invalid/);

  const created = new Set<string>();
  const requests: Array<{ url: string; init?: RequestInit }> = [];
  const fakeOneLake = async (url: string, init?: RequestInit): Promise<Response> => {
    requests.push({ url, init });
    if (url.endsWith("?resource=directory")) return new Response(null, { status: 201 });
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("If-None-Match"), "*");
    if (created.has(url)) return new Response(null, { status: 409 });
    created.add(url);
    return new Response(null, { status: 201 });
  };
  const durable = new OneLakeConsumedTokenStore("https://onelake.example/ws/lh", {}, fakeOneLake);
  // A second function instance has an empty memory store but shares OneLake.
  await claimConfirmationToken(jti, 60_000, [new MemoryConsumedTokenStore(), durable]);
  await assert.rejects(
    claimConfirmationToken(jti, 60_000, [new MemoryConsumedTokenStore(), durable]),
    /already used/,
  );
  assert.ok(
    requests.some(({ url }) =>
      url === `https://onelake.example/ws/lh/${consumedConfirmationsFolder}/${jti}?resource=file`,
    ),
  );

  const failing = new OneLakeConsumedTokenStore(
    "https://onelake.example/ws/lh",
    {},
    async () => new Response(null, { status: 403 }),
  );
  await assert.rejects(failing.claim(jti), /could not record the deployment confirmation/);
});
