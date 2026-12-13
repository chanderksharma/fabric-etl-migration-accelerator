import { useEffect, useState } from "react";

import type { DeploymentConfiguration } from "@/lib/deployment-targets";
import { errorMessage } from "@/lib/job-status";
import { getRayfinClient } from "@/lib/rayfin-client";

/** Fetches server-side deployment authorization and provider secret status once on mount. */
export function useDeploymentConfiguration() {
  const [configuration, setConfiguration] = useState<DeploymentConfiguration>();
  const [configurationError, setConfigurationError] = useState("");

  useEffect(() => {
    let cancelled = false;
    void getRayfinClient().functions.getDeploymentConfiguration
      .invoke(undefined, { timeoutMs: 120_000 })
      .then((value) => {
        if (!cancelled) setConfiguration(value);
      })
      .catch((reason) => {
        if (!cancelled) {
          setConfigurationError(errorMessage(reason));
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return { configuration, configurationError };
}
