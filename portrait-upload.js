(function () {
  "use strict";

  const app = window.TOLApp || window.TOLAuth;
  const authPages = window.TOLAuthPages || {};
  if (!app || typeof app.apiRequest !== "function") {
    console.error("portrait-upload.js requires app.js/auth.js first.");
    return;
  }

  const ALLOWED_PHOTO_TYPES = new Set([
    "image/jpeg",
    "image/png",
    "image/webp",
  ]);

  let currentFamilyId = "";
  let familyRevision = 0;
  let listingRevision = 0;
  let currentContext = null;
  let currentGraph = { members: [] };
  let families = [];
  const previewObjectUrls = new Map();

  function normalizeValue(value) {
    return String(value || "").trim().toLowerCase();
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function formatDate(value) {
    if (!value) return "—";
    try {
      return new Date(value).toLocaleString();
    } catch (error) {
      return String(value);
    }
  }

  function setStatus(node, message, type) {
    if (!node) return;
    if (typeof app.setStatus === "function") {
      app.setStatus(node, message, type || "info");
      return;
    }

    node.style.display = "block";
    node.textContent = message;
    node.dataset.state = type || "info";
  }

  function clearStatus(node) {
    if (!node) return;
    node.style.display = "none";
    node.textContent = "";
  }

  function uploadStatusLabel(upload) {
  const scanStatus = normalizeValue(upload.scan_status);
  if (upload.quarantined) return "blocked — security review required";
  if (normalizeValue(upload.replacement_status) === "blocked") return "replacement blocked";
  if (scanStatus === "infected") return "blocked — unsafe file detected";
  if (scanStatus === "error" || scanStatus === "skipped") {
    return "blocked — security review required";
  }
  if (!scanStatus || scanStatus === "pending") return "security scan in progress";
  if (scanStatus !== "clean") return "security status unavailable";

  const vs = normalizeValue(upload.verification_status);
  if (vs === "rejected") return "rejected";
  if (vs === "needs_correction") return "needs correction";
  if (upload.approved_for_cinematic) return "approved for cinematic use";
  if (vs === "approved") return "approved";
  if (vs === "pending") return "pending review";
  if (upload.id || upload._id) return "uploaded";
  return "pending review";
}

  function uploadResponseState(payload) {
    const statusPayload = payload?.upload_status;
    return normalizeValue(
      (statusPayload && typeof statusPayload === "object" ? statusPayload.state : statusPayload) ||
        payload?.upload?.upload_status ||
        payload?.upload?.availability_status ||
        payload?.upload?.scan_status ||
        "processing",
    );
  }

  function reportPortraitUploadResult(actionStatus, payload, replacing = false) {
    const state = uploadResponseState(payload);
    const record = payload?.replacement || payload?.upload || {};
    const replacementState = normalizeValue(record.replacement_status);
    const blockedStates = ["blocked", "quarantined", "unavailable", "infected", "error", "skipped"];
    const blocked = [state, replacementState, record.scan_status, payload?.upload_status?.scan_status]
      .some((value) => blockedStates.includes(normalizeValue(value)));
    if (record.quarantined || blocked) {
      setStatus(
        actionStatus,
        "The portrait was received but is blocked because its security or private-storage checks did not pass.",
        "error",
      );
      return;
    }
    if (replacing) {
      if (state === "pending_review" && replacementState === "pending_review" &&
          record.is_current_version === false &&
          normalizeValue(payload?.upload_status?.scan_status || record.scan_status) === "clean") {
        setStatus(actionStatus, "Replacement portrait is pending review. The current portrait remains in place.", "info");
      } else if (["rejected", "needs_correction"].includes(state) || replacementState === "rejected") {
        setStatus(actionStatus, "Replacement portrait needs correction or was rejected. Check the review details.", "error");
      } else {
        setStatus(actionStatus, "Replacement status is unconfirmed. Check the portrait list before trying again.", "info");
      }
      return;
    }
    setStatus(
      actionStatus,
      "Portrait received securely. It will appear in the family tree and cinematic viewer only after a clean scan and master approval.",
      "success",
    );
  }

  function getFamilyIdFromUrl() {
    const params = new URLSearchParams(window.location.search);
    return params.get("family_id") || "";
  }

  function setFamilyIdInUrl(familyId) {
    if (!familyId) return;
    const url = new URL(window.location.href);
    url.searchParams.set("family_id", familyId);
    window.history.replaceState({}, "", url.toString());
  }

  function getFamilyIdFromContext(context) {
    return String(
      context?.activeProject?.family_id || context?.activeProject?.familyId || "",
    ).trim();
  }

  function getProjectIdFromContext(context) {
    return String(
      context?.activeProject?.project_id ||
        context?.activeProject?.projectId ||
        context?.activeProject?.id ||
        context?.activeProject?._id ||
        context?.currentWorkspace?.projectId ||
        "",
    ).trim();
  }

  function getPackageCodeFromContext(context) {
    return normalizeValue(
      context?.packageCode ||
        context?.activeProject?.package_code ||
        context?.activeProject?.packageCode ||
        context?.resolvedEntitlements?.package_code ||
        "",
    );
  }

  function isLegacySnapshotContext(context) {
    return getPackageCodeFromContext(context) === "legacy_snapshot";
  }

  function resolveMembersFromManifest(manifest) {
    const seen = new Set();
    const members = [];
    const states = Array.isArray(manifest?.states) ? manifest.states : [];

    states.forEach(function (state) {
      const memberId = String(state?.member_id || "").trim();
      if (!memberId || seen.has(memberId)) return;
      seen.add(memberId);
      members.push({
        id: memberId,
        display_name: String(state?.title || "Portrait Subject").trim() || "Portrait Subject",
        generation: 1,
      });
    });

    const primaryMemberId = String(manifest?.primary_member_id || "").trim();
    if (primaryMemberId && !seen.has(primaryMemberId)) {
      members.unshift({
        id: primaryMemberId,
        display_name: "Portrait Subject",
        generation: 1,
      });
    }

    return members;
  }

  async function loadLegacySnapshotMembersFromManifest(familyId) {
    const projectId = getProjectIdFromContext(currentContext);
    if (!projectId) {
      return [];
    }

    const query = new URLSearchParams();
    query.set("project_id", projectId);
    if (familyId) {
      query.set("family_id", familyId);
    }

    const manifest = await app.apiRequest(`/viewer/manifest?${query.toString()}`, {
      method: "GET",
    });
    return resolveMembersFromManifest(manifest);
  }

  function withWorkspaceHref(href, context, familyIdOverride) {
    if (!href) return href;

    const familyId = String(
      familyIdOverride || getFamilyIdFromUrl() || getFamilyIdFromContext(context) || "",
    ).trim();
    const projectId = getProjectIdFromContext(context);

    if (!familyId && !projectId) {
      return href;
    }

    try {
      const url = new URL(href, window.location.href);
      if (familyId) {
        url.searchParams.set("family_id", familyId);
      }
      if (projectId) {
        url.searchParams.set("project_id", projectId);
      }
      return `${url.pathname.split("/").pop() || href}${url.search}`;
    } catch (error) {
      return href;
    }
  }

  function updateNav(context, familyIdOverride) {
    [
      "dashboard.html",
      "portrait-upload.html",
      "verification-upload.html",
      "link-keys.html",
      "tree-view.html",
      "lineage-certificate.html",
    ].forEach(function (href) {
      document
        .querySelectorAll(`.site-nav a[href^="${href}"]`)
        .forEach(function (node) {
          node.setAttribute("href", withWorkspaceHref(href, context, familyIdOverride));
        });
    });

    document.querySelectorAll("[data-portrait-dashboard-link]").forEach(function (node) {
      node.setAttribute("href", withWorkspaceHref("dashboard.html", context, familyIdOverride));
    });

    document
      .querySelectorAll("[data-portrait-verification-link]")
      .forEach(function (node) {
        node.setAttribute(
          "href",
          withWorkspaceHref("verification-upload.html", context, familyIdOverride),
        );
      });
  }

  function setNavVisible(href, isVisible) {
    document
      .querySelectorAll(`.site-nav a[href^="${href}"]`)
      .forEach(function (node) {
        node.style.display = isVisible ? "" : "none";
      });
  }

  function applyEntitlementNav(context) {
    const resolved = context?.resolvedEntitlements || {};
    if (!Object.keys(resolved).length) return;

    setNavVisible(
      "verification-upload.html",
      Boolean(resolved.can_upload_verification_docs || resolved.can_upload_portraits),
    );
    setNavVisible("link-keys.html", Boolean(resolved.can_use_link_keys));
    setNavVisible("tree-view.html", Boolean(resolved.can_build_family_tree));
    setNavVisible(
      "lineage-certificate.html",
      Boolean(resolved.can_use_lineage_certificate),
    );
  }

  async function getCurrentContext() {
    if (
      !authPages ||
      typeof authPages.fetchOrders !== "function" ||
      (typeof authPages.getDashboardContextForCurrentPage !== "function" &&
        typeof authPages.getDashboardContext !== "function")
    ) {
      return null;
    }

    const me = await app.apiRequest("/auth/me", { method: "GET" });
    const orders = await authPages.fetchOrders();

    if (typeof authPages.getDashboardContextForCurrentPage === "function") {
      return await authPages.getDashboardContextForCurrentPage(me, orders);
    }

    const hints =
      typeof authPages.getWorkspaceSelectionHints === "function"
        ? authPages.getWorkspaceSelectionHints()
        : undefined;

    return await authPages.getDashboardContext(me, orders, hints);
  }

  function getPreferredFamilyId(context) {
    return String(getFamilyIdFromUrl() || getFamilyIdFromContext(context) || "").trim();
  }

  async function ensureWorkspaceFamilyId(context) {
    const existingFamilyId = getPreferredFamilyId(context);
    if (existingFamilyId) {
      return existingFamilyId;
    }

    const projectId = getProjectIdFromContext(context);
    const lane = normalizeValue(
      context?.packageLane || context?.activeProject?.project_lane,
    );

    if (!projectId || !lane) {
      return existingFamilyId;
    }

    try {
      const manifest = await app.apiRequest(
        `/viewer/manifest?project_id=${encodeURIComponent(projectId)}`,
        { method: "GET" },
      );

      const resolvedFamilyId = String(
        manifest?.family?.id || manifest?.project?.family_id || "",
      ).trim();

      if (!resolvedFamilyId) {
        return existingFamilyId;
      }

      if (context?.activeProject) {
        context.activeProject.family_id = resolvedFamilyId;
      }

      if (context?.currentWorkspace?.activeProject) {
        context.currentWorkspace.activeProject.family_id = resolvedFamilyId;
      }

      setFamilyIdInUrl(resolvedFamilyId);
      return resolvedFamilyId;
    } catch (error) {
      console.warn("Unable to resolve workspace family via viewer manifest:", error);
      return existingFamilyId;
    }
  }

  function getDisplayName(member) {
    const full = String(member.display_name || "").trim();
    if (full) return full;

    const joined =
      `${member.first_name || ""} ${member.last_name || ""}`.trim();
    return joined || "Portrait Subject";
  }

  function sortMembers(members) {
    return [...members].sort(function (a, b) {
      const genA = Number.isFinite(Number(a.generation))
        ? Number(a.generation)
        : 999;
      const genB = Number.isFinite(Number(b.generation))
        ? Number(b.generation)
        : 999;
      if (genA !== genB) return genA - genB;
      return getDisplayName(a).localeCompare(getDisplayName(b));
    });
  }

  function setSelectOptions(selectNode, members, placeholder) {
    if (!selectNode) return;

    const currentValue = String(selectNode.value || "").trim();
    const options = sortMembers(members || [])
      .map(function (member) {
        return `<option value="${escapeHtml(member.id)}">${escapeHtml(getDisplayName(member))}</option>`;
      })
      .join("");

    selectNode.innerHTML = `<option value="">${escapeHtml(placeholder)}</option>${options}`;

    if (
      currentValue &&
      (members || []).some(function (member) {
        return String(member.id) === currentValue;
      })
    ) {
      selectNode.value = currentValue;
      return;
    }

    if ((members || []).length === 1) {
      selectNode.value = String(members[0].id || "").trim();
    }
  }

  function populateMemberSelects() {
    const members = Array.isArray(currentGraph.members)
      ? currentGraph.members
      : [];

    setSelectOptions(
      document.querySelector("[data-portrait-member-select]"),
      members,
      "Select subject",
    );
    setSelectOptions(
      document.querySelector("[data-portrait-list-member]"),
      members,
      "Select subject",
    );
    renderMemberDropboxes(members);
  }

  function renderMemberDropboxes(members) {
    const container = document.querySelector("[data-portrait-member-dropboxes]");
    if (!container) return;
    if (!Array.isArray(members) || !members.length) {
      container.innerHTML =
        '<div class="family-record-card">No family members are available for portrait upload yet.</div>';
      return;
    }

    container.innerHTML = sortMembers(members)
      .map(function (member) {
        const memberId = String(member.id || "").trim();
        const generation = Number.isFinite(Number(member.generation))
          ? `Generation ${Number(member.generation)}`
          : "Placement pending";
        return `
          <div class="family-record-card" data-portrait-dropbox-card="${escapeHtml(memberId)}">
            <span class="eyebrow">${escapeHtml(generation)}</span>
            <h3>${escapeHtml(getDisplayName(member))}</h3>
            <p class="card-copy">Portrait dropbox for this family member only.</p>
            <label>
              Choose ${escapeHtml(getDisplayName(member))}’s portrait
              <input
                type="file"
                data-portrait-dropbox-file="${escapeHtml(memberId)}"
                accept=".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"
              />
            </label>
            <button
              class="btn btn-primary"
              type="button"
              data-portrait-dropbox-upload="${escapeHtml(memberId)}"
            >
              Upload for ${escapeHtml(getDisplayName(member))}
            </button>
          </div>
        `;
      })
      .join("");
  }

  async function uploadFromNamedDropBox(button, form) {
    const revision = familyRevision;
    const actionStatus = document.querySelector("[data-portrait-action-status]");
    const memberId = String(
      button.getAttribute("data-portrait-dropbox-upload") || "",
    ).trim();
    const card = button.closest("[data-portrait-dropbox-card]");
    const input = card?.querySelector("[data-portrait-dropbox-file]");
    const file = input?.files?.[0] || null;
    const authorityAttested = Boolean(form.elements.authority_attested?.checked);
    const consentAttested = Boolean(form.elements.consent_attested?.checked);

    if (!currentFamilyId || !memberId || !file) {
      setStatus(actionStatus, "Choose a portrait inside the named family-member dropbox.", "error");
      return;
    }
    if (!authorityAttested || !consentAttested) {
      setStatus(actionStatus, "Complete both consent confirmations before uploading.", "error");
      return;
    }
    if (!validateFileType(file)) {
      setStatus(actionStatus, "Invalid file type. Allowed portrait formats are JPG, PNG, and WEBP.", "error");
      return;
    }

    const body = new FormData();
    body.append("family_id", currentFamilyId);
    body.append("member_id", memberId);
    body.append("authority_attested", "true");
    body.append("consent_attested", "true");
    body.append("file", file);

    button.disabled = true;
    try {
      setStatus(actionStatus, "Uploading portrait for the named family member...", "info");
      const payload = await app.apiRequest("/uploads/member-photo", {
        method: "POST",
        headers: { "Idempotency-Key": formIdempotencyKey(form, "portrait-upload") },
        body,
      });
      if (revision !== familyRevision) return;
      clearFormIdempotencyKey(form);
      input.value = "";
      const memberSelect = document.querySelector("[data-portrait-member-select]");
      const listMember = document.querySelector("[data-portrait-list-member]");
      if (memberSelect) memberSelect.value = memberId;
      if (listMember) listMember.value = memberId;
      if (await loadUploads()) reportPortraitUploadResult(actionStatus, payload);
    } catch (error) {
      if (revision !== familyRevision) return;
      setStatus(actionStatus, error.message || "Unable to upload portrait.", "error");
    } finally {
      button.disabled = false;
    }
  }

  function renderFamilies(preferredFamilyId) {
    const selectNode = document.querySelector("[data-portrait-family-select]");
    if (!selectNode) return;

    if (!families.length) {
      if (preferredFamilyId) {
        selectNode.innerHTML = `<option value="">Select portrait record</option>`;
        const option = document.createElement("option");
        option.value = preferredFamilyId;
        option.textContent = "Current Portrait Workspace";
        selectNode.appendChild(option);
        selectNode.value = preferredFamilyId;
        currentFamilyId = preferredFamilyId;
        updateNav(currentContext, currentFamilyId);
        return;
      }

      selectNode.innerHTML = `<option value="">No portrait records found</option>`;
      currentFamilyId = "";
      updateNav(currentContext, "");
      return;
    }

    selectNode.innerHTML = `<option value="">Select portrait record</option>`;

    families.forEach(function (family) {
      const option = document.createElement("option");
      option.value = family.id;
      option.textContent =
        family.family_name ||
        family.description ||
        family.created_by ||
        family.id;
      selectNode.appendChild(option);
    });

    if (preferredFamilyId) {
      const matched = families.some(function (family) {
        return String(family?.id || "") === preferredFamilyId;
      });

      if (!matched) {
        const option = document.createElement("option");
        option.value = preferredFamilyId;
        option.textContent = "Current Portrait Workspace";
        selectNode.appendChild(option);
      }

      selectNode.value = preferredFamilyId;
      currentFamilyId = selectNode.value || preferredFamilyId;
    } else if (families.length === 1) {
      selectNode.value = families[0].id;
      currentFamilyId = families[0].id;
    } else {
      currentFamilyId = "";
    }

    updateNav(currentContext, currentFamilyId);
  }

  function validateRequiredForm(form, statusNode) {
    if (!form) return false;

    if (typeof form.reportValidity === "function" && !form.reportValidity()) {
      setStatus(
        statusNode,
        "Please complete the required fields and confirmations before uploading.",
        "error",
      );
      return false;
    }

    return true;
  }

  function validateFileType(file) {
    if (!file) return false;

    const type = String(file.type || "").toLowerCase();
    if (type && ALLOWED_PHOTO_TYPES.has(type)) {
      return true;
    }

    const name = String(file.name || "").toLowerCase();
    return [".jpg", ".jpeg", ".png", ".webp"].some(function (ext) {
      return name.endsWith(ext);
    });
  }

  async function loadFamilies(preferredFamilyId) {
    const pageStatus = document.querySelector("[data-portrait-page-status]");
    const actionStatus = document.querySelector("[data-portrait-action-status]");

    try {
      clearStatus(actionStatus);

      families = await app.apiRequest("/families", { method: "GET" });
      if (!Array.isArray(families)) {
        families = [];
      }

      renderFamilies(preferredFamilyId);

      pageStatus.textContent = families.length
        ? `Loaded ${families.length} portrait record(s).`
        : preferredFamilyId
          ? "Loaded your current portrait workspace."
          : "No portrait records are available yet.";
    } catch (error) {
      console.error("Failed to load portrait records:", error);
      pageStatus.textContent = "Unable to load portrait records.";
      setStatus(
        actionStatus,
        error.message || "Unable to load portrait records.",
        "error",
      );
    }
  }

  // A late response must never restore another subject's portrait controls.
  function resetPortraitListing() {
    listingRevision++;
    clearProtectedPreviews();
    document.querySelector("[data-portrait-uploads-list]")?.replaceChildren();
    const empty = document.querySelector("[data-portrait-uploads-empty]");
    if (empty) empty.style.display = "none";
    clearStatus(document.querySelector("[data-portrait-action-status]"));
  }

  function resetPortraitFamily() {
    familyRevision++;
    resetPortraitListing();
    currentFamilyId = "";
    currentGraph = { members: [] };
    const form = document.querySelector("[data-portrait-upload-form]");
    form?.reset();
    clearFormIdempotencyKey(form);
    populateMemberSelects();
  }

  async function loadFamilyGraph() {
    const familySelect = document.querySelector("[data-portrait-family-select]");
    const pageStatus = document.querySelector("[data-portrait-page-status]");
    const actionStatus = document.querySelector("[data-portrait-action-status]");

    const familyId = String(familySelect ? familySelect.value : "").trim();
    if (!familyId) {
      setStatus(actionStatus, "Please select a portrait record first.", "error");
      return;
    }

    const revision = ++familyRevision;
    try {
      clearStatus(actionStatus);
      setFamilyIdInUrl(familyId);
      updateNav(currentContext, familyId);

      let members = [];
      if (isLegacySnapshotContext(currentContext)) {
        members = await loadLegacySnapshotMembersFromManifest(familyId);
      } else {
        const projectId = getProjectIdFromContext(currentContext);
        if (projectId) {
          try {
            const manifest = await app.apiRequest(
              `/viewer/manifest?project_id=${encodeURIComponent(projectId)}&family_id=${encodeURIComponent(familyId)}`,
              { method: "GET" },
            );
            const canBuildFamilyTree = Boolean(
              currentContext?.resolvedEntitlements?.can_build_family_tree,
            );
            if (
              normalizeValue(manifest?.mode) === "secure_share" ||
              !canBuildFamilyTree
            ) {
              members = resolveMembersFromManifest(manifest);
            }
          } catch (manifestError) {
            console.warn("Portrait manifest member resolution failed:", manifestError);
          }
        }

        if (!members.length) {
          let graph = await app.apiRequest(
            `/families/${encodeURIComponent(familyId)}/graph`,
            { method: "GET" },
          );

          members = Array.isArray(graph.members) ? graph.members : [];

          if (!members.length) {
            if (projectId) {
              try {
                await app.apiRequest(
                  `/viewer/manifest?project_id=${encodeURIComponent(projectId)}&family_id=${encodeURIComponent(familyId)}`,
                  { method: "GET" },
                );
                graph = await app.apiRequest(
                  `/families/${encodeURIComponent(familyId)}/graph`,
                  { method: "GET" },
                );
                members = Array.isArray(graph.members) ? graph.members : [];
              } catch (retryError) {
                console.warn("Portrait member backfill retry failed:", retryError);
              }
            }
          }
        }
      }

      if (revision !== familyRevision) return;
      currentFamilyId = familyId;
      currentGraph = { members };
      populateMemberSelects();

      if (members.length) {
        const firstMember = String(members[0]?.id || "").trim();
        const listMember = document.querySelector("[data-portrait-list-member]");
        if (members.length === 1 && listMember && firstMember) {
          listMember.value = firstMember;
          const loaded = await loadUploads();
          if (!loaded || revision !== familyRevision) return;
        }

        pageStatus.textContent = "Portrait record loaded successfully.";
        setStatus(actionStatus, "Portrait record loaded successfully.", "success");
      } else {
        pageStatus.textContent =
          "Portrait record loaded, but no subject record was found yet.";
        setStatus(
          actionStatus,
          "Portrait record loaded, but no subject is available yet for uploads. Please refresh or contact Tomb of Light support if this workspace was just provisioned.",
          "error",
        );
      }
    } catch (error) {
      if (revision !== familyRevision) return;
      console.error("Failed to load portrait record:", error);
      setStatus(
        actionStatus,
        error.message || "Unable to load portrait record.",
        "error",
      );
    }
  }

  async function handlePortraitUploadSubmit(event) {
    const revision = familyRevision;
    event.preventDefault();

    const form = event.currentTarget;
    const actionStatus = document.querySelector("[data-portrait-action-status]");

    if (!validateRequiredForm(form, actionStatus)) {
      return;
    }

    if (!currentFamilyId) {
      setStatus(
        actionStatus,
        "Load the portrait record before uploading a portrait.",
        "error",
      );
      return;
    }

    const memberId = String(form.member_id.value || "").trim();
    const fileInput = form.querySelector('input[name="photo_file"]');
    const file = fileInput && fileInput.files ? fileInput.files[0] : null;

    if (!memberId || !file) {
      setStatus(actionStatus, "Portrait subject and file are required.", "error");
      return;
    }

    if (!validateFileType(file)) {
      setStatus(
        actionStatus,
        "Invalid file type. Allowed portrait formats are JPG, PNG, and WEBP.",
        "error",
      );
      return;
    }

    const body = new FormData();
    body.append("family_id", currentFamilyId);
    body.append("member_id", memberId);
    body.append(
      "authority_attested",
      form.elements.authority_attested.checked ? "true" : "false",
    );
    body.append(
      "consent_attested",
      form.elements.consent_attested.checked ? "true" : "false",
    );
    body.append("file", file);

    try {
      setStatus(actionStatus, "Uploading portrait...", "info");

      const payload = await app.apiRequest("/uploads/member-photo", {
        method: "POST",
        headers: { "Idempotency-Key": formIdempotencyKey(form, "portrait-upload") },
        body,
      });

      if (revision !== familyRevision) return;
      clearFormIdempotencyKey(form);
      form.reset();

      const memberSelect = document.querySelector("[data-portrait-member-select]");
      const listMember = document.querySelector("[data-portrait-list-member]");
      if (memberSelect) memberSelect.value = memberId;
      if (listMember) listMember.value = memberId;

      if (await loadUploads()) reportPortraitUploadResult(actionStatus, payload);
    } catch (error) {
      if (revision !== familyRevision) return;
      console.error("Portrait upload failed:", error);
      setStatus(
        actionStatus,
        error.message || "Unable to upload portrait.",
        "error",
      );
    }
  }

  function protectedUploadUrl(uploadId, preview) {
    const base =
      typeof app.getApiBaseUrl === "function" ? app.getApiBaseUrl() : "";
    const operation = preview ? "preview" : "download";
    return `${base}/uploads/${encodeURIComponent(uploadId || "")}/${operation}`;
  }

  async function fetchProtectedUpload(uploadId, preview) {
    const token = app.getToken ? app.getToken() : "";
    const response = await fetch(protectedUploadUrl(uploadId, preview), {
      method: "GET",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      credentials: "include",
      cache: "no-store",
    });
    if (!response.ok) {
      throw new Error("Unable to open this protected portrait.");
    }
    return response.blob();
  }

  function clearProtectedPreviews() {
    previewObjectUrls.forEach(function (url) {
      window.URL.revokeObjectURL(url);
    });
    previewObjectUrls.clear();
  }

  async function loadProtectedPortraitPreviews() {
    const nodes = document.querySelectorAll("[data-portrait-secure-preview-id]");
    await Promise.all(
      Array.from(nodes).map(async function (node) {
        const uploadId = node.getAttribute("data-portrait-secure-preview-id") || "";
        try {
          const blob = await fetchProtectedUpload(uploadId, true);
          if (!node.isConnected) return;
          const url = window.URL.createObjectURL(blob);
          previewObjectUrls.set(uploadId, url);
          node.src = url;
          node.hidden = false;
          node.parentElement?.querySelector("[data-portrait-preview-loading]")?.remove();
        } catch (error) {
          const container = node.parentElement;
          node.remove();
          if (container) container.textContent = "Protected preview unavailable. Download or try again.";
        }
      }),
    );
  }

  function createIdempotencyKey(prefix) {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return `${prefix}-${window.crypto.randomUUID()}`;
    }
    return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  function formIdempotencyKey(form, prefix) {
    if (form && !form.dataset.idempotencyChangeBound) {
      form.dataset.idempotencyChangeBound = "true";
      form.addEventListener("change", function () {
        delete form.dataset.pendingIdempotencyKey;
      });
    }
    if (!form?.dataset.pendingIdempotencyKey) {
      form.dataset.pendingIdempotencyKey = createIdempotencyKey(prefix);
    }
    return form.dataset.pendingIdempotencyKey;
  }

  function clearFormIdempotencyKey(form) {
    if (form) delete form.dataset.pendingIdempotencyKey;
  }

  async function replacePortrait(uploadId, input) {
    const revision = listingRevision;
    const actionStatus = document.querySelector("[data-portrait-action-status]");
    const file = input?.files?.[0];
    if (!file) return;
    if (!ALLOWED_PHOTO_TYPES.has(normalizeValue(file.type))) {
      setStatus(actionStatus, "Replacement portraits must be JPG, PNG, or WEBP.", "error");
      input.value = "";
      return;
    }
    const confirmed = window.confirm(
      "Select OK to confirm both statements and upload this replacement portrait.\n\n" +
      "I confirm that I have the lawful right and authority to upload this image and, where required, " +
      "permission from the living individual involved or from the parent or legal guardian of a minor.\n\n" +
      "I understand that Tomb of Light may review uploaded materials for workflow, support, security, " +
      "fraud prevention, compliance, and service fulfillment.",
    );
    if (!confirmed) {
      input.value = "";
      setStatus(actionStatus, "Portrait replacement canceled. No file was uploaded.", "info");
      return;
    }
    const body = new FormData();
    body.append("file", file, file.name);
    body.append("consent_attested", String(confirmed));
    body.append("authority_attested", String(confirmed));
    const fileSignature = [file.name, file.size, file.type, file.lastModified].join(":");
    if (input.dataset.idempotencyFileSignature !== fileSignature) {
      input.dataset.idempotencyFileSignature = fileSignature;
      input.dataset.idempotencyKey = createIdempotencyKey("portrait-replace");
    }
    try {
      setStatus(actionStatus, "Uploading replacement portrait as a new version...", "info");
      const payload = await app.apiRequest(
        `/uploads/${encodeURIComponent(uploadId)}/replace`,
        {
          method: "POST",
          headers: { "Idempotency-Key": input.dataset.idempotencyKey },
          body,
        },
      );
      if (revision !== listingRevision) return;
      delete input.dataset.idempotencyKey;
      delete input.dataset.idempotencyFileSignature;
      input.value = "";
      if (await loadUploads()) reportPortraitUploadResult(actionStatus, payload, true);
    } catch (error) {
      if (revision !== listingRevision) return;
      setStatus(actionStatus, error.message || "Unable to replace portrait.", "error");
    }
  }

  async function deletePortrait(uploadId, filename) {
    const revision = listingRevision;
    const actionStatus = document.querySelector("[data-portrait-action-status]");
    if (!window.confirm(`Permanently delete ${filename || "this portrait"}? This cannot be undone.`)) {
      return;
    }
    try {
      setStatus(actionStatus, "Deleting portrait...", "info");
      await app.apiRequest(`/uploads/${encodeURIComponent(uploadId)}`, { method: "DELETE" });
      if (revision !== listingRevision) return;
      setStatus(actionStatus, "Portrait deleted.", "success");
      await loadUploads();
    } catch (error) {
      if (revision !== listingRevision) return;
      setStatus(actionStatus, error.message || "Unable to delete portrait.", "error");
    }
  }

  function renderUploads(uploads) {
    const listNode = document.querySelector("[data-portrait-uploads-list]");
    const emptyNode = document.querySelector("[data-portrait-uploads-empty]");
    if (!listNode) return;

    if (!Array.isArray(uploads) || !uploads.length) {
      listNode.innerHTML = "";
      if (emptyNode) emptyNode.style.display = "block";
      return;
    }

    if (emptyNode) emptyNode.style.display = "none";

    listNode.innerHTML = uploads
      .map(function (upload, index) {
        const attestationsComplete = Boolean(
          upload.consent_attested && upload.authority_attested,
        );
        const uploadId = String(upload.id || upload._id || "");
        const permissions = upload.permissions || {};
        const preview = permissions.can_preview === true && String(upload.content_type || "").startsWith("image/")
          ? `<div class="helper" style="display:block;margin:0 0 1rem;min-height:120px;">
                 <span data-portrait-preview-loading>Loading protected portrait...</span>
                 <img
                   hidden
                   data-portrait-secure-preview-id="${escapeHtml(uploadId)}"
                   alt="${escapeHtml(upload.original_filename || "Uploaded portrait")}"
                   style="width: 100%; max-height: 260px; object-fit: cover; border-radius: 8px; border: 1px solid rgba(255,255,255,0.08);"
                 />
               </div>`
          : "";

        return `
          <div class="family-record-card">
            <div class="card-number">${index + 1}</div>
            ${preview}
            <h3>${escapeHtml(upload.original_filename || "Uploaded Portrait")}</h3>
            <p class="card-copy"><strong>Status:</strong> ${escapeHtml(uploadStatusLabel(upload))}</p>
            <p class="card-copy"><strong>Category:</strong> ${escapeHtml(upload.category || "member_photo")}</p>
            <p class="card-copy"><strong>Content Type:</strong> ${escapeHtml(upload.content_type || "—")}</p>
            <p class="card-copy"><strong>Size:</strong> ${escapeHtml(upload.size_bytes ?? "—")}</p>
            <p class="card-copy"><strong>Uploaded By:</strong> ${escapeHtml(upload.uploaded_by || "—")}</p>
            <p class="card-copy"><strong>Created:</strong> ${escapeHtml(formatDate(upload.created_at))}</p>
            <p class="card-copy"><strong>Version:</strong> ${escapeHtml(upload.version || 1)}${upload.is_current_version === false ? " — previous" : " — current"}</p>
            <p class="card-copy"><strong>Consent:</strong> ${upload.consent_attested ? "Recorded" : "Missing"}</p>
            <p class="card-copy"><strong>Upload authority:</strong> ${upload.authority_attested ? "Recorded" : "Missing"}</p>

            <div class="inline-actions" style="margin-top: 1rem">
              ${permissions.can_download === true ? `<button
                class="btn btn-secondary"
                type="button"
                data-download-upload-id="${escapeHtml(upload.id || "")}"
                data-download-upload-name="${escapeHtml(upload.original_filename || "download")}"
              >
                Download
              </button>` : ""}
              ${permissions.can_replace === true && upload.is_current_version !== false ? `<button
                class="btn btn-primary"
                type="button"
                data-replace-portrait-id="${escapeHtml(uploadId)}"
              >Replace with New Version</button>` : ""}
              ${permissions.can_delete === true ? `<button
                class="btn btn-secondary"
                type="button"
                data-delete-portrait-id="${escapeHtml(uploadId)}"
                data-delete-portrait-name="${escapeHtml(upload.original_filename || "this portrait")}"
              >Delete</button>` : ""}
              ${
                attestationsComplete
                  ? ""
                  : `<button
                      class="btn btn-primary"
                      type="button"
                      data-attest-upload-id="${escapeHtml(upload.id || "")}"
                    >
                      Record Required Attestations
                    </button>`
              }
            </div>
            <input hidden type="file" accept=".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp" data-portrait-replacement-file="${escapeHtml(uploadId)}" />
          </div>
        `;
      })
      .join("");
    loadProtectedPortraitPreviews();
  }

  async function attestExistingPortrait(uploadId) {
    const revision = listingRevision;
    const actionStatus = document.querySelector("[data-portrait-action-status]");
    const form = document.querySelector("[data-portrait-upload-form]");
    const authorityAttested = Boolean(form?.elements?.authority_attested?.checked);
    const consentAttested = Boolean(form?.elements?.consent_attested?.checked);
    if (!authorityAttested || !consentAttested) {
      setStatus(
        actionStatus,
        "Read and select both portrait consent confirmations before recording attestations.",
        "error",
      );
      form?.elements?.authority_attested?.focus();
      return;
    }
    if (!window.confirm("Record your consent and upload-authority attestations for this existing portrait?")) {
      return;
    }
    try {
      setStatus(actionStatus, "Recording portrait attestations...", "info");
      await app.apiRequest(
        `/uploads/${encodeURIComponent(uploadId)}/portrait-attestations`,
        {
          method: "POST",
          body: JSON.stringify({
            consent_attested: true,
            authority_attested: true,
          }),
        },
      );
      if (revision !== listingRevision) return;
      setStatus(
        actionStatus,
        "Attestations recorded. The portrait can proceed after a clean security scan and master review.",
        "success",
      );
      await loadUploads();
    } catch (error) {
      if (revision !== listingRevision) return;
      setStatus(
        actionStatus,
        error.message || "Unable to record portrait attestations.",
        "error",
      );
    }
  }

  async function loadUploads() {
    resetPortraitListing();
    const revision = listingRevision;
    const memberSelect = document.querySelector("[data-portrait-list-member]");
    const actionStatus = document.querySelector("[data-portrait-action-status]");

    const memberId = String(memberSelect ? memberSelect.value : "").trim();
    if (!memberId) {
      setStatus(
        actionStatus,
        "Select a portrait subject before loading uploads.",
        "error",
      );
      return;
    }

    try {
      setStatus(actionStatus, "Loading portrait uploads...", "info");

      const payload = await app.apiRequest(
        `/uploads/member/${encodeURIComponent(memberId)}?category=member_photo`,
        { method: "GET" },
      );

      if (revision !== listingRevision) return;
      renderUploads(Array.isArray(payload.uploads) ? payload.uploads : []);
      setStatus(actionStatus, "Portrait uploads loaded successfully.", "success");
      return true;
    } catch (error) {
      if (revision !== listingRevision) return;
      console.error("Load portrait uploads failed:", error);
      setStatus(
        actionStatus,
        error.message || "Unable to load portrait uploads.",
        "error",
      );
    }
  }

  async function downloadUpload(uploadId, originalFilename) {
    const revision = listingRevision;
    const actionStatus = document.querySelector("[data-portrait-action-status]");

    if (!uploadId) {
      setStatus(actionStatus, "Missing upload id.", "error");
      return;
    }

    try {
      setStatus(actionStatus, "Downloading portrait...", "info");

      const blob = await fetchProtectedUpload(uploadId);
      if (revision !== listingRevision) return;
      const objectUrl = window.URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = originalFilename || "portrait-download";
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(function () {
        window.URL.revokeObjectURL(objectUrl);
      }, 1000);

      setStatus(actionStatus, "Download started.", "success");
    } catch (error) {
      if (revision !== listingRevision) return;
      console.error("Portrait download failed:", error);
      setStatus(
        actionStatus,
        error.message || "Unable to download portrait.",
        "error",
      );
    }
  }

  async function setupPortraitUploadPage() {
    const page = document.querySelector("[data-portrait-upload-page]");
    if (!page) return;

    try {
      const token = app.getToken ? app.getToken() : null;
      if (!token) {
        window.location.href = "signin.html";
        return;
      }

      await app.apiRequest("/auth/me", { method: "GET" });
      try {
        currentContext = await getCurrentContext();
      } catch (error) {
        currentContext = null;
      }

      const preferredFamilyId = await ensureWorkspaceFamilyId(currentContext);
      updateNav(currentContext, preferredFamilyId);
      applyEntitlementNav(currentContext);
      await loadFamilies(preferredFamilyId);

      const loadFamilyButton = document.querySelector("[data-portrait-load-family]");
      const uploadForm = document.querySelector("[data-portrait-upload-form]");
      const loadUploadsButton = document.querySelector("[data-portrait-load-uploads]");
      const familySelect = document.querySelector("[data-portrait-family-select]");

      if (loadFamilyButton) {
        loadFamilyButton.addEventListener("click", function () {
          loadFamilyGraph();
        });
      }

      if (uploadForm) {
        uploadForm.addEventListener("submit", handlePortraitUploadSubmit);
        uploadForm.addEventListener("click", function (event) {
          const button = event.target.closest("[data-portrait-dropbox-upload]");
          if (!button) return;
          uploadFromNamedDropBox(button, uploadForm);
        });
      }

      if (loadUploadsButton) {
        loadUploadsButton.addEventListener("click", function () {
          loadUploads();
        });
      }

      document.addEventListener("click", function (event) {
        const replaceButton = event.target.closest("[data-replace-portrait-id]");
        if (replaceButton) {
          replaceButton
            .closest(".family-record-card")
            ?.querySelector("[data-portrait-replacement-file]")
            ?.click();
          return;
        }
        const deleteButton = event.target.closest("[data-delete-portrait-id]");
        if (deleteButton) {
          deletePortrait(
            deleteButton.getAttribute("data-delete-portrait-id") || "",
            deleteButton.getAttribute("data-delete-portrait-name") || "",
          );
          return;
        }
        const attestationButton = event.target.closest("[data-attest-upload-id]");
        if (attestationButton) {
          attestExistingPortrait(
            attestationButton.getAttribute("data-attest-upload-id") || "",
          );
          return;
        }
        const downloadButton = event.target.closest("[data-download-upload-id]");
        if (!downloadButton) return;

        downloadUpload(
          downloadButton.getAttribute("data-download-upload-id"),
          downloadButton.getAttribute("data-download-upload-name"),
        );
      });

      document.addEventListener("change", function (event) {
        const input = event.target.closest("[data-portrait-replacement-file]");
        if (!input?.isConnected) return;
        replacePortrait(
          input.getAttribute("data-portrait-replacement-file") || "",
          input,
        );
      });
      window.addEventListener("pagehide", clearProtectedPreviews);

      document.querySelector("[data-portrait-list-member]")?.addEventListener("change", resetPortraitListing);
      if (familySelect) {
        familySelect.addEventListener("change", function () {
          resetPortraitFamily();
          const pageStatus = document.querySelector("[data-portrait-page-status]");
          if (pageStatus) pageStatus.textContent = "Load the selected portrait record to see its subjects.";
          updateNav(currentContext, familySelect.value);
        });
      }

      if (familySelect && familySelect.value) {
        await loadFamilyGraph();
      }
    } catch (error) {
      console.error("Portrait upload page setup failed:", error);
      const pageStatus = document.querySelector("[data-portrait-page-status]");
      const actionStatus = document.querySelector("[data-portrait-action-status]");

      if (pageStatus) {
        pageStatus.textContent = "Portrait workspace could not be loaded.";
      }

      setStatus(
        actionStatus,
        error.message || "Unable to load portrait workspace.",
        "error",
      );
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    setupPortraitUploadPage();
  });
})();
