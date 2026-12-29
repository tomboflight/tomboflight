import { expect, test } from "@playwright/test";

const image = {
  name: "untrusted-name.png",
  mimeType: "image/png",
  buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"),
};

const pending = {
  replacement: { version: 2, replacement_status: "pending_review", is_current_version: false, scan_status: "clean" },
  upload_status: { state: "pending_review", scan_status: "clean" },
};

async function openPortrait(page, result = pending, multiple = false) {
  const user = { id: "customer", role: "user", status: "active", email: "customer@example.test" };
  const family = { id: "family", family_name: "Sample Family" };
  const posts = [];
  await page.addInitScript((account) => {
    localStorage.setItem("tol_access_token", "portrait-fixture");
    localStorage.setItem("tol_user", JSON.stringify(account));
    localStorage.setItem("tol_api_base_url", window.location.origin);
  }, user);
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const json = (payload) => route.fulfill({ json: payload });
    if (request.method() === "POST" && path.startsWith("/uploads/")) {
      posts.push(request);
      return json(result);
    }
    if (path === "/health") return json({ status: "ok" });
    if (path === "/auth/me") return json(user);
    if (path === "/auth/csrf-token") return json({ csrf_token: "fixture" });
    if (path === "/users/me/workspace-context") return json({
      status: "active",
      workspace: { family_id: family.id, project_id: "project", lane: "household" },
      package: { code: "legacy_plus", lane: "household", status: "paid" },
      acquisition: { source: "paid_order", payment_required: true },
      entitlements: { can_upload_portraits: true, can_build_family_tree: true },
    });
    if (path === "/families") return json(multiple ? [family, { id: "second", family_name: "Second Family" }] : [family]);
    if (path === "/families/family/graph") return json({ members: [
      { id: "subject", first_name: "Sample" },
      ...(multiple ? [{ id: "other", first_name: "Other" }] : []),
    ] });
    if (path === "/uploads/member/subject") return json({ uploads: [{
      id: "portrait", original_filename: "original.png", content_type: "image/png",
      consent_attested: true, authority_attested: true, is_current_version: true,
      scan_status: "clean", permissions: { can_replace: true },
    }] });
    if (path === "/orders/my-orders") return json([]);
    if (path === "/viewer/manifest" || path.startsWith("/intake-submissions/")) return json({});
    if (url.hostname !== "127.0.0.1") return route.abort();
    return route.continue();
  });
  await page.goto("/portrait-upload.html?family_id=family&project_id=project", { waitUntil: "networkidle" });
  if (multiple) {
    await page.locator("[data-portrait-list-member]").selectOption("subject");
    await page.locator("[data-portrait-load-uploads]").click();
  }
  await expect(page.locator("[data-replace-portrait-id]")).toBeVisible();
  return { input: page.locator("[data-portrait-replacement-file]"), posts };
}

test("canceling a portrait replacement clears the selection despite prior consent", async ({ page }) => {
  const { input, posts } = await openPortrait(page);
  const labels = page.locator("[data-portrait-upload-form] label:has(input[type=checkbox])");
  await expect(labels).toHaveCount(2);
  for (const checkbox of await labels.locator("input").all()) await checkbox.check();
  let prompt = "";
  page.once("dialog", async (dialog) => {
    prompt = dialog.message();
    await dialog.dismiss();
  });
  await input.setInputFiles(image);
  for (const statement of await labels.allTextContents()) {
    expect(prompt).toContain(statement.trim().replace(/\s+/g, " "));
  }
  expect(prompt).not.toContain(image.name);
  await expect(input).toHaveValue("");
  await expect(page.locator("[data-portrait-action-status]")).toContainText("canceled");
  expect(posts).toHaveLength(0);
});

test("a replacement requires fresh confirmation and sends both attestations once", async ({ page }) => {
  const { input, posts } = await openPortrait(page);
  let confirmations = 0;
  page.on("dialog", (dialog) => ++confirmations === 1 ? dialog.accept() : dialog.dismiss());
  const refresh = page.waitForResponse("**/uploads/member/subject?*");
  await input.setInputFiles(image);
  await refresh;
  await expect(page.locator("[data-portrait-action-status]")).toContainText("pending review. The current portrait remains in place.");
  expect(confirmations).toBe(1);
  expect(posts).toHaveLength(1);
  expect(new URL(posts[0].url()).pathname).toBe("/uploads/portrait/replace");
  const body = posts[0].postDataBuffer().toString("latin1");
  for (const field of ["authority_attested", "consent_attested"]) {
    expect(body).toContain(`name="${field}"\r\n\r\ntrue\r\n`);
  }
  await input.setInputFiles(image);
  await expect(page.locator("[data-portrait-action-status]")).toContainText("canceled");
  expect(confirmations).toBe(2);
  expect(posts).toHaveLength(1);
});

