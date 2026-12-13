import { UserThrownError } from "@microsoft/fabric-user-data-functions";

import { responseError } from "../http/errors.js";
import { fabricFetch } from "../http/fabric-fetch.js";
import { isRecord } from "../validation/common.js";
import { encodePath, parseRelativePath } from "../validation/paths.js";

export function validateSharePointUrl(value: string): string {
  const normalized = value.trim();
  let url: URL;
  try {
    url = new URL(normalized);
  } catch {
    throw new UserThrownError("Enter a valid SharePoint folder URL.");
  }
  if (
    normalized.length > 2_048 ||
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    !url.hostname.toLowerCase().endsWith(".sharepoint.com")
  ) {
    throw new UserThrownError("Use an HTTPS folder URL on your SharePoint tenant.");
  }
  return normalized;
}

export async function resolveSharePointFolder(
  folderUrl: string,
  graphHeaders: Record<string, string>,
): Promise<{ rootItem: Record<string, unknown>; driveId: string }> {
  const parsed = new URL(folderUrl);
  const requestedPath = parsed.searchParams.get("id") || parsed.pathname;
  const decodedPath = decodeURIComponent(requestedPath);
  const decodedSegments = decodedPath
    .split("/")
    .filter(Boolean);
  const siteIndex = decodedSegments.findIndex(
    (segment) =>
      segment.toLowerCase() === "sites" || segment.toLowerCase() === "teams",
  );
  if (siteIndex >= 0 && !decodedSegments[siteIndex + 1]) {
    throw new UserThrownError("The SharePoint site URL is incomplete.");
  }
  if (
    siteIndex < 0 &&
    decodedSegments.some((segment) => segment.startsWith(":"))
  ) {
    throw new UserThrownError(
      "Use a direct SharePoint folder address, not a sharing link.",
    );
  }
  const sitePath =
    siteIndex >= 0
      ? decodedSegments.slice(siteIndex, siteIndex + 2).join("/")
      : "";
  const siteUrl = sitePath
    ? `https://graph.microsoft.com/v1.0/sites/${encodeURIComponent(parsed.hostname)}` +
      `:/${encodePath(sitePath)}?$select=id,webUrl`
    : `https://graph.microsoft.com/v1.0/sites/${encodeURIComponent(parsed.hostname)}` +
      "?$select=id,webUrl";
  const site = await graphJson(siteUrl, graphHeaders);
  const siteId = graphText(site, "id", "Microsoft Graph did not return the site ID.");
  const drives = await graphJson(
    `https://graph.microsoft.com/v1.0/sites/${encodeURIComponent(siteId)}` +
      "/drives?$select=id,name,webUrl",
    graphHeaders,
  );
  if (!Array.isArray(drives.value)) {
    throw new UserThrownError("Microsoft Graph returned an invalid document library list.");
  }
  const normalizedFolderPath = decodedPath
    .replace(/\/+$/, "")
    .toLowerCase();
  const matchingDrive = drives.value
    .filter(isRecord)
    .map((drive) => ({
      drive,
      path:
        typeof drive.webUrl === "string"
          ? decodeURIComponent(new URL(drive.webUrl).pathname)
              .replace(/\/+$/, "")
              .toLowerCase()
          : "",
    }))
    .filter(
      ({ path }) =>
        path &&
        (normalizedFolderPath === path ||
          normalizedFolderPath.startsWith(`${path}/`)),
    )
    .sort((left, right) => right.path.length - left.path.length)[0];
  if (!matchingDrive) {
    throw new UserThrownError(
      "The SharePoint folder URL does not match an accessible document library.",
    );
  }
  const driveId = graphText(
    matchingDrive.drive,
    "id",
    "Microsoft Graph did not return the document library ID.",
  );
  const relativePath = decodedPath
    .replace(/\/+$/, "")
    .slice(matchingDrive.path.length)
    .replace(/^\/+/, "");
  const itemUrl = relativePath
    ? `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
      `/root:/${encodePath(relativePath)}?$select=id,name,folder,parentReference`
    : `https://graph.microsoft.com/v1.0/drives/${encodeURIComponent(driveId)}` +
      "/root?$select=id,name,folder,parentReference";
  const rootItem = await graphJson(itemUrl, graphHeaders);
  return { rootItem, driveId };
}

/**
 * Download drive item content. Graph answers `/content` with a redirect to a
 * pre-authenticated URL, which is fetched without the Graph bearer token so
 * the token is never sent to the download host.
 */
export async function downloadGraphContent(
  contentUrl: string,
  graphHeaders: Record<string, string>,
  relativePath: string,
): Promise<Buffer> {
  let response = await fabricFetch(contentUrl, {
    headers: graphHeaders,
    redirect: "manual",
  });
  if (response.status >= 300 && response.status < 400) {
    const location = response.headers.get("Location");
    await response.body?.cancel().catch(() => undefined);
    let downloadUrl: URL;
    try {
      downloadUrl = new URL(location ?? "");
    } catch {
      throw new UserThrownError(
        `Microsoft Graph returned an invalid download location for ${relativePath}.`,
      );
    }
    if (downloadUrl.protocol !== "https:" || downloadUrl.username || downloadUrl.password) {
      throw new UserThrownError(
        `Microsoft Graph returned an untrusted download location for ${relativePath}.`,
      );
    }
    response = await fabricFetch(downloadUrl.toString(), { redirect: "error" });
  }
  if (!response.ok) {
    throw await responseError(`Microsoft Graph could not download ${relativePath}`, response);
  }
  return Buffer.from(await response.arrayBuffer());
}

export function parseGraphRelativePath(parent: string, name: string): string {
  return parseRelativePath(parent ? `${parent}/${name}` : name);
}

export function remoteGraphItem(item: Record<string, unknown>): Record<string, unknown> {
  return isRecord(item.remoteItem) ? item.remoteItem : item;
}

export function graphText(
  item: Record<string, unknown>,
  key: string,
  message: string,
): string {
  const value = item[key];
  if (typeof value !== "string" || !value) {
    throw new UserThrownError(message);
  }
  return value;
}

export async function graphJson(
  url: string,
  headers: Record<string, string>,
): Promise<Record<string, unknown>> {
  const response = await fabricFetch(url, { headers });
  if (!response.ok) {
    throw await responseError("Microsoft Graph could not read the SharePoint folder", response);
  }
  const payload: unknown = await response.json();
  if (!isRecord(payload)) {
    throw new UserThrownError("Microsoft Graph returned an invalid response.");
  }
  return payload;
}
