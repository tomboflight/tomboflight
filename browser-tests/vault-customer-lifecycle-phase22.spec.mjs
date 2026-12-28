import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";


const CUSTOMER = {
  id: "vault-customer-1",
  _id: "vault-customer-1",
  email: "vault.customer@tomboflight.test",
  full_name: "Vault Customer",
  role: "user",
  status: "active",
};

const ONE_PIXEL_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
  "base64",
);


async function seedCustomerSession(page) {
  await page.addInitScript((user) => {
    localStorage.setItem("tol_access_token", "vault-phase22-token");
    localStorage.setItem("tol_user", JSON.stringify(user));
    localStorage.setItem("tol_api_base_url", window.location.origin);
  }, CUSTOMER);
}


async function installVaultRoutes(page) {
  let deleted = false;
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    const json = (payload, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(payload),
      });

    if (path === "/health") return json({ status: "ok", ready: true });
    if (method === "GET" && path === "/auth/me") return json(CUSTOMER);
    if (method === "GET" && path === "/orders/my-orders") return json([]);
    if (method === "GET" && path === "/users/me/workspace-context") {
      return json({
        status: "active",
        workspace: {
          project_id: "project-vault-1",
          project_name: "Vault Family Project",
          family_id: "family-vault-1",
          lane: "household",
        },
        package: {
          code: "legacy_plus",
          display_name: "Legacy Plus",
          lane: "household",
          status: "active",
        },
        entitlements: {
          package_code: "legacy_plus",
          package_lane: "household",
          can_use_personal_vault: true,
          can_use_household_vault: true,
          can_use_future_message_vault: true,
          can_use_scheduled_reveal: true,
        },
      });
    }
    if (method === "GET" && path === "/families/") {
      return json([{ _id: "family-vault-1", family_name: "Vault Family" }]);
    }
    if (method === "GET" && path === "/families/family-vault-1/graph") {
      return json({
        members: [
          { _id: "member-vault-1", first_name: "Avery", last_name: "Vault" },
        ],
      });
    }
    if (method === "GET" && path === "/uploads/vault/family/family-vault-1") {
      return json({
        family_id: "family-vault-1",
        count: deleted ? 0 : 1,
        items: deleted
          ? []
          : [
              {
                id: "upload-vault-photo-2",
                member_id: "member-vault-1",
                original_filename: "family-photo.png",
                category: "private_media",
                asset_type: "vault_photo",
                privacy_scope: "private_to_owner",
                content_type: "image/png",
                size_bytes: 128,
                uploaded_by: "Vault Customer",
                created_at: "2026-08-29T12:00:00Z",
                scan_status: "clean",
                release_state: "released",
                version: 2,
                root_upload_id: "upload-vault-photo-1",
                is_current_version: true,
                permissions: {
                  can_preview: true,
                  can_download: true,
                  can_replace: true,
                  can_delete: true,
                  can_change_privacy: true,
                  can_manage: true,
                },
              },
            ],
      });
    }
    if (method === "GET" && path === "/uploads/upload-vault-photo-2/preview") {
      expect(request.headers().authorization).toBe("Bearer vault-phase22-token");
      return route.fulfill({ status: 200, contentType: "image/png", body: ONE_PIXEL_PNG });
    }
    if (method === "GET" && path === "/uploads/upload-vault-photo-2/versions") {
      return json({
        root_upload_id: "upload-vault-photo-1",
        count: 2,
        versions: [
          {
            id: "upload-vault-photo-2",
            version: 2,
            is_current_version: true,
            original_filename: "family-photo.png",
            created_at: "2026-08-29T12:00:00Z",
            scan_status: "clean",
          },
          {
            id: "upload-vault-photo-1",
            version: 1,
            is_current_version: false,
            original_filename: "family-photo-old.png",
            created_at: "2026-08-28T12:00:00Z",
            scan_status: "clean",
          },
        ],
      });
    }
    if (method === "DELETE" && path === "/uploads/upload-vault-photo-2") {
      deleted = true;
      return route.fulfill({ status: 204, body: "" });
    }
    if (method === "POST" && path === "/auth/logout") return json({ ok: true });

    if (
      path.startsWith("/auth/") ||
      path.startsWith("/orders/") ||
      path.startsWith("/users/") ||
      path.startsWith("/workspace-access/") ||
      path.startsWith("/project-entitlements/") ||
      path.startsWith("/projects/") ||
      path.startsWith("/intake-submissions/")
    ) {
      return json({ items: [] });
    }
    return route.continue();
  });
}


