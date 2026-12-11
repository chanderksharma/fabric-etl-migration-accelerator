import { useMemo, useState, type ReactNode } from "react";

import { BusinessFilterContext } from "@/hooks/business-filter.context";
import { useAssessmentRunContext } from "@/hooks/assessment-run.context";
import { useQueryRecords } from "@/hooks/use-query-records";
import * as workflowRegister from "@/queries/workflows/register";

export function BusinessFilterProvider({ children }: { children: ReactNode }) {
  const { activeRunId } = useAssessmentRunContext();
  const { records } = useQueryRecords(workflowRegister);
  const [selectedDomain, setSelectedDomain] = useState({
    runId: activeRunId,
    value: "",
  });
  const [selectedOwner, setSelectedOwner] = useState({
    runId: activeRunId,
    value: "",
  });
  const domains = useMemo(
    () => sortedValues(records.map((record) => record.BusinessDomain)),
    [records],
  );
  const owners = useMemo(
    () => sortedValues(records.map((record) => record.BusinessOwner)),
    [records],
  );

  const businessDomain =
    selectedDomain.runId === activeRunId &&
    domains.includes(selectedDomain.value)
      ? selectedDomain.value
      : "";
  const businessOwner =
    selectedOwner.runId === activeRunId && owners.includes(selectedOwner.value)
      ? selectedOwner.value
      : "";

  const value = useMemo(
    () => ({
      businessDomain,
      businessOwner,
      domains,
      owners,
      setBusinessDomain: (nextValue: string) =>
        setSelectedDomain({ runId: activeRunId, value: nextValue }),
      setBusinessOwner: (nextValue: string) =>
        setSelectedOwner({ runId: activeRunId, value: nextValue }),
    }),
    [activeRunId, businessDomain, businessOwner, domains, owners],
  );

  return (
    <BusinessFilterContext.Provider value={value}>
      {children}
    </BusinessFilterContext.Provider>
  );
}

function sortedValues(values: unknown[]): string[] {
  return [...new Set(values.map((value) => String(value ?? "")).filter(Boolean))]
    .sort((left, right) => left.localeCompare(right));
}
