"use strict";

const byId = id => document.getElementById(id);
const identityEndpoint = new URL("../../System/Info/Public", document.URL);
const editorEndpoint = new URL("../", document.URL);
let serverId;
let data;

function token() {
  if (!window.isSecureContext) throw new Error("Open Jellyfin administration over HTTPS.");
  const raw = localStorage.getItem("jellyfin_credentials");
  const current = JSON.parse(raw || "{}").Servers?.find(server => server.Id === serverId);
  const access = current?.AccessToken;
  if (typeof access !== "string" || !/^[A-Za-z0-9]{16,128}$/.test(access))
    throw new Error("Sign in to Jellyfin Web as an administrator on this origin, then reload.");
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
    throw new Error("Sign in to Jellyfin Web as a current server administrator.");
  const result = await response.json();
  if (!response.ok) throw new Error(result.message || "Administration request failed.");
  return result;
}

function select(element, rows, key, label) {
  element.replaceChildren(...rows.map(row => new Option(label(row), row[key])));
}

const operations = {
  update: "Metadata edits", image_upload: "Artwork uploads", image_remote: "Remote artwork",
  image_delete: "Artwork removal", revert: "Undo"
};
const advanced = [
  ["protectedTags", "Protected tags (one per line)", "list"],
  ["remoteImageHosts", "Allowed remote image hosts (one per line)", "list"],
  ["sessionIdleSeconds", "Session idle timeout (seconds)", "number"],
  ["sessionAbsoluteSeconds", "Maximum session lifetime (seconds)", "number"],
  ["bulkMaxEpisodes", "Maximum episodes per season refresh", "number"],
  ["bulkCooldownSeconds", "Season refresh cooldown (seconds)", "number"],
  ["bulkRefuseWhileTranscoding", "Pause season refresh while Jellyfin transcodes for a viewer", "checkbox"],
  ["uploadMaxBytes", "Maximum upload (bytes)", "number"],
  ["pendingRetentionDays", "Expire pending reviews after (days)", "number"],
  ["pendingMaxRequests", "Maximum pending reviews (all users)", "number"],
  ["pendingArtworkMaxBytes", "Pending artwork budget (bytes)", "number"],
  ["auditRetentionDays", "Audit retention (days)", "number"],
  ["securityRetentionDays", "Security audit retention (days)", "number"],
  ["artworkHistoryMaxBytes", "Artwork history budget (bytes)", "number"]
];

function roleControls() {
  const role = byId("role").value;
  byId("review").disabled = role !== "editor";
  if (role !== "editor") byId("review").checked = false;
  byId("role-help").textContent = {
    viewer: "Browse and inspect media and history.",
    editor: "Edit media within the selected libraries and submit changes for review.",
    reviewer: "Approve requests from others and apply their own changes directly."
  }[role];
}

function showSettings(settings) {
  byId("enabled").checked = settings.enabled;
  byId("origin").value = settings.publicOrigin;
  byId("identity").value = settings.requireTailnetIdentity ? "tailnet" : "password";
  byId("gateway").textContent = data.tailnetProxyKeyReady
    ? "A private gateway key is installed. Strict mode also requires a trusted Tailscale Serve gateway."
    : "Strict mode requires a private gateway key and an HTTPS origin. See the installation guide.";
  byId("operations").replaceChildren(...Object.entries(operations)
    .map(([key, name]) => new Option(name, key, false, (settings.reviewOperations || []).includes(key))));
  byId("advanced").replaceChildren(...advanced.map(([key, name, type]) => {
    const label = document.createElement("label");
    label.className = "field";
    const input = document.createElement(type === "list" ? "textarea" : "input");
    input.id = key;
    if (type === "list") input.value = (settings[key] || []).join("\n");
    else {
      input.type = type;
      if (type === "checkbox") input.checked = settings[key];
      else { input.value = settings[key]; input.required = true; }
    }
    label.append(name, input);
    return label;
  }));
}

