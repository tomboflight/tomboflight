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

async function openTestHousehold(page) {
  await seedCustomerSession(page);
  await installVaultRoutes(page);
  await page.route("**/families/", (route) => route.fulfill({ json: [
    { _id: "family-vault-1", family_name: "First family" },
    { _id: "family-vault-2", family_name: "Second family" },
  ] }));
  await page.route("**/families/family-vault-2/graph", (route) =>
    route.fulfill({ json: { members: [] } }));
  await page.goto("/vault-upload.html?family_id=family-vault-1", { waitUntil: "networkidle" });
  await expect(page.locator("[data-vault-page-status]")).toContainText("Household Vault ready");
}

test("switching families clears old file controls, previews and pending uploads", async ({ page }) => {
  await openTestHousehold(page);
  await page.locator("[data-vault-load-uploads]").click();
  const card = page.locator("[data-vault-upload-card]");
  await expect(card.locator("[data-delete-upload-id]")).toBeVisible();
  const image = card.locator("[data-vault-secure-image-id]");
  await expect(image).toHaveAttribute("src", /^blob:/);
  const objectUrl = await image.getAttribute("src");
  await page.evaluate(() => {
    const revoke = URL.revokeObjectURL.bind(URL);
    window.revokedPreviewUrls = [];
    URL.revokeObjectURL = (url) => {
      window.revokedPreviewUrls.push(url);
      revoke(url);
    };
  });
  await page.locator("[data-vault-member-select]").selectOption("member-vault-1");
  await page.locator("input[name=vault_file]").setInputFiles({
    name: "first.png", mimeType: "image/png", buffer: ONE_PIXEL_PNG,
  });
  await page.locator("input[name=authority_attested]").check();
  await page.locator("[data-vault-family-select]").selectOption("family-vault-2");
  await expect(card).toHaveCount(0);
  await expect(page.locator("input[name=vault_file]")).toHaveValue("");
  await expect(page.locator("input[name=authority_attested]")).not.toBeChecked();
  await expect(page.locator("[data-vault-member-select] option")).toHaveCount(1);
  expect(await page.evaluate(() => window.revokedPreviewUrls)).toContain(objectUrl);
  await page.locator("[data-vault-load-family]").click();
  await expect(page.locator("[data-vault-family-status]")).toContainText("0 member(s)");
  await expect(page.locator("[data-delete-upload-id]")).toHaveCount(0);
});

test("a delayed file list cannot repopulate a different family", async ({ page }) => {
  await openTestHousehold(page);
  const first = "**/uploads/vault/family/family-vault-1?*";
  let release;
  const ready = new Promise((resolve) => { release = resolve; });
  await page.route(first, async (route) => {
    await ready;
    await route.fallback();
  });
  const requested = page.waitForRequest(first);
  await page.locator("[data-vault-load-uploads]").click();
  await requested;
  await page.locator("[data-vault-family-select]").selectOption("family-vault-2");
  await page.locator("[data-vault-load-family]").click();
  const status = page.locator("[data-vault-family-status]");
  await expect(status).toContainText("0 member(s)");
  const response = page.waitForResponse(first);
  release();
  await (await response).finished();
  await page.waitForLoadState("networkidle");
  await expect(status).toContainText("0 member(s)");
  await expect(page.locator("[data-vault-upload-card]")).toHaveCount(0);
});