test("invalid replacement type is rejected before prompting or uploading", async ({ page }) => {
  const { input, posts } = await openPortrait(page);
  const prompts = [];
  page.on("dialog", (dialog) => { prompts.push(dialog.message()); return dialog.dismiss(); });
  await input.setInputFiles({ name: "sample.pdf", mimeType: "application/pdf", buffer: Buffer.from("sample") });
  await expect(page.locator("[data-portrait-action-status]")).toContainText("JPG, PNG, or WEBP");
  await expect(input).toHaveValue("");
  expect(prompts).toHaveLength(0);
  expect(posts).toHaveLength(0);
});

for (const [reason, result] of [
  ["blocked replacement despite pending review", {
    ...pending, replacement: { ...pending.replacement, replacement_status: "blocked" },
  }],
  ["quarantine", { ...pending, upload_status: { state: "quarantined", scan_status: "error" } }],
  ["blocked response", { ...pending, upload_status: { state: "blocked", scan_status: "clean" } }],
]) {
  test("an HTTP 200 with " + reason + " stays blocked after refresh", async ({ page }) => {
    const { input } = await openPortrait(page, result);
    page.once("dialog", (dialog) => dialog.accept());
    const refreshed = page.waitForResponse("**/uploads/member/subject?*");
    await input.setInputFiles(image);
    await refreshed;
    const status = page.locator("[data-portrait-action-status]");
    await expect(status).toHaveAttribute("data-state", "error");
    await expect(status).toContainText("blocked");
    await expect(status).not.toContainText("sent for review");
  });
}

test("a failed portrait list refresh remains visible", async ({ page }) => {
  const { input } = await openPortrait(page);
  await page.route("**/uploads/member/subject?*", (route) => route.fulfill({
    status: 503, json: { detail: "Portrait list unavailable." },
  }));
  page.once("dialog", (dialog) => dialog.accept());
  await input.setInputFiles(image);
  const status = page.locator("[data-portrait-action-status]");
  await expect(status).toHaveAttribute("data-state", "error");
  await expect(status).toContainText("Portrait list unavailable.");
});

test("switching portrait subjects clears the previous card and ignores a late list", async ({ page }) => {
  await openPortrait(page, pending, true);
  const member = page.locator("[data-portrait-list-member]");
  const list = page.locator("[data-portrait-uploads-list]");
  await member.selectOption("other");
  await expect(list).toBeEmpty();

  let release;
  const hold = new Promise((resolve) => { release = resolve; });
  await page.route("**/uploads/member/subject?*", async (route) => {
    await hold;
    await route.fallback();
  });
  await member.selectOption("subject");
  const requested = page.waitForRequest("**/uploads/member/subject?*");
  await page.locator("[data-portrait-load-uploads]").click();
  await requested;
  await member.selectOption("other");
  const received = page.waitForResponse("**/uploads/member/subject?*");
  release();
  await (await received).finished();
  await page.waitForLoadState("networkidle");
  await expect(list).toBeEmpty();
  await expect(page.locator("[data-portrait-action-status]")).toBeHidden();
});

test("changing portrait families clears subject controls, files and consent", async ({ page }) => {
  await openPortrait(page, pending, true);
  const form = page.locator("[data-portrait-upload-form]");
  await form.locator("input[type=checkbox]").first().check();
  await form.locator("[data-portrait-dropbox-file]").first().setInputFiles(image);
  await page.locator("[data-portrait-family-select]").selectOption("second");
  await expect(page.locator("[data-portrait-uploads-list]")).toBeEmpty();
  await expect(form.locator("[data-portrait-dropbox-file]")).toHaveCount(0);
  await expect(form.locator("input:checked")).toHaveCount(0);
  await expect(page.locator("[data-portrait-list-member]")).toHaveValue("");
});
