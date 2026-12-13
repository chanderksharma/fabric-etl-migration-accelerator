import { UserThrownError } from "@microsoft/fabric-user-data-functions";

export type SourceFamily = "alteryx" | "informatica" | "databricks";

const sourceFamilies = new Set<SourceFamily>(["alteryx", "informatica", "databricks"]);

export function parseSourceFamily(value: string): SourceFamily {
  if (!sourceFamilies.has(value as SourceFamily)) {
    throw new UserThrownError("Choose Alteryx, Informatica, or Databricks.");
  }
  return value as SourceFamily;
}

export function sourceFamilyForFile(fileName: string): SourceFamily | null {
  const extension = fileName.toLowerCase().split(".").at(-1);
  if (["yxmd", "yxmc", "yxwz", "yxzp"].includes(extension ?? "")) return "alteryx";
  if (["xml", "json", "zip"].includes(extension ?? "")) return "informatica";
  if (extension === "xlsx") return "databricks";
  return null;
}

export function validateSourceFamilyFile(fileName: string, sourceFamily: SourceFamily): void {
  const actualFamily = sourceFamilyForFile(fileName);
  if (actualFamily !== sourceFamily) {
    throw new UserThrownError(
      `${fileName} does not match the selected ${sourceFamily} source family.`,
    );
  }
}
