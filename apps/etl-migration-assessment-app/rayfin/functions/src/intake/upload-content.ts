import { UserThrownError } from "@microsoft/fabric-user-data-functions";

export const maxUploadBytes = 10 * 1024 * 1024;
export const maxBatchBytes = 100 * 1024 * 1024;
export const maxBatchFiles = 100;
const maxUploadBase64Length = Math.ceil(maxUploadBytes / 3) * 4;

export function decodeUploadContent(contentBase64: string): Buffer {
  // Bound the input before running the regex or allocating the decoded buffer.
  if (contentBase64.length > maxUploadBase64Length) {
    throw new UserThrownError("Each workflow file must be between 1 byte and 10 MiB.");
  }
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(contentBase64)) {
    throw new UserThrownError("The uploaded file content is not valid base64.");
  }
  const bytes = Buffer.from(contentBase64, "base64");
  if (bytes.length === 0 || bytes.length > maxUploadBytes) {
    throw new UserThrownError("Each workflow file must be between 1 byte and 10 MiB.");
  }
  return bytes;
}

/**
 * Reject content whose leading bytes do not match the file extension: ZIP
 * containers (.zip, .yxzp, .xlsx) must start with a local file header, XML
 * workflows with `<`, and JSON exports with `{` or `[`.
 */
export function validateFileSignature(fileName: string, bytes: Uint8Array): void {
  const extension = fileName.toLowerCase().split(".").at(-1) ?? "";
  let valid: boolean;
  if (["zip", "yxzp", "xlsx"].includes(extension)) {
    valid =
      bytes.length >= 4 &&
      bytes[0] === 0x50 &&
      bytes[1] === 0x4b &&
      bytes[2] === 0x03 &&
      bytes[3] === 0x04;
  } else if (["xml", "yxmd", "yxmc", "yxwz"].includes(extension)) {
    valid = firstTextCharacter(bytes) === "<";
  } else if (extension === "json") {
    const first = firstTextCharacter(bytes);
    valid = first === "{" || first === "[";
  } else {
    valid = false;
  }
  if (!valid) {
    throw new UserThrownError(`${fileName} content does not match its file type.`);
  }
}

function firstTextCharacter(bytes: Uint8Array): string | null {
  let index = 0;
  let step = 1;
  let offset = 0;
  if (bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) {
    index = 3;
  } else if (bytes[0] === 0xff && bytes[1] === 0xfe) {
    index = 2;
    step = 2;
  } else if (bytes[0] === 0xfe && bytes[1] === 0xff) {
    index = 2;
    step = 2;
    offset = 1;
  }
  const limit = Math.min(bytes.length, index + 4_096);
  for (; index + offset < limit; index += step) {
    if (step === 2 && bytes[index + 1 - offset] !== 0) return null;
    const character = String.fromCharCode(bytes[index + offset]);
    if (!/\s/.test(character)) return character;
  }
  return null;
}