test("customer securely previews, versions, and deletes a Vault photo", async ({ page }) => {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  await page.goto("/vault-upload.html?family_id=family-vault-1", {
    waitUntil: "networkidle",
  });

  await page.locator("[data-vault-list-member]").selectOption("member-vault-1");
  await page.locator("[data-vault-load-uploads]").click();

  const card = page.locator('[data-vault-upload-card="upload-vault-photo-2"]');
  await expect(card).toBeVisible();
  await expect(card).toContainText("Version: 2 — current");
  await expect(card.locator("[data-vault-secure-image-id]")).toBeVisible();
  await expect(card.getByRole("button", { name: "Replace with New Version" })).toBeVisible();
  await expect(card.getByRole("button", { name: "Delete" })).toBeVisible();

  await card.getByRole("button", { name: "Version History" }).click();
  const dialog = page.locator("[data-vault-preview-dialog]");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("Version 2 — current");
  await expect(dialog).toContainText("Version 1");
  await dialog.getByRole("button", { name: "Close" }).click();

  page.once("dialog", (confirmation) => confirmation.accept());
  await card.getByRole("button", { name: "Delete" }).click();
  await expect(page.locator('[data-vault-upload-card="upload-vault-photo-2"]')).toHaveCount(0);
  await expect(page.locator("[data-vault-uploads-empty]")).toBeVisible();
});

test("Vault replacement requires fresh permission for the saved audience, even after cancellation", async ({ page }) => {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  const requests = [];
  await page.route("**/uploads/upload-vault-photo-2/replace", (route) => {
    requests.push(route.request());
    return route.fulfill({ json: {
      upload_status: { state: "ready", scan_status: "clean", download_ready: true },
      replacement: { version: 3, is_current_version: true, replacement_status: "current" },
    } });
  });
  await page.goto("/vault-upload.html?family_id=family-vault-1", { waitUntil: "networkidle" });
  await page.locator("[data-vault-load-uploads]").click();
  const input = page.locator('[data-replacement-file-for="upload-vault-photo-2"]');
  const file = { name: "replacement.png", mimeType: "image/png", buffer: ONE_PIXEL_PNG };
  const status = page.locator("[data-vault-replacement-status]");
  const privacy = page.locator("[data-vault-privacy-upload-id]");
  await privacy.selectOption("household_private");
  await input.setInputFiles(file);
  await expect(status).toContainText("Save or refresh file privacy");
  await expect(input).toHaveValue("");
  await privacy.selectOption("private_to_owner");
  const prompts = [];
  page.on("dialog", async (dialog) => {
    prompts.push(dialog.message());
    if (prompts.length === 1) await dialog.dismiss();
    else await dialog.accept();
  });
  await input.setInputFiles(file);
  await expect(status).toContainText("Replacement canceled");
  await expect(input).toHaveValue("");
  expect(requests).toHaveLength(0);
  expect(prompts[0]).toContain("Private to me only");
  expect(prompts[0]).toContain("lawful right and authority");
  expect(prompts[0]).toContain("parent or legal guardian");
  expect(prompts[0]).toContain("Tomb of Light may review");

  await input.setInputFiles(file);
  await expect(status).toHaveAttribute("data-state", "success");
  expect(prompts).toEqual([prompts[0], prompts[0]]);
  expect(requests).toHaveLength(1);
  expect(requests[0].method()).toBe("POST");
  const body = requests[0].postDataBuffer().toString("latin1");
  expect(body).toContain('name="authority_attested"\r\n\r\ntrue');
  expect(body).toContain('name="consent_attested"\r\n\r\ntrue');
  expect(body).toContain('name="privacy_scope"\r\n\r\nprivate_to_owner\r\n');
});

