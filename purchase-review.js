(function () {
  "use strict";
  const byId = (key) => document.getElementById(key);
  const app = window.TOLApp;
  const code = new URLSearchParams(location.search).get("code") || "";
  const message = byId("message");
  const consent = byId("consent");
  const submit = byId("continue");
  const money = (cents) => (cents / 100).toLocaleString("en-US", {style: "currency", currency: "USD"});
  const period = (q) => q.plan === "yearly" ? "year" : "month";
  const form = byId("purchase");
  let choice, project, busy = false;
  function choose(q) {
    choice = q;
    submit.disabled = true;
    consent.checked = false;
    consent.disabled = false;
    const charge = money(q.renewal_cents) + " per " + period(q);
    const date = new Date(Date.now() + 86400000 * q.included_days);
    const first = date.toLocaleDateString("en-US", {dateStyle: "long"});
    byId("schedule").textContent = q.included_days
      ? "If you pay now, your first maintenance charge is expected on " + first + ". The 30 days start when you complete checkout."
      : "Extra storage starts today. It renews each " + period(q) + " separately from maintenance.";
    byId("terms").textContent = "I authorize Tomb of Light to use the card I choose at Stripe for " +
      (q.included_days ? "maintenance starting 30 days after purchase" : "storage starting today") +
      " at " + charge + " plus applicable tax. It renews automatically until I cancel.";
  }
  consent.addEventListener("change", () => { submit.disabled = busy || !consent.checked; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy || !choice || !consent.checked || !form.reportValidity()) return;
    busy = submit.disabled = true;
    const q = choice;
    message.textContent = "Opening secure checkout…";
    try {
      const key = "tol-purchase-" + (project || "new");
      const id = sessionStorage.getItem(key) || crypto.randomUUID();
      sessionStorage.setItem(key, id);
      const data = await app.apiRequest("/billing/guided-checkout", {
        method: "POST", body: JSON.stringify({
          code, plan: q.plan, email: byId("email").value.trim(), project_id: project || null,
          accepted: true, due_cents: q.due_cents, renewal_cents: q.renewal_cents,
          version: q.version, request_id: id,
        }),
      });
      const url = new URL(data.checkout_url);
      if (url.origin !== "https://checkout.stripe.com" || url.username || url.password ||
          !url.pathname.includes("/cs_test_")) throw new Error("Unable to verify the test checkout.");
      location.assign(url.toString());
    } catch (error) {
      message.textContent = error.message || "Unable to open checkout. Please try again.";
      message.scrollIntoView({block: "center"});
      busy = false;
      submit.disabled = !consent.checked;
    }
  });
  async function start() {
    if (!app || !window.TOL_CONFIG?.GUIDED_CHECKOUT_ENABLED || !/^[a-z0-9_]{1,64}$/.test(code)) {
      throw new Error("This test checkout is unavailable. Return to pricing to choose a package.");
    }
    const {options} = await app.apiRequest("/billing/guided-checkout/" + code);
    const q = options[0];
    const user = app.getSavedUser();
    if (q.kind === "addon") {
      project = app.getSavedUserProjectId(user);
      if (!user || !project) throw new Error("Sign in and choose a project in Billing before adding storage.");
      byId("plans").textContent = "Review your storage plan";
    }
    if (user?.email) {
      byId("email").value = user.email;
      byId("email").readOnly = true;
      byId("signin").hidden = true;
    }
    byId("title").textContent = q.name;
    byId("due").textContent = money(q.due_cents) + " due today before tax";
    byId("included").textContent = q.included_days
      ? "One-time package payment with 30 days of maintenance included."
      : "This upgrade adds storage to your selected project.";
    for (const option of options) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "radio";
      input.name = "plan";
      input.value = option.plan;
      input.required = true;
      input.addEventListener("change", () => choose(option));
      label.append(input, money(option.renewal_cents) + " per " + period(option));
      byId("choices").append(label);
    }
    message.textContent = "";
    form.hidden = false;
  }
  start().catch((error) => { message.textContent = error.message || "Unable to load this purchase."; });
})();
