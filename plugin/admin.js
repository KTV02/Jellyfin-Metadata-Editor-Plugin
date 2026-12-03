"use strict";

const byId = id => document.getElementById(id);
const identityEndpoint = new URL("../../System/Info/Public", document.URL);
const editorEndpoint = new URL("../", document.URL);
const roleNames = { viewer: "Viewer", editor: "Editor", reviewer: "Reviewer" };
const reviewOperations = {
  update: "Metadata edits", image_upload: "Artwork uploads", image_remote: "Remote artwork",
  image_delete: "Artwork removal", revert: "Undo"
};
const mib = 1024 * 1024;
const advanced = [
  ["Sessions and refresh", [
    ["sessionIdleSeconds", "Idle timeout (seconds)", "number", 300, 86400],
    ["sessionAbsoluteSeconds", "Maximum session lifetime (seconds)", "number", 600, 604800],
    ["bulkMaxEpisodes", "Episodes per season refresh", "number", 1, 20000],
    ["bulkCooldownSeconds", "Season refresh cooldown (seconds)", "number", 0, 86400],
    ["bulkRefuseWhileTranscoding", "Pause season refresh while Jellyfin transcodes for a viewer", "checkbox"]
  ]],
  ["Artwork and protected tags", [
    ["protectedTags", "Protected tags (one per line)", "list"],
    ["remoteImageHosts", "Allowed remote image hosts (one per line)", "list"],
    ["uploadMaxBytes", "Maximum upload (MiB)", "number", 0.0625, 50, mib]
  ]],
  ["Retention and queue limits", [
    ["pendingRetentionDays", "Pending review expiry (days)", "number", 1, 365],
    ["pendingMaxRequests", "Maximum pending reviews", "number", 1, 1000],
    ["pendingArtworkMaxBytes", "Pending artwork budget (MiB)", "number", 0, 1024, mib],
    ["auditRetentionDays", "Activity retention (days)", "number", 30, 36500],
    ["securityRetentionDays", "Security event retention (days)", "number", 7, 36500],
    ["artworkHistoryMaxBytes", "Artwork history budget (MiB)", "number", 0, 8192, mib]
  ]]
];
const advancedFields = advanced.flatMap(([, fields]) => fields);
let serverId;
let data;
let selectedUserId;
let savedGrantDraft;
let grantBusy = false;
let auditLoaded = false;
let auditBusy = false;
let auditCursor;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function feedback(id, message, tone = "") {
  const target = byId(id);
  target.textContent = message;
  target.dataset.tone = tone;
}

function token() {
  let access;
  try {
    const stored = JSON.parse(localStorage.getItem("jellyfin_credentials") || "{}");
    access = stored.Servers?.find(server => server.Id === serverId)?.AccessToken;
  } catch {
    // A missing or unreadable Web session can be renewed through Jellyfin.
  }
  if (typeof access !== "string" || !/^[A-Za-z0-9]{16,128}$/.test(access))
    throw new Error("Open Jellyfin Web at this address, sign in as an administrator, then try again here.");
  return access;
}

async function api(path, body) {
  const headers = {
    Authorization: `MediaBrowser Client="Metadata Editor Administration", Device="Browser", Version="1.0", Token="${token()}"`,
    "X-Requested-With": "jme"
  };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(new URL("admin/" + path, editorEndpoint), {
    method: body === undefined ? "GET" : "POST",
    headers, body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store", redirect: "error"
  });
  if (response.status === 401 || response.status === 403)
    throw new Error("Open Jellyfin Web at this address and sign in as a server administrator.");
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) throw new Error(result?.message || "Administration request failed. Try again.");
  return result;
}

function confirmAction(title, message, action) {
  const dialog = byId("confirmation");
  if (dialog.open) return Promise.resolve(false);
  byId("confirm-title").textContent = title;
  byId("confirm-message").textContent = message;
  byId("confirm-action").textContent = action;
  dialog.returnValue = "";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    dialog.showModal();
  });
}

function describeGrant(user, grant) {
  if (!user || user.unavailable) return "Account unavailable";
  if (user.disabled) return "Disabled in Jellyfin";
  if (!grant) return "No access";
  if (grant.withheld) return "Imported · needs confirmation";
  if (data.settings.requireTailnetIdentity && !grant.tailnetLogins.length) return "Tailnet login required";
  if (!data.settings.requireTailnetIdentity && grant.tailnetLogins.length) return "Tailnet mode required";
  return roleNames[grant.role] + (grant.reviewRequired ? " · review required" : "");
}