test("scheduling a file clears the reveal date when upload resets to immediate release", async ({ page }) => {
  await openTestHousehold(page);
  await page.route("**/uploads/private-media", (route) => route.fulfill({ json: {
    upload_status: { state: "ready", scan_status: "clean", download_ready: true },
  } }));
  await page.locator("select[name=asset_type]").selectOption("vault_photo");
  await page.locator("input[name=vault_file]").setInputFiles({
    name: "scheduled.png", mimeType: "image/png", buffer: ONE_PIXEL_PNG,
  });
  await page.locator("input[name=authority_attested]").check();
  await page.locator("input[name=consent_attested]").check();
  const timing = page.locator("select[name=release_state]");
  const date = page.locator("input[name=reveal_at]");
  await timing.selectOption("scheduled");
  await expect(page.locator("[data-vault-reveal-zone]")).toHaveText(
    await page.evaluate(() => Intl.DateTimeFormat().resolvedOptions().timeZone),
  );
  await date.fill("2099-06-01T12:00");
  await page.locator("[data-vault-upload-submit]").click();
  await expect(page.locator("[data-vault-upload-status]")).toContainText("Vault file stored");
  await expect(timing).toHaveValue("released");
  await expect(date).toBeHidden();
  await expect(date).toHaveValue("");
  await expect(date).toHaveJSProperty("required", false);
});

test("Vault refreshes only the scheduled labels and trusts server release decisions", async ({ page }) => {
  await page.clock.install({ time: new Date("2035-01-30T16:44:00Z") });
  await openTestHousehold(page);
  const requests = [];
  const due = "2035-01-30T11:45:00-05:00";
  await page.route("**/uploads/vault/family/family-vault-1?*", (route) => {
    requests.push(route.request().method());
    const scheduled = { release_state: "scheduled", reveal_at: due };
    return route.fulfill({ json: { items: [
      { ...scheduled, id: "timed", effective_release_state: requests.length === 1 ? "scheduled" : "released",
        privacy_scope: "household_private", permissions: { can_change_privacy: true } },
      { ...scheduled, id: "held", effective_release_state: "scheduled" },
      { ...scheduled, id: "invalid", reveal_at: "2035-02-30T11:45:00Z" },
      { id: "unknown" },
    ] } });
  });
  await page.locator("[data-vault-load-uploads]").click();
  const scheduledLabel = await page.evaluate((iso) => "Scheduled for " + new Date(iso).toLocaleString(
    undefined, { dateStyle: "medium", timeStyle: "long" },
  ), due);
  const timed = page.locator('[data-vault-release-id="timed"]');
  await expect(timed).toHaveText(scheduledLabel);
  await expect(page.locator('[data-vault-release-id="invalid"]')).toHaveText("Scheduled (time unavailable)");
  await expect(page.locator('[data-vault-release-id="unknown"]')).toHaveText("Timing unavailable");
  const privacy = page.locator('[data-vault-privacy-upload-id="timed"]');
  await privacy.selectOption("private_to_owner");
  await page.clock.fastForward(65_000);
  await expect(timed).toHaveText("Released");
  await expect(page.locator('[data-vault-release-id="held"]')).toHaveText(scheduledLabel);
  await expect(privacy).toHaveValue("private_to_owner");
  await expect(page.locator("[data-download-upload-id], [data-preview-upload-id]")).toHaveCount(0);
  await page.clock.fastForward(60_000);
  expect(requests).toEqual(["GET", "GET"]);
});

test("the creator can change privacy after a co-owner replacement only with current permission", async ({ page }) => {
  await openTestHousehold(page);
  let privacy = "private_to_owner_and_co_owner";
  const saved = [];
  await page.route("**/uploads/vault/family/family-vault-1?*", (route) => route.fulfill({
    json: { items: [{
      id: "replacement", uploaded_by: "Co-owner", version: 2, is_current_version: true,
      privacy_scope: privacy, permissions: { can_change_privacy: true, can_replace: false },
    }, {
      id: "other", uploaded_by: CUSTOMER.full_name, permissions: { can_change_privacy: false },
    }, {
      id: "previous", is_current_version: false, permissions: { can_change_privacy: true },
    }] },
  }));
  await page.route("**/uploads/replacement/privacy", (route) => {
    saved.push(route.request().method());
    privacy = route.request().postDataJSON().privacy_scope;
    return route.fulfill({ json: { privacy_scope: privacy } });
  });
  await page.locator("[data-vault-load-uploads]").click();
  const select = page.locator('[data-vault-privacy-upload-id="replacement"]');
  await expect(select).toHaveValue(privacy);
  await expect(page.locator("[data-save-vault-privacy-id]")).toHaveCount(1);
  await select.selectOption("private_to_owner");
  const refreshed = page.waitForResponse("**/uploads/vault/family/family-vault-1?*");
  await page.locator('[data-save-vault-privacy-id="replacement"]').click();
  await refreshed;
  await expect(page.locator('[data-replacement-file-for="replacement"]')).toHaveAttribute(
    "data-replacement-privacy", "private_to_owner",
  );
  expect(saved).toEqual(["PATCH"]);
});

