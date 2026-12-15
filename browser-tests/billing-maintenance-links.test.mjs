import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const appSource = fs.readFileSync(new URL("../app.js", import.meta.url), "utf8");
const billingSource = fs.readFileSync(new URL("../billing.js", import.meta.url), "utf8");
const selectedContext = { packageCode: "legacy_plus", activeProject: { _id: "selected-project" } };

async function renderBilling(context, { savedUserOverride, apiResponse, publicPage = false } = {}) {
  const user = { id: "customer-owner", email: "owner@example.com", active_project_id: "stale-project" };
  const nodes = new Map();
  const ready = [];
  const requests = [];
  const publicLinks = [];
  function node() {
    const attributes = new Map();
    const listeners = new Map();
    return {
      style: {}, dataset: {}, textContent: "", parentElement: null,
      classList: { add() {}, remove() {}, toggle() {} },
      setAttribute(key, value) { attributes.set(key, value); },
      getAttribute(key) { return attributes.get(key) ?? this[key] ?? null; },
      removeAttribute(key) { attributes.delete(key); delete this[key]; },
      addEventListener(name, callback) { listeners.set(name, callback); },
      async click() { return listeners.get("click")?.({ preventDefault() {} }); },
      insertAdjacentElement(_position, inserted) { nodes.set("[data-maintenance-checkout-status]", inserted); },
    };
  }
  const group = node();
  const maintenanceLinks = ["monthly", "yearly"].map((interval) => {
    const link = node();
    link.parentElement = group;
    nodes.set(`[data-maintenance-${interval}-link]`, link);
    return link;
  });
  if (publicPage) {
    for (const interval of ["monthly", "yearly"]) {
      const link = node();
      link.href = `https://buy.stripe.com/${interval}`;
      link.target = "_blank";
      link.dataset.paymentLink = `legacy_plus_maintenance_${interval}`;
      link.dataset.paymentType = "maintenance";
      publicLinks.push(link);
    }
  }
  const storage = new Map([["tol_user", JSON.stringify(savedUserOverride || user)]]);
  const sessionStorage = {
    getItem: (key) => storage.get(key) || null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: (key) => storage.delete(key),
  };
  const document = {
    body: node(), documentElement: node(),
    querySelector: (selector) => nodes.get(selector) || null,
    querySelectorAll: (selector) => {
      if (selector === "[data-maintenance-monthly-link], [data-maintenance-yearly-link]") return maintenanceLinks;
      if (selector === "[data-payment-link]") return publicLinks;
      return [];
    },
    createElement: node,
    addEventListener(name, callback) { if (name === "DOMContentLoaded") ready.push(callback); },
  };
  const window = {
    location: {
      origin: "https://tomboflight.com", hostname: "tomboflight.com", pathname: "/billing.html",
      href: "https://tomboflight.com/billing.html", hash: "",
    },
    addEventListener() {},
    sessionStorage,
    TOL_CONFIG: { PAYMENT_LINKS: {
      legacy_plus_maintenance_monthly: "https://buy.stripe.com/monthly",
      legacy_plus_maintenance_yearly: "https://buy.stripe.com/yearly",
    } },
    TOLAuthPages: { getDashboardContextForCurrentPage: async () => context },
  };
  const runtime = vm.createContext({ window, document, sessionStorage, localStorage: sessionStorage, URL, URLSearchParams, console });
  vm.runInContext(appSource, runtime);
  if (publicPage) {
    await ready[0]();
  } else {
    window.TOLApp.requireSession = async () => user;
    window.TOLApp.apiRequest = async (path, options) => {
      if (!path.endsWith("/maintenance-checkout")) return {};
      requests.push({ path, options });
      return apiResponse ? apiResponse(path, options) : { checkout_url: "https://checkout.stripe.com/c/pay/cs_test" };
    };
    window.TOLApp.setStatus = (target, message) => { if (target) target.textContent = message; };
    vm.runInContext(billingSource, runtime);
    await ready.at(-1)();
  }
  return { nodes, window, requests, publicLinks };
}

test("monthly and annual choices use authenticated endpoint with the selected project", async () => {
  for (const interval of ["monthly", "yearly"]) {
    const { nodes, window, requests } = await renderBilling(selectedContext);
    const link = nodes.get(`[data-maintenance-${interval}-link]`);
    assert.equal(link.style.display, "");
    assert.equal(link.href, "#maintenance");
    assert.equal(link.target, undefined);
    await link.click();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "/billing/projects/selected-project/maintenance-checkout");
    assert.equal(requests[0].options.method, "POST");
    assert.deepEqual(JSON.parse(requests[0].options.body), { billing_interval: interval });
    assert.equal(window.location.href, "https://checkout.stripe.com/c/pay/cs_test");
  }
});