function currentGrant() {
  return data.grants.find(grant => grant.userId === selectedUserId);
}

function currentUser() {
  return data.users.find(user => user.id === selectedUserId);
}

function renderReadiness() {
  const { enabled, publicOrigin, requireTailnetIdentity } = data.settings;
  const activeUsers = new Set(data.users.filter(user => !user.disabled).map(user => user.id));
  const eligible = data.grants.filter(grant =>
    activeUsers.has(grant.userId) && !grant.withheld && requireTailnetIdentity === (grant.tailnetLogins.length > 0)
  ).length;

  let title = "Editor enabled";
  let detail = `Access configured for ${eligible} ${eligible === 1 ? "account" : "accounts"}.`;
  let ready = false;
  if (!enabled) {
    title = "Editor sign-in paused";
    detail = "Enable Metadata Editor in Settings to let users sign in.";
  } else if (requireTailnetIdentity && !data.tailnetProxyKeyReady) {
    title = "Tailnet gateway needed";
    detail = "Open Jellyfin setup to check the connection, or change the sign-in policy in Settings.";
  } else if (!eligible) {
    title = "No accounts ready to sign in";
    detail = "Select a Jellyfin account and save its access below.";
  } else {
    ready = true;
    if (publicOrigin && publicOrigin !== location.origin) detail += " Users need the editor address shown here.";
  }
  byId("editor-indicator").dataset.tone = ready ? "success" : "warning";
  byId("editor-state").textContent = title;
  byId("editor-state-help").textContent = detail;

  const url = new URL(editorEndpoint);
  if (publicOrigin) {
    try {
      const configured = new URL(publicOrigin);
      if (configured.protocol === "https:" && !configured.username && !configured.password) {
        url.hostname = configured.hostname;
        url.port = configured.port;
      }
    } catch {
      // Keep the address of the current Jellyfin instance if saved configuration is unreadable.
    }
  }
  byId("editor-address").textContent = url.href;
  byId("editor-link").href = url.href;
}

function renderAccounts() {
  const grants = new Map(data.grants.map(grant => [grant.userId, grant]));
  const known = new Set(data.users.map(user => user.id));
  const unavailable = data.grants.filter(grant => !known.has(grant.userId))
    .map(grant => ({ id: grant.userId, name: grant.name, unavailable: true }));
  const search = byId("user-search").value.trim().toLowerCase();
  const accounts = [...data.users, ...unavailable]
    .filter(user => user.name.toLowerCase().includes(search))
    .sort((a, b) => a.name.localeCompare(b.name));
  const list = byId("user-list");
  list.replaceChildren(...accounts.map(user => {
    const grant = grants.get(user.id);
    const item = element("li");
    const button = element("button", "", "account");
    button.type = "button";
    button.dataset.userId = user.id;
    button.setAttribute("aria-pressed", String(user.id === selectedUserId));
    const status = element("small", describeGrant(user, grant));
    if (user.disabled || user.unavailable || grant?.withheld) status.dataset.tone = "warning";
    button.append(element("span", user.name, "account-name"), status);
    item.append(button);
    return item;
  }));
  list.hidden = accounts.length === 0;
  byId("no-users").hidden = accounts.length !== 0;
}

function checkControl(name, value) {
  const input = element("input");
  input.type = "checkbox";
  input.name = name;
  input.value = value;
  return input;
}

function libraryControls(grant) {
  const known = new Set(data.libraries.map(library => library.id));
  const selected = new Set(grant?.libraryIds || []);
  // Keep unavailable IDs selected until the admin explicitly changes the scope.
  const unavailable = [...selected].filter(id => !known.has(id));
  const choices = [
    ...data.libraries,
    ...unavailable.map(id => ({ id, name: `Unavailable library (${id})`, unavailable: true }))
  ];
  byId("library-toggles").replaceChildren(...choices.map(library => {
    const input = checkControl("library", library.id);
    input.checked = selected.has(library.id);
    if (library.unavailable) input.dataset.unavailable = "true";
    const label = element("label", "", "check");
    label.append(input, element("span", library.name));
    return label;
  }));
  if (!choices.length) byId("library-toggles").append(element("p", "No supported libraries are available.", "help"));
}

