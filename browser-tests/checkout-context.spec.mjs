import { expect, test } from "@playwright/test";

test(
  "[revenue] direct Stripe links preserve the active project checkout context",
  async ({ page }) => {
    await page.addInitScript(() => {
      sessionStorage.setItem(
        "tol_user",
        JSON.stringify({
          id: "user-revenue-test",
          email: "customer@example.com",
          active_project_id: "project-revenue-test",
        }),
      );
    });

    await page.goto("/pricing.html");
    const checkoutLink = page
      .locator('[data-payment-link="digital_legacy_portrait"]')
      .first();
    await expect(checkoutLink).toHaveAttribute(
      "href",
      /^https:\/\/buy\.stripe\.com\//,
    );

    const checkoutHref = await checkoutLink.evaluate((link) => {
      link.addEventListener("click", (event) => event.preventDefault(), {
        once: true,
      });
      link.dispatchEvent(
        new MouseEvent("click", { bubbles: true, cancelable: true }),
      );
      return link.href;
    });
    const checkoutUrl = new URL(checkoutHref);

    expect(checkoutUrl.origin).toBe("https://buy.stripe.com");
    expect(checkoutUrl.searchParams.get("client_reference_id")).toBe(
      "tol:v=1&u=user-revenue-test&p=project-revenue-test&k=digital_legacy_portrait&t=package&b=one_time",
    );
    expect(checkoutUrl.searchParams.get("prefilled_email")).toBe(
      "customer@example.com",
    );
  },
);

test("[revenue] hosted add-ons carry a Stripe-compatible project hint", async ({ page }) => {
  const buyer = "0123456789abcdef01234567";
  const project = "0123456789abcdef01234568";
  await page.goto("/pricing.html");
  for (const slug of ["extra_storage_10gb_monthly", "white_glove_archive_support"]) {
    for (const linked of [true, false]) {
      const href = await page.locator(`[data-payment-link="${slug}"]`).evaluate(
        (link, { buyer, project, linked }) => {
          sessionStorage.setItem("tol_user", JSON.stringify({
            id: buyer, active_project_id: linked ? project : "",
          }));
          link.addEventListener("click", (event) => event.preventDefault(), { once: true });
          link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
          return link.href;
        },
        { buyer, project, linked },
      );
      const url = new URL(href);
      expect(url.origin).toBe("https://buy.stripe.com");
      const reference = url.searchParams.get("client_reference_id");
      if (linked) {
        expect(reference).toBe(`tol2a_${buyer}_${project}`);
        expect(reference).toMatch(/^[A-Za-z0-9_-]{1,200}$/);
      } else {
        expect(reference).toBeNull();
      }
    }
  }
});
