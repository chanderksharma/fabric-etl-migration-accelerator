import { UserThrownError } from "@microsoft/fabric-user-data-functions";

export const allowedFileName = /\.(yxmd|yxmc|yxwz|yxzp|xml|zip|json|xlsx)$/i;
export const allowedFolder = /^[a-z0-9][a-z0-9-]{0,63}$/;

export function isSafePathSegment(value: string): boolean {
  return (
    value.length > 0 &&
    value.length <= 200 &&
    value.trim() === value &&
    ![...value].some((character) => character.charCodeAt(0) < 32) &&
    !/["<>:\\|?*]/.test(value)
  );
}

export function parseRelativeFilePath(value: string): string {
  const normalized = parseRelativePath(value);
  const fileName = normalized.split("/").at(-1);
  if (!fileName || !allowedFileName.test(fileName)) {
    throw new UserThrownError("The relative upload path must end with a supported file.");
  }
  return normalized;
}

export function parseRelativePath(value: string): string {
  const normalized = value.trim().replaceAll("\\", "/");
  if (!normalized || normalized.length > 512 || normalized.startsWith("/")) {
    throw new UserThrownError("The relative upload path is invalid.");
  }
  const segments = normalized.split("/");
  if (
    segments.some(
      (segment) =>
        !segment ||
        segment === "." ||
        segment === ".." ||
        !isSafePathSegment(segment),
    )
  ) {
    throw new UserThrownError("The relative upload path contains an invalid segment.");
  }
  return segments.join("/");
}

export function parseInputPath(value: string): string {
  const normalized = value.trim().replaceAll("\\", "/").replace(/^Files\//i, "");
  if (!normalized || normalized.length > 512 || normalized.startsWith("/")) {
    throw new UserThrownError("Enter a path relative to the Lakehouse Files root.");
  }
  const segments = normalized.split("/");
  if (
    segments.some(
      (segment) =>
        !segment ||
        segment === "." ||
        segment === ".." ||
        !isSafePathSegment(segment),
    )
  ) {
    throw new UserThrownError("The Lakehouse path contains an invalid segment.");
  }
  return segments.join("/");
}

export function encodePath(value: string): string {
  return value.split("/").map(encodeURIComponent).join("/");
}
