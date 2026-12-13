import assert from "node:assert/strict";
import test from "node:test";

import {
  isDeploymentOperator,
  requireDeploymentOperator,
  requireMatchingDeploymentOperator,
} from "../src/deployment/deployment-auth.js";

test("deployment authorization fails closed when the allowlist is missing", () => {
  assert.equal(isDeploymentOperator("caller-1", undefined), false);
  assert.throws(
    () => requireDeploymentOperator("caller-1", undefined),
    /not authorized to dispatch deployments/,
  );
});

test("deployment authorization requires an exact caller identity match", () => {
  assert.equal(isDeploymentOperator("caller-1", "caller-10, caller-2"), false);
  assert.equal(isDeploymentOperator("caller-1", "caller-1, caller-2"), true);
  assert.equal(requireDeploymentOperator("caller-1", "caller-1"), "caller-1");
});

test("a signed confirmation cannot cross caller identities", () => {
  assert.doesNotThrow(() =>
    requireMatchingDeploymentOperator("caller-1", "caller-1"),
  );
  assert.throws(
    () => requireMatchingDeploymentOperator("caller-1", "caller-2"),
    /belongs to a different Fabric App identity/,
  );
});
