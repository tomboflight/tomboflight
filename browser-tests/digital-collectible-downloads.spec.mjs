import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:8000";
const project = "fixture-project";
const base = `/projects/${project}/delivery`;
const metadata = {
  project_id: project,
  public_token_id: "TOL-2026-000101-V02",
  metadata_uri: "https://metadata.example.invalid/v1/tokens/TOL-2026-000101-V02.json",
};
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>';

async function openCollectible(page, { denied = false, minted = true } = {}) {
  const requests = [];
  await page.addInitScript((origin) => {
    window.TOL_CONFIG = { API_BASE_URL: origin };
    sessionStorage.setItem("tol_access_token", "fixture-session");
  }, api);
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === "http://127.0.0.1:4173") return route.continue();
    if (url.origin !== api) return route.abort();
    const headers = {
      "Access-Control-Allow-Origin": "http://127.0.0.1:4173",
      "Access-Control-Allow-Credentials": "true",
      "Access-Control-Allow-Headers": "Authorization, Content-Type",
      "Access-Control-Allow-Methods": "GET, OPTIONS",
    };
    const json = (data, status = 200) => route.fulfill({ headers, status, json: data });
    if (request.method() === "OPTIONS") return route.fulfill({ headers, status: 204 });
    if (url.pathname === "/auth/me") return json({ id: "fixture", role: "user", active_project_id: project });
    if (url.pathname === "/orders/my-orders") return json([]);
    if (url.pathname === "/users/me/workspace-context") {
      return json({
        status: "active", workspace: { project_id: project, lane: "household" },
        package: { code: "legacy_plus", lane: "household", status: "paid" },
      });
    }
    if (url.pathname === `/projects/${project}/digital-collectible`) {
      return json({ ...metadata, is_minted: minted, has_poster: true, has_metadata: minted, order_status: "paid" });
    }
    if (url.pathname.startsWith(base + "/")) {
      requests.push([request.method(), request.url(), request.headers().authorization]);
      if (denied) return json({ detail: "private server error" }, 403);
      if (url.pathname === base + "/metadata") return json(metadata);
      if (url.pathname === base + "/poster") {
        return route.fulfill({ headers, contentType: "image/svg+xml", body: svg });
      }
    }
    return json({});
  });
  await page.goto(`/digital-collectible.html?project_id=${project}`, { waitUntil: "networkidle" });
  return requests;
}

test("collectible downloads use authenticated API requests and save the correct files in place", async ({ page }) => {
  const requests = await openCollectible(page);
  const initialUrl = page.url();
  for (const [label, name] of [["Download Poster", "poster.svg"], ["Download Metadata JSON", "metadata.json"]]) {
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.getByRole("button", { name: label }).click(),
    ]);
    expect(download.suggestedFilename()).toBe(name);
    const bytes = await readFile(await download.path(), "utf8");
    if (name === "poster.svg") expect(bytes).toBe(svg);
    else expect(JSON.parse(bytes)).toEqual(metadata);
  }
  expect(requests).toEqual([
    ["GET", api + base + "/poster?attachment=true", "Bearer fixture-session"],
    ["GET", api + base + "/metadata", "Bearer fixture-session"],
  ]);
  expect(page.url()).toBe(initialUrl);
  expect(page.context().pages()).toHaveLength(1);
});

test("denied downloads stay on the authenticated page without exposing server details", async ({ page }) => {
  const files = [];
  page.on("download", (download) => files.push(download));
  const requests = await openCollectible(page, { denied: true });
  const initialUrl = page.url();
  for (const label of ["Download Poster", "Download Metadata JSON"]) {
    const button = page.getByRole("button", { name: label });
    await button.click();
    await expect(button).toBeEnabled();
    await expect(page.locator("[data-delivery-download-status]")).toContainText("Download unavailable");
  }
  expect(requests).toHaveLength(2);
  expect(files).toHaveLength(0);
  expect(page.url()).toBe(initialUrl);
  await expect(page.getByText("private server error")).toHaveCount(0);
});

test("a pending mint cannot expose a draft poster download", async ({ page }) => {
  const requests = await openCollectible(page, { minted: false });
  await expect(page.locator("[data-delivery-unavailable-note]")).toBeVisible();
  await expect(page.locator("[data-delivery-btn-poster]")).toBeHidden();
  await expect(page.locator("[data-delivery-btn-metadata]")).toBeHidden();
  expect(requests).toHaveLength(0);
});