function renderGrantStatus() {
  byId("grant-status").textContent = currentGrant() || currentUser()
    ? describeGrant(currentUser(), currentGrant())
    : "Choose a Jellyfin account to manage its access.";
  byId("tailnet-help").textContent = data.settings.requireTailnetIdentity
    ? "Enter the verified Tailnet logins for this account, separated by commas. Sign-in requires a matching login."
    : "Separate logins with commas. A bound account can sign in only in verified Tailnet identity mode.";
}

function updateGrantControls() {
  const form = byId("grant");
  const editor = form.elements.role.value === "editor";
  byId("review").disabled = !editor;
  byId("review-option").hidden = !editor;
  byId("library-toggles").hidden = form.elements.scope.value !== "selected";
}

function grantPayload() {
  const form = byId("grant");
  const role = form.elements.role.value;
  return {
    role,
    libraryIds: form.elements.scope.value === "all" ? [] :
      [...form.querySelectorAll('input[name="library"]:checked')].map(input => input.value),
    tailnetLogins: byId("tailnet").value.split(",").map(value => value.trim()).filter(Boolean),
    note: byId("note").value.trim(),
    reviewRequired: role === "editor" && byId("review").checked,
    confirmPolicy: byId("confirm-policy").checked
  };
}

function showGrant() {
  const user = currentUser();
  const grant = currentGrant();
  const form = byId("grant");
  byId("grant-title").textContent = user?.name || grant?.name || "Library access";
  renderGrantStatus();
  form.hidden = !user && !grant;
  byId("grant-fields").hidden = !user;
  byId("save-grant").hidden = !user;
  byId("revoke").hidden = !grant;
  form.elements.role.value = grant?.role || "viewer";
  form.elements.scope.value = (grant ? grant.libraryIds.length > 0 : data.libraries.length > 0) ? "selected" : "all";
  byId("review").checked = !!grant?.reviewRequired;
  byId("note").value = grant?.note || "";
  byId("tailnet").value = grant?.tailnetLogins.join(", ") || "";
  byId("grant-options").open = data.settings.requireTailnetIdentity || !!grant?.tailnetLogins.length || !!grant?.note;
  byId("confirm-grant").hidden = !grant?.withheld;
  byId("confirm-policy").checked = false;
  libraryControls(grant);
  updateGrantControls();
  savedGrantDraft = JSON.stringify(grantPayload());
  feedback("grant-feedback", "");
}

async function selectUser(event) {
  const button = event.target.closest("button[data-user-id]");
  if (!button || grantBusy || selectedUserId === button.dataset.userId) return;
  if (currentUser() && JSON.stringify(grantPayload()) !== savedGrantDraft
      && !await confirmAction("Discard unsaved access changes?", "Changing accounts will discard this draft.", "Discard draft")) return;
  selectedUserId = button.dataset.userId;
  // Retain the focused account button while updating its selected state.
  for (const account of byId("user-list").querySelectorAll(".account"))
    account.setAttribute("aria-pressed", String(account === button));
  showGrant();
  byId("grant-title").focus();
}

async function saveGrant(event) {
  event.preventDefault();
  const user = currentUser();
  if (grantBusy || !user) return;
  const payload = grantPayload();
  const scope = byId("grant").elements.scope.value;
  if (scope === "selected" && !payload.libraryIds.length) {
    feedback("grant-feedback", "Choose at least one library, or select All visible libraries.", "error");
    byId("library-toggles").querySelector("input")?.focus();
    return;
  }
  if (scope === "selected" && byId("library-toggles").querySelector("input[data-unavailable]:checked")) {
    feedback("grant-feedback", "Deselect unavailable libraries before saving.", "error");
    return;
  }
  if (currentGrant()?.withheld && !payload.confirmPolicy) {
    feedback("grant-feedback", "Confirm the imported grant before saving.", "error");
    byId("confirm-policy").focus();
    return;
  }
  await changeGrant(payload, `Access saved for ${user.name}.`);
}