test("Vault replacement identifies the household audience when privacy cannot be edited", async ({ page }) => {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  await page.route("**/uploads/vault/family/family-vault-1?*", (route) => route.fulfill({
    json: { items: [{
      id: "shared-file", vault_scope: "household", privacy_scope: "household_private",
      content_type: "image/png", permissions: { can_replace: true, can_change_privacy: false },
    }] },
  }));
  await page.goto("/vault-upload.html?family_id=family-vault-1", { waitUntil: "networkidle" });
  await page.locator("[data-vault-load-uploads]").click();
  let prompt;
  page.once("dialog", async (dialog) => {
    prompt = dialog.message();
    await dialog.dismiss();
  });
  await page.locator('[data-replacement-file-for="shared-file"]').setInputFiles({
    name: "shared.png", mimeType: "image/png", buffer: ONE_PIXEL_PNG,
  });
  await expect(page.locator("[data-vault-replacement-status]")).toContainText("Replacement canceled");
  expect(prompt).toContain("Household admins");
});

test("Vault replacements keep their actual status after the list refreshes", async ({ page }) => {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  await page.goto("/vault-upload.html?family_id=family-vault-1", { waitUntil: "networkidle" });
  await page.locator("[data-vault-load-uploads]").click();
  const input = page.locator('[data-replacement-file-for="upload-vault-photo-2"]');
  await expect(page.locator("[data-vault-household-privacy]")).toHaveText("Household admins");
  await expect(page.locator('[data-vault-privacy-upload-id] option[value="household_private"]')).toHaveText("Household admins");

  for (const [state, downloadReady, current, expected, message] of [
    ["quarantined", false, false, "error", "quarantined"],
    ["ready", false, false, "error", "blocked"],
    ["ready", false, true, "warning", "availability is unconfirmed"],
    ["ready", true, true, "success", "current version (3)"],
  ]) {
    await page.route("**/uploads/upload-vault-photo-2/replace", (route) => route.fulfill({
      json: {
        upload_status: { state, scan_status: state === "ready" ? "clean" : "error", download_ready: downloadReady },
        replacement: { version: 3, is_current_version: current, replacement_status: current ? "current" : "blocked" },
      },
    }), { times: 1 });
    const refreshed = page.waitForResponse("**/uploads/vault/family/family-vault-1?*");
    page.once("dialog", (dialog) => dialog.accept());
    await input.setInputFiles({ name: "new.png", mimeType: "image/png", buffer: ONE_PIXEL_PNG });
    await refreshed;
    await expect(page.locator("[data-vault-family-status]")).toContainText("Vault files loaded");
    const status = page.locator("[data-vault-replacement-status]");
    await expect(status).toHaveAttribute("data-state", expected);
    await expect(status).toContainText(message);
  }
});

test("Vault upload shows the storage error without suggesting a package change", async ({ page }) => {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  const detail = "Private vault storage is temporarily unavailable.";
  await page.route("**/uploads/private-media", (route) => route.fulfill({ status: 503, json: { detail } }));
  await page.goto("/vault-upload.html?family_id=family-vault-1", { waitUntil: "networkidle" });
  await page.locator("select[name=asset_type]").selectOption("vault_photo");
  await page.locator("input[name=vault_file]").setInputFiles({ name: "photo.png", mimeType: "image/png", buffer: ONE_PIXEL_PNG });
  await page.locator("input[name=authority_attested]").check();
  await page.locator("input[name=consent_attested]").check();
  await page.locator("[data-vault-upload-submit]").click();
  await expect(page.locator("[data-vault-upload-status]")).toContainText(detail);
});