// Build files in the test browser so large boundary fixtures never leave the page.
async function selectSizedFile(input, size, name = "sample.png", type = "image/png") {
  await input.evaluate((element, data) => {
    const files = new DataTransfer();
    files.items.add(new File([new Uint8Array(data.size)], data.name, { type: data.type }));
    element.files = files.files;
    element.dispatchEvent(new Event("change", { bubbles: true }));
  }, { size, name, type });
}

test("new uploads apply the size limit for the asset type and reject mismatched formats", async ({ page }) => {
  await openTestHousehold(page);
  const mib = 1024 * 1024;
  const file = page.locator("input[name=vault_file]");
  const asset = page.locator("select[name=asset_type]");
  const submit = page.locator("[data-vault-upload-submit]");
  const status = page.locator("[data-vault-upload-status]");
  // In-range files must reach the consent check. Neither acknowledgement is supplied.
  for (const [kind, max, filename, mime] of [
    ["vault_photo", 10, "photo.PNG", "image/png"],
    ["vault_document", 25, "scan.png", "image/png"],
    ["vault_document", 25, "scan.pdf", "application/pdf"],
    ["private_voice_message", 25, "voice.wav", "audio/wav"],
    ["private_video_message", 25, "clip.webm", "video/webm"],
  ]) {
    await asset.selectOption(kind);
    await selectSizedFile(file, max * mib, filename, mime);
    await submit.click();
    await expect(status).toContainText("both acknowledgements");
    await selectSizedFile(file, max * mib + 1, filename, mime);
    await submit.click();
    await expect(status).toContainText(max + " MiB");
  }
  await asset.selectOption("vault_photo");
  await selectSizedFile(file, 32, "photo.jpg", "image/png");
  await submit.click();
  await expect(status).toContainText("extension does not match");
  await selectSizedFile(file, 32, "photo.bmp", "image/bmp");
  await submit.click();
  await expect(status).toContainText("photo, PDF, audio or video");
});

test("replacement validation uses the original asset type even for image documents", async ({ page }) => {
  await openTestHousehold(page);
  const items = ["vault_photo", "vault_document"].map((asset_type) => ({
    id: asset_type, asset_type, content_type: "image/png",
    permissions: { can_replace: true }, privacy_scope: "private_to_owner",
  }));
  await page.route("**/uploads/vault/family/family-vault-1?*", (route) =>
    route.fulfill({ json: { items } }));
  await page.locator("[data-vault-load-uploads]").click();
  const photo = page.locator('[data-replacement-file-for="vault_photo"]');
  const document = page.locator('[data-replacement-file-for="vault_document"]');
  const status = page.locator("[data-vault-replacement-status]");
  const mib = 1024 * 1024;
  const prompts = [];
  page.on("dialog", async (dialog) => {
    prompts.push(dialog.message());
    await dialog.dismiss();
  });
  await selectSizedFile(photo, 10 * mib + 1);
  await expect(status).toContainText("10 MiB");
  await selectSizedFile(photo, 64, "sample.pdf", "application/pdf");
  await expect(status).toContainText("Protected photos");
  await selectSizedFile(document, 25 * mib + 1);
  await expect(status).toContainText("25 MiB");
  await selectSizedFile(document, 10 * mib + 1);
  await expect(status).toContainText("Replacement canceled");
  expect(prompts).toHaveLength(1);
});
