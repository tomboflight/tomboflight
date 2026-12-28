import { expect, test } from "@playwright/test";

async function mockWorkspace(page, { stage = "approved", included = true, denied = false } = {}) {
  const customer = { id: "customer", role: "user", account_type: "customer", status: "active", email: "customer@example.test" };
  const family = { id: "example-family", project_id: "example-project", family_name: "Sample Family" };
  const workspace = {
    status: "active",
    workspace: { project_id: family.project_id, family_id: family.id, lane: "household" },
    package: { code: "legacy_plus", display_name: "Legacy Plus", lane: "household", status: "paid" },
    acquisition: { source: "paid_order", payment_required: true },
    entitlements: { can_use_lineage_certificate: included, can_build_family_tree: true, can_use_viewer: true },
  };
  const requests = [];
  await page.addInitScript((user) => {
    localStorage.setItem("tol_access_token", "preview-fixture");
    localStorage.setItem("tol_user", JSON.stringify(user));
    localStorage.setItem("tol_api_base_url", window.location.origin);
  }, customer);
  await page.route("**/*", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const json = (payload, status = 200) => route.fulfill({ status, json: payload });
    if (path.includes("certificate/") || path.includes("certificates/")) {
      requests.push([request.method(), path]);
    }
    if (request.method() !== "GET") return route.abort();
    if (path === "/auth/me") return json(customer);
    if (path === "/orders/my-orders") return json([]);
    if (path === "/users/me/workspace-context") return json(workspace);
    if (path === "/intake-submissions/my-latest") return json({ status: stage, project_id: family.project_id });
    if (path === "/families" || path === "/families/") return json([family]);
    if (path === "/lineage-certificate/example-family") {
      if (denied) return json({ detail: "Workspace access denied." }, 403);
      return json({ success: true, certificate: {
        family, certificate_id: "LC-example-family", status: "verified", issued_at: "2026-01-01T00:00:00Z",
        summary: { member_count: 4, verification_pass_count: 1, verified_member_count: 1 },
      } });
    }
    if (path.startsWith("/projects/") || path === "/health") return json({ status: "ok" });
    if (new URL(request.url()).hostname !== "127.0.0.1") return route.abort();
    return route.continue();
  });
  return requests;
}

test("an approved intake keeps production pending while the family record is clearly a preview", async ({ page }) => {
  const requests = await mockWorkspace(page);
  await page.goto("/portal-section.html?section=deliverables");
  const card = page.locator(".portal-section-card").filter({ hasText: "Lineage Certificate" });
  await expect(card.locator(".portal-section-state")).toHaveText("Pending production");
  await expect(card.locator(".portal-section-action")).toHaveAttribute("aria-disabled", "true");
  await expect(card).toContainText("preview of your current record");
  await page.goto("/lineage-certificate.html?family_id=example-family&project_id=example-project");
  const output = page.locator("[data-certificate-output]");
  await expect(output).toContainText("Executive Lineage Certificate Preview");
  await expect(output).toContainText("Preview generated at");
  await expect(output).toContainText("Verified members: 1 of 4");
  const previewBadge = output.locator(".exec-certificate").first().locator(".exec-cert-badge");
  await expect(previewBadge).toHaveText("Preview");
  await expect(previewBadge).not.toHaveText(/^verified$/i);
  await expect(output).not.toContainText("Issued At");
  expect(requests).toEqual([["GET", "/lineage-certificate/example-family"]]);
});

test("customer review keeps the certificate link enabled without claiming issuance", async ({ page }) => {
  await mockWorkspace(page, { stage: "client_review" });
  await page.goto("/portal-section.html?section=deliverables");
  const card = page.locator(".portal-section-card").filter({ hasText: "Lineage Certificate" });
  await expect(card.locator(".portal-section-state")).toHaveText("Ready");
  await expect(card.locator(".portal-section-action")).toHaveText("Preview Certificate");
  await expect(card.locator(".portal-section-action")).toHaveAttribute("href", /family_id=example-family/);
});

test("a workspace without certificate access stays locked after delivery", async ({ page }) => {
  const requests = await mockWorkspace(page, { stage: "delivered", included: false });
  await page.goto("/portal-section.html?section=deliverables");
  const card = page.locator(".portal-section-card").filter({ hasText: "Lineage Certificate" });
  await expect(card.locator(".portal-section-state")).toHaveText("Not included");
  await expect(card.locator(".portal-section-action")).toHaveAttribute("aria-disabled", "true");
  expect(requests).toEqual([]);
});

test("a denied certificate request produces no certificate content", async ({ page }) => {
  await mockWorkspace(page, { denied: true });
  await page.goto("/lineage-certificate.html?family_id=example-family&project_id=example-project");
  await expect(page.locator("[data-certificate-status]")).toContainText("Workspace access denied.");
  await expect(page.locator("[data-certificate-output]")).toBeHidden();
});