// A synthetic one-page PDF without metadata or active content.
const SAMPLE_PDF = Buffer.from(
  "JVBERi0xLjcKJYGBgYEKCjEgMCBvYmoKPDwKL1R5cGUgL1BhZ2VzCi9LaWRzIFsgMyAwIFIgXQovQ291bnQgMQo+PgplbmRvYmoKCjIgMCBvYmoKPDwKL1R5cGUgL0NhdGFsb2cKL1BhZ2VzIDEgMCBSCj4+CmVuZG9iagoKMyAwIG9iago8PAovVHlwZSAvUGFnZQovUGFyZW50IDEgMCBSCi9SZXNvdXJjZXMgPDwKPj4KL01lZGlhQm94IFsgMCAwIDMwIDMwIF0KPj4KZW5kb2JqCgp4cmVmCjAgNAowMDAwMDAwMDAwIDY1NTM1IGYgCjAwMDAwMDAwMTYgMDAwMDAgbiAKMDAwMDAwMDA3NiAwMDAwMCBuIAowMDAwMDAwMTI2IDAwMDAwIG4gCgp0cmFpbGVyCjw8Ci9TaXplIDQKL1Jvb3QgMiAwIFIKPj4KCnN0YXJ0eHJlZgoyMTUKJSVFT0Y=",
  "base64",
);

async function loadVaultPDFs(page, handleFile) {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  await page.route(/\/uploads\/(allowed|restricted)\/(preview|download)/, handleFile);
  const items = ["allowed", "restricted", "download-only"].map((id) => ({
    id, original_filename: id + ".pdf", content_type: "application/pdf",
    asset_type: "vault_document", privacy_scope: "private_to_owner", scan_status: "clean",
    permissions: { can_preview: id !== "download-only", can_download: id !== "restricted" },
  }));
  await page.route("**/uploads/vault/family/family-vault-1?*", (route) => route.fulfill({ json: { items } }));
  await page.goto("/vault-upload.html?family_id=family-vault-1", { waitUntil: "networkidle" });
  await page.locator("[data-vault-load-uploads]").click();
  await expect(page.locator("[data-vault-upload-card]")).toHaveCount(3);
}

test("Vault PDFs use an explicit authenticated download without a frame or new tab", async ({ page }) => {
  const requests = [];
  await loadVaultPDFs(page, async (route) => {
    const request = route.request();
    requests.push(new URL(request.url()).pathname);
    expect(request.headers().authorization).toBe("Bearer vault-phase22-token");
    return route.fulfill({ contentType: "application/pdf", body: SAMPLE_PDF });
  });
  const card = page.locator('[data-vault-upload-card="allowed"]');
  const restricted = page.locator('[data-vault-upload-card="restricted"]');
  await expect(page.locator("[data-preview-upload-id], iframe")).toHaveCount(0);
  await expect(restricted.locator("[data-download-upload-id]")).toHaveCount(0);
  await expect(page.locator('[data-download-upload-id="download-only"]')).toBeVisible();
  expect(requests).toEqual([]);
  const startUrl = page.url();
  const download = page.waitForEvent("download");
  await card.getByRole("button", { name: "Download PDF" }).click();
  const file = await download;
  expect(file.suggestedFilename()).toBe("allowed.pdf");
  expect(await readFile(await file.path())).toEqual(SAMPLE_PDF);
  expect(requests).toEqual(["/uploads/allowed/download"]);
  expect(page.context().pages()).toHaveLength(1);
  expect(page.url()).toBe(startUrl);
  await expect(page.locator('a[href^="blob:"]')).toHaveCount(0);
});

test("Vault PDF downloads respect revoked access", async ({ page }) => {
  const downloads = [];
  page.on("download", (file) => downloads.push(file));
  const detail = "Permission to download this PDF has changed.";
  await loadVaultPDFs(page, (route) => route.fulfill({ status: 403, json: { detail } }));
  await page.locator('[data-download-upload-id="allowed"]').click();
  await expect(page.locator("[data-vault-family-status]")).toHaveText(detail);
  expect(downloads).toHaveLength(0);
});
