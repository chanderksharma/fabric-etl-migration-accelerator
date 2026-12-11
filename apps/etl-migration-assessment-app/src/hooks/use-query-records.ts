import { useMemo } from "react";

import type { QueryDefinition } from "@/components/semantic-visuals";
import { useSemanticModelQuery } from "@/hooks/use-semantic-model-query";
import { toDataTable } from "@/lib/to-data-table";

export type QueryRecord = Record<string, unknown>;

export function useQueryRecords(definition: QueryDefinition) {
  const result = useSemanticModelQuery(definition);
  const { records, truncated } = useMemo(() => {
    if (result.data?.status !== "success") {
      return { records: [], truncated: false };
    }
    const table = toDataTable(result.data.table, definition.columnMetadata);
    const mapped = table.rows.map((row) =>
      Object.fromEntries(table.columns.map((column, index) => [column.name, row[index]])),
    );
    const truncated = definition.rowLimit !== undefined && mapped.length > definition.rowLimit;
    return {
      records: truncated ? mapped.slice(0, definition.rowLimit) : mapped,
      truncated,
    };
  }, [definition, result.data]);

  return { ...result, records, truncated, rowLimit: definition.rowLimit };
}