async function revokeAccess() {
  const grant = currentGrant();
  if (grantBusy || !grant) return;
  if (!await confirmAction(`Revoke access for ${grant.name}?`,
    "This ends their editor sessions and closes their pending edit requests. Their Jellyfin account stays active.", "Revoke access")) return;
  await changeGrant({ revoke: true }, `Access revoked for ${grant.name}.`);
}

async function changeGrant(payload, success) {
  const userId = selectedUserId;
  grantBusy = true;
  byId("grant-fields").disabled = true;
  byId("save-grant").disabled = true;
  byId("revoke").disabled = true;
  feedback("grant-feedback", payload.revoke ? "Revoking access…" : "Saving access…");
  try {
    await api("grants/" + encodeURIComponent(userId), payload);
    data.grants = data.grants.filter(grant => grant.userId !== userId);
    if (!payload.revoke) {
      const { role, libraryIds, tailnetLogins, reviewRequired, note } = payload;
      data.grants.push({ userId, name: currentUser().name, role, libraryIds, tailnetLogins, reviewRequired, note, withheld: false });
    }
    renderAccounts();
    renderReadiness();
    showGrant();
    if (byId("grant").hidden) feedback("grant-status", success, "success");
    else feedback("grant-feedback", success, "success");
  } catch (error) {
    feedback("grant-feedback", error.message, "error");
  } finally {
    byId("grant-fields").disabled = false;
    byId("save-grant").disabled = false;
    byId("revoke").disabled = false;
    grantBusy = false;
  }
}

function settingControl([key, name, type, min, max, scale = 1]) {
  const input = element(type === "list" ? "textarea" : "input");
  input.id = key;
  const label = element("label", "", type === "checkbox" ? "check" : "field");
  if (type === "checkbox") {
    input.type = type;
    input.checked = data.settings[key];
    label.append(input, element("span", name));
  } else {
    if (type === "list") input.value = data.settings[key].join("\n");
    else {
      input.type = "number";
      input.min = min;
      input.max = max;
      input.step = scale === 1 ? "1" : "any";
      input.required = true;
      input.value = data.settings[key] / scale;
    }
    label.append(name, input);
  }
  return label;
}

function gatewayHelp() {
  byId("gateway").textContent = byId("identity").value !== "tailnet"
    ? "Use this for direct HTTPS, a reverse proxy, or Tailscale as a network connection."
    : data.tailnetProxyKeyReady
      ? "A private gateway key is installed. Each user needs a matching Tailnet login on their grant."
      : "Set up the trusted Tailnet gateway and its private key before enabling this policy.";
}

function showSettings() {
  const settings = data.settings;
  byId("enabled").checked = settings.enabled;
  byId("origin").value = settings.publicOrigin;
  byId("identity").value = settings.requireTailnetIdentity ? "tailnet" : "password";
  gatewayHelp();
  byId("operations").replaceChildren(...Object.entries(reviewOperations).map(([key, name]) => {
    const label = element("label", "", "check");
    const input = checkControl("operation", key);
    input.checked = settings.reviewOperations.includes(key);
    label.append(input, element("span", name));
    return label;
  }));
  byId("advanced-fields").replaceChildren(...advanced.map(([name, fields]) => {
    const group = element("section", "", "advanced-group");
    const controls = element("div", "", "fields");
    controls.append(...fields.map(settingControl));
    group.append(element("h3", name), controls);
    return group;
  }));
}

function readOrigin() {
  const control = byId("origin");
  const value = control.value.trim();
  if (!value) return "";
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.username && !url.password && url.pathname === "/" && !url.search && !url.hash)
      return url.origin;
  } catch {
    // Show a field-specific error for malformed addresses.
  }
  control.focus();
  throw new Error("Enter an HTTPS origin with just the host and optional port, or leave it blank.");
}

