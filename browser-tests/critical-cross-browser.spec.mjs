import { expect, test } from "@playwright/test";


test.describe("critical customer entry points", () => {
  test("sign-in gateway supports the primary input method", async ({ page }, testInfo) => {
    const response = await page.goto("/signin.html", {
      waitUntil: "domcontentloaded",
    });

    expect(response).not.toBeNull();
    expect(response.ok()).toBeTruthy();

    await expect(
      page.getByRole("heading", {
        level: 1,
        name: "Enter the private Tomb of Light portal.",
      }),
    ).toBeVisible();

    const email = page.locator('input[name="email"]');
    const password = page.locator('input[name="password"]');
    const submit = page.getByRole("button", {
      name: "Enter Private Portal",
      exact: true,
    });

    await expect(email).toBeVisible();
    await expect(password).toBeVisible();
    await expect(submit).toBeVisible();

    await email.focus();
    await expect(email).toBeFocused();

    if (testInfo.project.name === "webkit-mobile-critical") {
      await password.tap();
    } else {
      await page.keyboard.press("Tab");
    }
    await expect(password).toBeFocused();
  });

  test("Moreland demo viewer loads and completes core navigation", async ({
    page,
  }) => {
    await page.addInitScript(() => {
      window.setInterval = () => 1;
      window.clearInterval = () => undefined;
    });

    const response = await page.goto("/viewer/?demo=malik-moreland");

    expect(response).not.toBeNull();
    expect(response.ok()).toBeTruthy();

    const viewerTitle = page.locator("#viewerTitle");
    const navigateToParents = page.locator("#navLeftBtn");
    const navigateToDescendants = page.locator("#navRightBtn");
    const resetViewer = page.locator("#resetViewerBtn");

    await expect(viewerTitle).toHaveText("Malik Moreland");
    await expect(navigateToParents).toBeVisible();
    await expect(navigateToDescendants).toBeVisible();
    await expect(resetViewer).toBeHidden();

    await page.waitForTimeout(200);
    await navigateToDescendants.click();
    await expect(viewerTitle).toHaveText("Malik Descendants");
    await expect(resetViewer).toBeHidden();

    await page.waitForTimeout(200);
    await navigateToParents.click();
    await expect(viewerTitle).toHaveText("Malik Moreland");
    await expect(resetViewer).toBeHidden();
  });
});

test("purchase review requires renewed consent after changing the billing interval", async ({ page }) => {
  await page.goto("/pricing.html");
  await expect(page.locator('a[href*="purchase-review.html"]')).toHaveCount(0);
  await page.addInitScript(() => { window.TOL_CONFIG = {GUIDED_CHECKOUT_ENABLED: true}; });
  const requests = [];
  await page.route("**/*", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.hostname === "checkout.stripe.com") {
      return route.fulfill({ contentType: "text/html", body: "<p>Hosted test checkout</p>" });
    }
    if (url.port !== "8000") return route.continue();
    const headers = {
      "access-control-allow-origin": "http://127.0.0.1:4173",
      "access-control-allow-credentials": "true",
      "access-control-allow-headers": req.headers()["access-control-request-headers"] || "content-type",
      "access-control-allow-methods": "GET, POST, OPTIONS",
    };
    if (req.method() === "OPTIONS") return route.fulfill({ headers, status: 204 });
    if (url.pathname === "/billing/guided-checkout/legacy_snapshot") {
      const options = ["monthly", "yearly"].map((plan) => ({
        plan, code: "legacy_snapshot", kind: "package", version: "card-v1", name: "Legacy Snapshot",
        due_cents: 9900, renewal_cents: plan === "monthly" ? 1900 : 19000, included_days: 30,
      }));
      return route.fulfill({ headers, json: { options } });
    }
    if (req.method() === "POST" && url.pathname === "/billing/guided-checkout") {
      requests.push(req.postDataJSON());
      return route.fulfill({ headers, json: { checkout_url: "https://checkout.stripe.com/c/pay/cs_test_mock" } });
    }
    return route.fulfill({ headers, json: { status: "ok" } });
  });
  await page.reload();
  await expect(page.locator('a[href*="purchase-review.html"]')).toHaveCount(14);
  const link = page.locator('[data-payment-link="legacy_snapshot"]').first();
  await page.goto(await link.getAttribute("href"));
  const submit = page.getByRole("button", {name: "Continue to Stripe"});
  await expect(submit).toBeDisabled();
  await page.locator("#email").fill("buyer@example.com");
  await page.getByRole("radio", {name: "$19.00 per month"}).check();
  await page.locator("#consent").check();
  await expect(submit).toBeEnabled();
  await page.getByRole("radio", {name: "$190.00 per year"}).check();
  await expect(submit).toBeDisabled();
  await expect(page.locator("#consent")).not.toBeChecked();
  await expect(page.locator("#terms")).toContainText("$190.00 per year");
  await expect(page.locator("#schedule")).toContainText("30 days");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.locator("#consent").check();
  await submit.click();
  await expect(page).toHaveURL("https://checkout.stripe.com/c/pay/cs_test_mock");
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatchObject({plan: "yearly", accepted: true, due_cents: 9900, renewal_cents: 19000});
});
