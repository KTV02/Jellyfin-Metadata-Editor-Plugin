// Setup check for the Metadata Editor plugin page in Jellyfin's dashboard.
// It reads the plugin's admin setup report, explains what blocks the editor,
// and offers one-click fixes that use Jellyfin's own administrator API.

const DOCS = "https://github.com/KTV02/Jellyfin-Metadata-Editor-Plugin/blob/main/docs/plugin-installation.md#choose-an-https-deployment";

function element(tag, text, attributes = {}) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

function link(text, href) {
  return element("a", text, { href, target: "_blank", rel: "noopener noreferrer" });
}

function code(text) {
  const block = element("pre", text);
  block.style.cssText = "white-space:pre-wrap;padding:.6em .8em;border-radius:.3em;background:rgba(127,127,127,.15)";
  return block;
}

function button(text, action) {
  const node = element("button", text, { type: "button", is: "emby-button", class: "raised button-submit emby-button" });
  node.style.marginTop = ".5em";
  node.addEventListener("click", async () => {
    node.disabled = true;
    try {
      await action(node);
    } catch (error) {
      node.disabled = false;
      alert(error.message || String(error));
    }
  });
  return node;
}

function step(state, title, ...content) {
  const icons = { ok: "✔", todo: "!", info: "i", wait: "…" };
  const colors = { ok: "#4caf50", todo: "#ff9800", info: "#00a4dc", wait: "#9e9e9e" };
  const box = element("div");
  box.style.cssText = `border-left:4px solid ${colors[state]};padding:.4em 1em;margin:1em 0;background:rgba(127,127,127,.08)`;
  const heading = element("h3", `${icons[state]}  ${title}`);
  heading.style.margin = ".3em 0";
  box.append(heading);
  for (const item of content) box.append(typeof item === "string" ? element("p", item) : item);
  return box;
}

const api = {
  get: path => ApiClient.getJSON(ApiClient.getUrl(path)),
  post: (path, body) => ApiClient.ajax({
    type: "POST", url: ApiClient.getUrl(path),
    data: body === undefined ? undefined : JSON.stringify(body),
    contentType: body === undefined ? undefined : "application/json"
  })
};

async function restartAndReload(node, message) {
  node.textContent = message;
  await api.post("System/Restart");
  // Wait for Jellyfin to go down and come back before reloading the page.
  const deadline = Date.now() + 180000;
  let wentDown = false;
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 2000));
    try {
      const response = await fetch(ApiClient.getUrl("System/Info/Public"), { cache: "no-store" });
      if (response.ok && wentDown) break;
      if (!response.ok) wentDown = true;
    } catch {
      wentDown = true;
    }
  }
  location.reload();
}

async function trustProxy(peer, node) {
  if (!confirm(`Add ${peer} to Jellyfin's Known Proxies and restart Jellyfin now?\n\nJellyfin will then accept the HTTPS and client address headers sent from ${peer}. Playback for all users pauses briefly during the restart.`))
    return void (node.disabled = false);
  const config = await api.get("System/Configuration/network");
  const key = "KnownProxies" in config ? "KnownProxies" : "knownProxies";
  const known = Array.isArray(config[key]) ? config[key] : [];
  if (!known.includes(peer)) config[key] = [...known, peer];
  await api.post("System/Configuration/network", config);
  await restartAndReload(node, "Restarting Jellyfin…");
}

function restartButton(label = "Restart Jellyfin now") {
  return button(label, async node => {
    if (!confirm("Restart Jellyfin now? Playback for all users pauses briefly.")) return void (node.disabled = false);
    await restartAndReload(node, "Restarting Jellyfin…");
  });
}

function httpsSteps(report) {
  const browserHttps = location.protocol === "https:";
  if (report.https)
    return [step("ok", "HTTPS works", `Jellyfin sees this connection as HTTPS (${report.origin}).`)];

  const peer = report.peer || "unknown";
  const proxyHeader = code("proxy_set_header X-Forwarded-Proto $scheme;\nproxy_set_header X-Forwarded-Host $http_host;\nproxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;");
  const publicWarning = report.peerKind === "public"
    ? [`${peer} is a public address. Only trust it if it is your own reverse proxy.`] : [];

  if (browserHttps && report.peerTrusted && report.forwardedProto === "https")
    return [step("todo", "Restart Jellyfin to apply the trusted proxy",
      `${peer} is already listed under Known Proxies, but Jellyfin only reads that list at startup.`, restartButton())];

  if (browserHttps && report.forwardedProto === "https")
    return [step("todo", "Trust your HTTPS proxy",
      `Your browser uses HTTPS, but Jellyfin receives the request from ${peer} over plain HTTP. ${peer} is your reverse proxy or Tailscale Serve. It tells Jellyfin the original connection was HTTPS, but Jellyfin ignores that because ${peer} is not in Known Proxies (Dashboard → Networking).`,
      ...publicWarning,
      "The button adds this address to Known Proxies and restarts Jellyfin. Nothing else is changed.",
      button(`Trust ${peer} and restart Jellyfin`, node => trustProxy(peer, node)))];

  if (browserHttps)
    return [step("todo", "Let your proxy tell Jellyfin about HTTPS",
      `Your browser uses HTTPS, but the proxy at ${peer} does not send an X-Forwarded-Proto header, so Jellyfin cannot know the original connection was HTTPS.`,
      "Caddy and Tailscale Serve send it automatically. For nginx, add these lines to the Jellyfin location block and reload nginx:",
      proxyHeader,
      ...(report.peerTrusted ? ["Then select Check again."] : [
        `Jellyfin must also trust ${peer}. After the proxy sends the header, select Check again and use the button that appears, or add ${peer} under Dashboard → Networking → Known Proxies and restart Jellyfin.`,
        ...publicWarning]),
      link("HTTPS setup guide", DOCS))];

  if (report.jellyfinHttps) {
    const target = `https://${location.hostname}:${report.httpsPort}${location.pathname}${location.hash}`;
    return [step("todo", "Open Jellyfin over HTTPS",
      "You are using plain HTTP. Jellyfin already has HTTPS enabled on this server. Sign in there, then come back to this page.",
      link(`Open ${target}`, target))];
  }

  return [step("todo", "Set up HTTPS for Jellyfin",
    "You are using plain HTTP. Metadata Editor sends Jellyfin passwords and session cookies, so it only works over HTTPS. Pick one option:",
    element("p", "Tailscale (easiest if you already use it): on the Jellyfin host run"),
    code("sudo tailscale serve --bg 8096"),
    "Then open the https://…ts.net address that command prints, sign in to Jellyfin there, and come back to this page. It will offer to trust Tailscale Serve for you.",
    "Reverse proxy: open Jellyfin through your existing HTTPS proxy (nginx, Caddy, Traefik…). This page then tells you if anything is missing.",
    "Built-in: enable HTTPS with a certificate under Dashboard → Networking.",
    link("HTTPS setup guide", DOCS))];
}