async function saveSettings(event) {
  event.preventDefault();
  const button = byId("save-settings");
  if (button.disabled) return;
  const invalid = byId("advanced-fields").querySelector("input:invalid");
  if (invalid) {
    byId("advanced").open = true;
    invalid.reportValidity();
    feedback("settings-feedback", "Check the highlighted advanced setting.", "error");
    return;
  }
  let settings;
  try {
    settings = {
      ...data.settings,
      enabled: byId("enabled").checked,
      publicOrigin: readOrigin(),
      requireTailnetIdentity: byId("identity").value === "tailnet",
      reviewOperations: [
        ...data.settings.reviewOperations.filter(key => !Object.hasOwn(reviewOperations, key)),
        ...[...byId("operations").querySelectorAll("input:checked")].map(input => input.value)
      ]
    };
    for (const [key, , type, , , scale = 1] of advancedFields) {
      const input = byId(key);
      settings[key] = type === "list" ? input.value.split("\n").map(line => line.trim()).filter(Boolean)
        : type === "checkbox" ? input.checked : Math.round(input.valueAsNumber * scale);
    }
    if (settings.enabled && settings.requireTailnetIdentity && (!settings.publicOrigin || !data.tailnetProxyKeyReady))
      throw new Error("To enable verified Tailnet identity, provide an HTTPS origin and install the private gateway key.");
    if (settings.sessionIdleSeconds > settings.sessionAbsoluteSeconds) {
      byId("advanced").open = true;
      byId("sessionIdleSeconds").focus();
      throw new Error("The idle timeout must be at most the maximum session lifetime.");
    }
  } catch (error) {
    feedback("settings-feedback", error.message, "error");
    return;
  }
  button.disabled = true;
  byId("settings-fields").disabled = true;
  feedback("settings-feedback", "Saving settings…");
  try {
    await api("settings", settings);
    data.settings = settings;
    byId("origin").value = settings.publicOrigin;
    renderAccounts();
    renderReadiness();
    renderGrantStatus();
    feedback("settings-feedback", "Settings saved.", "success");
  } catch (error) {
    feedback("settings-feedback", error.message, "error");
  } finally {
    byId("settings-fields").disabled = false;
    button.disabled = false;
  }
}

const actionNames = {
  save_grant: "Access saved", revoke_grant: "Access revoked", save_settings: "Settings saved",
  update: "Metadata edited", image_upload: "Artwork uploaded", image_delete: "Artwork removed",
  image_remote: "Remote artwork added", login: "Signed in", logout: "Signed out"
};