function showGrant() {
  const grant = data.grants.find(row => row.userId === byId("user").value);
  byId("role").value = grant?.role || "viewer";
  byId("review").checked = !!grant?.reviewRequired;
  byId("note").value = grant?.note || "";
  byId("tailnet").value = grant?.tailnetLogins?.join(", ") || "";
  byId("revoke").disabled = !grant;
  byId("confirm-grant").hidden = !grant?.withheld;
  byId("confirm-policy").checked = false;
  byId("confirm-policy").required = !!grant?.withheld;
  roleControls();
  for (const option of byId("libraries").options) option.selected = !!grant?.libraryIds?.includes(option.value);
}

async function load() {
  data = await api("state");
  byId("editor-link").textContent = editorEndpoint.href;
  const current = byId("user").value;
  const unavailable = data.grants.filter(grant => !data.users.some(user => user.id === grant.userId))
    .map(grant => ({ id: grant.userId, name: grant.name + " (account unavailable)", disabled: true }));
  select(byId("user"), [...data.users, ...unavailable], "id", user =>
    user.name + (user.disabled ? " (disabled)" : "") + (data.grants.some(grant => grant.userId === user.id) ? (data.grants.some(grant => grant.userId === user.id && grant.withheld) ? " (import withheld)" : " (granted)") : ""));
  if ([...data.users, ...unavailable].some(user => user.id === current)) byId("user").value = current;
  const known = data.libraries.map(library => library.id);
  const missing = [...new Set(data.grants.flatMap(grant => grant.libraryIds))].filter(id => !known.includes(id));
  select(byId("libraries"), [...data.libraries, ...missing.map(id => ({ id, name: "Unavailable library " + id }))],
    "id", library => library.name);
  showSettings(data.settings);
  byId("controls").hidden = false;
  showGrant();
}

function run(action, message) {
  return async event => {
    event?.preventDefault();
    const button = event?.submitter || event?.currentTarget;
    if (button instanceof HTMLButtonElement) button.disabled = true;
    try {
      await action();
      byId("status").textContent = message;
    } catch (error) {
      byId("status").textContent = error.message;
    } finally {
      if (button instanceof HTMLButtonElement && button.id !== "revoke") button.disabled = false;
      if (button?.id === "revoke") showGrant();
    }
  };
}

byId("user").addEventListener("change", showGrant);
byId("role").addEventListener("change", roleControls);
byId("grant").addEventListener("submit", run(async () => {
  await api("grants/" + byId("user").value, {
    role: byId("role").value,
    libraryIds: Array.from(byId("libraries").selectedOptions, option => option.value),
    tailnetLogins: byId("tailnet").value.split(",").map(value => value.trim()).filter(Boolean),
    note: byId("note").value,
    reviewRequired: byId("review").checked,
    confirmPolicy: byId("confirm-policy").checked
  });
  await load();
}, "Grant saved."));
byId("revoke").addEventListener("click", run(async () => {
  await api("grants/" + byId("user").value, { revoke: true });
  await load();
}, "Grant revoked."));
byId("settings").addEventListener("submit", run(async () => {
  const settings = {
    ...data.settings, enabled: byId("enabled").checked, publicOrigin: byId("origin").value.trim(),
    requireTailnetIdentity: byId("identity").value === "tailnet",
    reviewOperations: Array.from(byId("operations").selectedOptions, option => option.value)
  };
  for (const [key, , type] of advanced) {
    const input = byId(key);
    settings[key] = type === "list" ? input.value.split("\n").map(line => line.trim()).filter(Boolean)
      : type === "checkbox" ? input.checked : Number(input.value);
  }
  await api("settings", settings);
  await load();
}, "Settings saved."));
byId("audit").addEventListener("click", run(async () => {
  byId("result").textContent = JSON.stringify(await api("audit?category=" + byId("category").value), null, 2);
}, "Latest audit entries."));
byId("verify").addEventListener("click", run(async () => {
  byId("result").textContent = JSON.stringify(await api("verify"), null, 2);
}, "Audit verification finished."));
byId("purge").addEventListener("click", run(async () => {
  if (!confirm("Permanently remove expired audit entries and artwork backups outside retention limits?")) return;
  byId("result").textContent = JSON.stringify(await api("purge", {}), null, 2);
}, ""));

run(async () => {
  const response = await fetch(identityEndpoint, { cache: "no-store", redirect: "error" });
  if (!response.ok) throw new Error("Could not identify this Jellyfin server.");
  const identity = await response.json();
  serverId = identity.Id || identity.id;
  await load();
}, "")();