test("missing project hides checkout and gives a dashboard next step", async () => {
  const { nodes, requests } = await renderBilling({ packageCode: "legacy_plus" });
  assert.equal(nodes.get("[data-maintenance-monthly-link]").href, undefined);
  assert.equal(nodes.get("[data-maintenance-yearly-link]").style.display, "none");
  assert.match(nodes.get("[data-maintenance-checkout-status]").textContent, /dashboard/);
  await nodes.get("[data-maintenance-monthly-link]").click();
  assert.equal(requests.length, 0);
});

test("a stale browser identity is never sent as the billing customer", async () => {
  const { nodes, requests } = await renderBilling(selectedContext, {
    savedUserOverride: { id: "other-customer", email: "other@example.com" },
  });
  await nodes.get("[data-maintenance-monthly-link]").click();
  assert.deepEqual(JSON.parse(requests[0].options.body), { billing_interval: "monthly" });
  assert.doesNotMatch(requests[0].path, /stale-project|other-customer/);
});

test("existing subscription offers portal guidance instead of another purchase", async () => {
  const { nodes } = await renderBilling({
    ...selectedContext, activeEntitlement: { maintenance_stripe_subscription_id: "sub_existing" },
  });
  assert.equal(nodes.get("[data-maintenance-monthly-link]").style.display, "none");
  assert.match(nodes.get("[data-maintenance-checkout-status]").textContent, /billing portal/);
});

test("checkout failure keeps the customer on Billing with the safe next step", async () => {
  const { nodes, window } = await renderBilling(selectedContext, {
    apiResponse() {
      const error = new Error("409");
      error.data = { detail: { code: "maintenance_billing_review_required", message: "Contact support to link your existing billing profile before paying." } };
      throw error;
    },
  });
  await nodes.get("[data-maintenance-monthly-link]").click();
  assert.equal(window.location.href, "https://tomboflight.com/billing.html");
  assert.match(nodes.get("[data-maintenance-checkout-status]").textContent, /Contact support to link/);
  assert.equal(nodes.get("[data-maintenance-monthly-link]").getAttribute("aria-busy"), null);
});

test("redirect validation rejects non-Stripe URLs, lookalike hosts, and embedded credentials", async () => {
  for (const url of ["https://buy.stripe.com/raw", "https://checkout.stripe.com.evil.example/pay", "javascript:alert(1)", "https://user@checkout.stripe.com/pay"]) {
    const { nodes, window } = await renderBilling(selectedContext, { apiResponse: async () => ({ checkout_url: url }) });
    await nodes.get("[data-maintenance-yearly-link]").click();
    assert.equal(window.location.href, "https://tomboflight.com/billing.html");
    assert.match(nodes.get("[data-maintenance-checkout-status]").textContent, /could not be verified/);
  }
});

test("repeated clicks share one pending request", async () => {
  let finish;
  const { nodes, requests } = await renderBilling(selectedContext, {
    apiResponse: () => new Promise((resolve) => { finish = resolve; }),
  });
  const first = nodes.get("[data-maintenance-monthly-link]").click();
  await nodes.get("[data-maintenance-yearly-link]").click();
  assert.equal(requests.length, 1);
  finish({ checkout_url: "https://checkout.stripe.com/c/pay/cs_test" });
  await first;
});

test("public maintenance links and shared checkout helper route through authenticated Billing", async () => {
  const { window, publicLinks } = await renderBilling({}, { publicPage: true });
  for (const [index, interval] of ["monthly", "yearly"].entries()) {
    const url = new URL(publicLinks[index].href);
    assert.equal(url.origin, "https://tomboflight.com");
    assert.equal(url.pathname, "/billing.html");
    assert.equal(url.searchParams.get("maintenance"), interval);
    assert.equal(publicLinks[index].target, undefined);
  }
  const helperUrl = new URL(window.TOLApp.buildCheckoutLinkWithContext("https://buy.stripe.com/old", {
    slug: "legacy_plus_maintenance_yearly", purchaseType: "maintenance", projectId: "actual-project",
  }));
  assert.equal(helperUrl.pathname, "/billing.html");
  assert.equal(helperUrl.searchParams.get("project_id"), "actual-project");
  assert.equal(helperUrl.searchParams.get("client_reference_id"), null);
});

test("all static pricing maintenance fallbacks point to Billing even without JavaScript", () => {
  const pricing = fs.readFileSync(new URL("../pricing.html", import.meta.url), "utf8");
  const anchors = [...pricing.matchAll(/<a\b[^>]*data-payment-type="maintenance"[^>]*>/g)].map((match) => match[0]);
  assert.equal(anchors.length, 16);
  for (const anchor of anchors) {
    assert.match(anchor, /href="billing\.html\?maintenance=(monthly|yearly)"/);
    assert.doesNotMatch(anchor, /buy\.stripe\.com|target="_blank"/);
  }
});