function editorSteps(report) {
  const steps = [];
  if (!report.enabled)
    steps.push(step("todo", "Editor sign-in is disabled", "Enable it under Manage editor access and state."));
  if (report.https && report.publicOrigin && report.publicOrigin.toLowerCase() !== report.origin.toLowerCase())
    steps.push(step("todo", "Editor HTTPS origin differs from this address",
      `Editor sign-in only accepts ${report.publicOrigin}, but you are using ${report.origin}. Open the editor at ${report.publicOrigin}, or clear or change Editor HTTPS origin under Manage editor access and state.`));
  if (report.grants === 0)
    steps.push(step("info", "No one has editor access yet",
      "Open Manage editor access and state, choose a Jellyfin user under User access, select a role and libraries, and save."));
  else
    steps.push(step("ok", "Editor access", `${report.grants} user grant${report.grants === 1 ? "" : "s"} configured.`));
  return steps;
}

function showEditorLink(view, report) {
  if (!report.supported || !report.https || location.protocol !== "https:") return;
  const editor = new URL("../MetadataEditor/", location.href);
  if (report.publicOrigin) {
    let origin;
    try {
      origin = new URL(report.publicOrigin);
    } catch {
      return;
    }
    if (origin.protocol !== "https:" || origin.origin !== report.publicOrigin) return;
    editor.hostname = origin.hostname;
    editor.port = origin.port;
  }
  view.querySelector("#jme-editor-address").value = editor.href;
  view.querySelector(".jme-editor").href = editor.href;
  view.querySelector("#jme-share-help").textContent = report.requireTailnetIdentity
    ? "Users need an editor grant and a matching Tailnet login."
    : "Share this address with users who have an editor grant.";
  view.querySelector(".jme-share").hidden = false;
}

async function check(view) {
  const target = view.querySelector(".jme-setup");
  view.querySelector(".jme-share").hidden = true;
  view.querySelector(".jme-copy-feedback").textContent = "";
  target.replaceChildren(element("p", "Checking setup…"));
  let report;
  try {
    report = await api.get("MetadataEditor/admin/setup");
  } catch (error) {
    target.replaceChildren(step("todo", "Setup check unavailable",
      "Restart Jellyfin if you just installed or updated the plugin, then reload this page."));
    return;
  }
  const steps = [];
  if (report.pendingRestart)
    steps.push(step("todo", "Jellyfin needs a restart",
      "A plugin or setting change is waiting for a restart.", restartButton()));
  if (!report.supported)
    steps.push(step("todo", "Unsupported server",
      `This plugin version runs on Jellyfin 12.2.0 on Linux ARM64 or x86-64. This server reports Jellyfin ${report.server}.`));
  steps.push(...httpsSteps(report));
  if (report.supported) steps.push(...editorSteps(report));
  const ready = report.https && report.supported && report.enabled;
  view.querySelector(".jme-admin").classList.toggle("button-submit", ready);
  showEditorLink(view, report);
  target.replaceChildren(...steps, element("p", `Plugin ${report.plugin} · Jellyfin ${report.server}`));
}

export default function (view) {
  view.querySelector(".jme-copy").addEventListener("click", async () => {
    const address = view.querySelector("#jme-editor-address");
    const feedback = view.querySelector(".jme-copy-feedback");
    try {
      await navigator.clipboard.writeText(address.value);
      feedback.textContent = "Editor link copied.";
    } catch {
      address.focus();
      address.select();
      feedback.textContent = "Editor link selected. Copy it using your browser.";
    }
  });
  view.querySelector(".jme-recheck").addEventListener("click", () => check(view));
  view.addEventListener("viewshow", () => check(view));
}