function humanize(value) {
  const text = String(value || "").replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function auditDetails(event) {
  const section = element("div", "", "event-details");
  if (event.detail?.target) {
    const target = data.users.find(user => user.id === event.detail.target);
    if (target) section.append(element("p", target.name));
  }
  const fields = new Set([...Object.keys(event.before || {}), ...Object.keys(event.after || {})]);
  if (fields.size) {
    const changes = element("dl");
    const value = input => input == null || input === "" ? "Empty" : typeof input === "string" ? input : JSON.stringify(input);
    for (const field of fields) {
      const label = field.replace(/([a-z])([A-Z])/g, "$1 $2");
      changes.append(element("dt", label),
        element("dd", `${value(event.before?.[field])} → ${value(event.after?.[field])}`));
    }
    section.append(changes);
  }
  const raw = element("details");
  raw.append(element("summary", "Technical details"), element("pre", JSON.stringify(event, null, 2)));
  section.append(raw);
  return section;
}

function auditEvent(event) {
  const row = element("li");
  const details = element("details");
  const summary = element("summary");
  const caption = element("span", "", "event-caption");
  const title = actionNames[event.action] || humanize(event.action);
  const moment = new Date(event.ts);
  caption.append(element("strong", event.itemName ? `${title} · ${event.itemName}` : title),
    element("small", `${event.user || (event.category === "security" ? "Unknown user" : "Server")} · ${moment.toLocaleString()}`));
  const outcome = element("span", humanize(event.outcome), "event-outcome");
  outcome.dataset.tone = ["applied", "success"].includes(event.outcome) ? "success" : "warning";
  summary.append(caption, outcome);
  details.append(summary, auditDetails(event));
  row.append(details);
  return row;
}

async function loadAudit(older = false) {
  if (auditBusy || (older && !auditCursor)) return;
  auditBusy = true;
  const controls = ["category", "audit", "older"].map(byId);
  controls.forEach(control => { control.disabled = true; });
  const list = byId("audit-events");
  if (!older) {
    list.replaceChildren();
    byId("audit-pagination").hidden = true;
  }
  byId("audit-status").hidden = false;
  feedback("audit-status", "Loading activity…");
  try {
    const query = new URLSearchParams({ category: byId("category").value });
    if (older) query.set("before", auditCursor);
    const { history } = await api("audit?" + query);
    list.append(...history.map(auditEvent));
    auditCursor = history.length === 100 ? history.at(-1).id : undefined;
    byId("audit-pagination").hidden = !auditCursor;
    byId("audit-status").hidden = history.length !== 0;
    feedback("audit-status", older ? "No older events." : "No events in this category yet.");
    auditLoaded = true;
  } catch (error) {
    feedback("audit-status", error.message, "error");
  } finally {
    controls.forEach(control => { control.disabled = false; });
    auditBusy = false;
  }
}

async function maintenance(action) {
  const verify = action === "verify";
  const buttons = ["verify", "purge"].map(byId);
  if (buttons.some(button => button.disabled)) return;
  if (!verify && !await confirmAction("Purge expired data?",
    "This applies your retention settings now. Expired records and eligible artwork backups will be removed.", "Purge expired data")) return;
  buttons.forEach(button => { button.disabled = true; });
  feedback("result", verify ? "Verifying audit log…" : "Applying retention…");
  try {
    if (verify) {
      const result = await api("verify");
      if (result.valid) feedback("result", `Audit chain verified. ${result.count} ${result.count === 1 ? "entry" : "entries"} checked.`, "success");
      else feedback("result", `Audit chain mismatch at entry #${result.at}.`, "error");
    } else {
      const { removed } = await api("purge", {});
      feedback("result", `Retention applied. ${removed} audit ${removed === 1 ? "entry" : "entries"} removed.`, "success");
      await loadAudit();
    }
  } catch (error) {
    feedback("result", error.message, "error");
  } finally {
    buttons.forEach(button => { button.disabled = false; });
  }
}

function showSection() {
  const sections = ["access", "settings", "audit"];
  const hash = location.hash.slice(1);
  const active = sections.includes(hash) ? hash : "access";
  for (const section of sections) {
    byId(`view-${section}`).hidden = section !== active;
    const link = document.querySelector(`.sections a[href="#${section}"]`);
    if (section === active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (active === "audit" && data && !auditLoaded) loadAudit();
}

async function load() {
  feedback("status", "Loading administration…");
  byId("load-actions").hidden = true;
  try {
    if (!window.isSecureContext) throw new Error("Open Jellyfin administration over HTTPS.");
    const response = await fetch(identityEndpoint, { cache: "no-store", redirect: "error" });
    if (!response.ok) throw new Error("Could not identify this Jellyfin server. Check your connection and try again.");
    const identity = await response.json();
    serverId = identity.Id || identity.id;
    data = await api("state");
    if (!data.ready) throw new Error("The editor is still starting. Try again in a moment.");
    showSettings();
    renderReadiness();
    renderAccounts();
    showGrant();
    byId("versions").textContent = `Metadata Editor ${data.plugin} · Jellyfin ${data.server}`;
    byId("controls").hidden = false;
    byId("versions").hidden = false;
    byId("load-state").hidden = true;
    showSection();
  } catch (error) {
    feedback("status", error.message, "error");
    byId("load-actions").hidden = false;
  }
}

byId("retry").addEventListener("click", load);
byId("user-search").addEventListener("input", renderAccounts);
byId("user-list").addEventListener("click", selectUser);
byId("roles").addEventListener("change", updateGrantControls);
byId("grant").addEventListener("change", event => {
  if (event.target.name === "scope") updateGrantControls();
});
byId("grant").addEventListener("submit", saveGrant);
byId("revoke").addEventListener("click", revokeAccess);
byId("use-origin").addEventListener("click", () => {
  byId("origin").value = location.origin;
  byId("origin").focus();
});
byId("identity").addEventListener("change", gatewayHelp);
byId("settings-form").addEventListener("submit", saveSettings);
byId("copy-link").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(byId("editor-link").href);
    feedback("copy-status", "Editor link copied.", "success");
  } catch {
    feedback("copy-status", "Copy the editor address above.", "error");
  }
});
byId("audit").addEventListener("click", () => loadAudit());
byId("category").addEventListener("change", () => loadAudit());
byId("older").addEventListener("click", () => loadAudit(true));
byId("verify").addEventListener("click", () => maintenance("verify"));
byId("purge").addEventListener("click", () => maintenance("purge"));
window.addEventListener("hashchange", showSection);
load();
