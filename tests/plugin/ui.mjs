// Drive a fresh headless Chromium profile against the disposable loopback fixture.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

let input = "";
for await (const chunk of process.stdin) input += chunk;
const fixture = JSON.parse(input);
assert.equal(new URL(fixture.url).hostname, "127.0.0.1");
const processBrowser = spawn(fixture.browser, [
  ...(fixture.noSandbox ? ["--no-sandbox"] : []),
  "--ignore-certificate-errors-spki-list=" + fixture.spki,
  "--headless", "--disable-gpu", "--disable-dev-shm-usage", "--no-first-run",
  "--disable-background-networking", "--no-proxy-server",
  "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
  "--user-data-dir=" + fixture.profile, fixture.url
], { stdio: "ignore" });

async function waitFor(lookup, label) {
  for (let attempt = 0; attempt < 200; attempt++) {
    const value = await lookup();
    if (value) return value;
    await delay(150);
  }
  throw new Error("Timed out waiting for " + label);
}

try {
  const port = await waitFor(async () => {
    try { return (await readFile(join(fixture.profile, "DevToolsActivePort"), "utf8")).split("\n")[0]; }
    catch { return null; }
  }, "headless Chromium");
  const target = await waitFor(async () => {
    const tabs = await (await fetch("http://127.0.0.1:" + port + "/json/list")).json();
    return tabs.find(tab => tab.type === "page" && tab.url.startsWith(fixture.url));
  }, "browser target at the fixture origin");
  const websocket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    websocket.addEventListener("open", resolve, { once: true });
    websocket.addEventListener("error", reject, { once: true });
  });
  const pending = new Map();
  let sequence = 0;
  websocket.addEventListener("message", event => {
    const message = JSON.parse(event.data);
    const callback = pending.get(message.id);
    if (callback) {
      pending.delete(message.id);
      callback(message);
    }
  });
  async function send(method, params = {}) {
    const id = ++sequence;
    const response = await Promise.race([
      new Promise(resolve => {
        pending.set(id, resolve);
        websocket.send(JSON.stringify({ id, method, params }));
      }), delay(30000, null, { ref: false })
    ]);
    if (!response) throw new Error("Browser command timed out: " + method);
    if (response.error) throw new Error("Browser command failed: " + method + " (" + response.error.code + ")");
    return response.result;
  }
  async function evaluate(expression) {
    const result = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
    if (result.exceptionDetails) throw new Error("Browser expression failed.");
    return result.result.value;
  }
  const seen = (selector, label) => waitFor(() => evaluate("!!document.querySelector(" + JSON.stringify(selector) + ")"), label);
  try {
    await seen('input[type="password"]', "editor login");
  } catch (error) {
    const diagnostic = await evaluate('({ title: document.title, ready: document.readyState, main: !!document.querySelector("#main"), scripts: document.scripts.length })');
    throw new Error(error.message + " " + JSON.stringify(diagnostic));
  }
  await evaluate(`(() => {
    history.replaceState(null, "", "#/item/" + ${JSON.stringify(fixture.item)});
    document.querySelector('input[autocomplete="username"]').value = "Editor";
    document.querySelector('input[type="password"]').value = ${JSON.stringify(fixture.password)};
    document.querySelector('input[type="password"]').form.requestSubmit();
  })()`);
  await waitFor(() => evaluate('document.querySelector("h1")?.textContent.includes("Fixture Visible")'), "deep-linked item");
  for (const text of ["Identify", "Artwork", "Refresh", "History", "Metadata"]) {
    await evaluate(`[...document.querySelectorAll('[role="tab"]')].find(button => button.textContent === ${JSON.stringify(text)}).click()`);
    await waitFor(() => evaluate(`document.querySelector('[role="tab"][aria-selected="true"]')?.textContent === ${JSON.stringify(text)} && !document.querySelector(".panel .spinner")`), text + " tab");
  }
  await evaluate("setTimeout(() => location.reload(), 30)");
  await delay(400);
  await waitFor(() => evaluate('document.querySelector("h1")?.textContent.includes("Fixture Visible")'), "editor refresh");
  assert.ok(await evaluate('document.cookie.indexOf("jme_plugin_session") === -1'));

  const publicInfo = await evaluate(`fetch(${JSON.stringify(fixture.nativeRoot + "/System/Info/Public")}).then(response => response.json())`);
  await evaluate("setTimeout(() => location.assign(" + JSON.stringify(fixture.url + "Administration/") + "), 30)");
  await seen("#load-actions:not([hidden])", "Jellyfin sign-in guidance");
  assert.match(await evaluate('document.getElementById("status").textContent'), /sign in as an administrator/);
  await evaluate(`localStorage.setItem("jellyfin_credentials", ${JSON.stringify(JSON.stringify({
    Servers: [{ Id: publicInfo.Id || publicInfo.id, AccessToken: fixture.admin }]
  }))})`);
  await evaluate('document.getElementById("retry").click()');
  try {
    await waitFor(() => evaluate('document.getElementById("controls")?.hidden === false'), "admin state");
  } catch (error) {
    const reason = await evaluate('document.getElementById("status")?.textContent || document.title');
    throw new Error(error.message + " (" + reason + ")");
  }
  const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const searchUser = name => evaluate(`(() => {
    const search = document.getElementById("user-search");
    search.value = ${JSON.stringify(name)};
    search.dispatchEvent(new Event("input"));
  })()`);
  await send("Emulation.setDeviceMetricsOverride", { width: 1200, height: 900, deviceScaleFactor: 1, mobile: false });
  assert.ok(await evaluate('[...document.styleSheets].some(sheet => sheet.href?.endsWith("/Administration/admin.css"))'));
  await searchUser("Reviewer");
  await click("#user-list .account");
  assert.ok(await evaluate('document.getElementById("review").disabled'));
  await searchUser("Ungrant");
  assert.equal(await evaluate('document.querySelectorAll("#user-list .account").length'), 1);
  await click("#user-list .account");
  await click('input[name="role"][value="editor"]');
  await click('input[name="scope"][value="selected"]');
  await click("#save-grant");
  assert.match(await evaluate('document.getElementById("grant-feedback").textContent'), /Choose at least one library/);
  await evaluate(`[...document.querySelectorAll("#library-toggles label")]
    .find(label => label.textContent.trim() === "Movies A").click()`);
  await click("#review");
  await click("#save-grant");
  await waitFor(() => evaluate('document.getElementById("grant-feedback").textContent === "Access saved for Ungrant."'), "grant save");
  const readTestGrant = () => evaluate(`api("state").then(state => state.grants.find(grant => grant.name === "Ungrant") || null)`);
  const testGrant = await readTestGrant();
  assert.equal(testGrant.role, "editor");
  assert.equal(testGrant.reviewRequired, true);
  assert.equal(testGrant.libraryIds.length, 1);
  await click("#revoke");
  await click('#confirmation button[value="cancel"]');
  await waitFor(() => evaluate('!document.querySelector("dialog").open'), "revoke cancellation");
  assert.deepEqual(await readTestGrant(), testGrant);
  await click("#revoke");
  await click("#confirm-action");
  await waitFor(() => evaluate('document.getElementById("grant-feedback").textContent === "Access revoked for Ungrant."'), "grant revocation");
  assert.equal(await readTestGrant(), null);

  await click('.sections a[href="#settings"]');
  await seen("#view-settings:not([hidden])", "settings section");
  assert.equal(await evaluate('document.getElementById("pendingMaxRequests").valueAsNumber'), 300);
  assert.equal(await evaluate('document.getElementById("uploadMaxBytes").valueAsNumber'), 15);
  await click("#use-origin");
  assert.equal(await evaluate('document.getElementById("origin").value'), new URL(fixture.url).origin);
  await click("#save-settings");
  await waitFor(() => evaluate('document.getElementById("settings-feedback").textContent === "Settings saved."'), "settings save");
  assert.equal(await evaluate('api("state").then(state => state.settings.uploadMaxBytes)'), 15 * 1024 * 1024);
  await evaluate('document.getElementById("origin").value = ""');
  await click("#save-settings");
  await waitFor(() => evaluate('document.getElementById("settings-feedback").textContent === "Settings saved."'), "restore fixture settings");

  await click('.sections a[href="#audit"]');
  await seen("#audit-events li", "readable audit activity");
  assert.match(await evaluate('document.querySelector("#audit-events summary").textContent'), /Settings saved/);
  await evaluate('document.getElementById("verify").click()');
  await waitFor(() => evaluate('document.getElementById("result")?.textContent.startsWith("Audit chain verified.")'), "audit verification");
  await send("Emulation.setDeviceMetricsOverride", { width: 360, height: 780, deviceScaleFactor: 1, mobile: true });
  for (const section of ["access", "settings", "audit"]) {
    await click(`.sections a[href="#${section}"]`);
    await seen(`#view-${section}:not([hidden])`, `mobile ${section} section`);
    assert.ok(await evaluate("document.documentElement.scrollWidth <= innerWidth"), section + " overflows at 360px");
  }
  await send("Emulation.clearDeviceMetricsOverride");

  // The plugin's Jellyfin dashboard page runs the setup check through Jellyfin Web's own session.
  const me = await evaluate(`fetch(${JSON.stringify(fixture.nativeRoot + "/Users/Me")}, { headers: { Authorization: 'MediaBrowser Client="Fixture", Device="Fixture", DeviceId="fixture-ui", Version="1", Token="${fixture.admin}"' } }).then(response => response.json())`);
  await evaluate(`localStorage.setItem("jellyfin_credentials", ${JSON.stringify(JSON.stringify({
    Servers: [{ Id: publicInfo.Id || publicInfo.id, AccessToken: fixture.admin, UserId: me.Id || me.id,
      ManualAddress: fixture.nativeRoot, LastConnectionMode: 2, DateLastAccessed: Date.now() }]
  }))})`);
  await evaluate("setTimeout(() => location.assign(" + JSON.stringify(fixture.nativeRoot + "/web/#/configurationpage?name=MetadataEditorSettings") + "), 30)");
  await delay(400);
  try {
    await waitFor(() => evaluate('[...document.querySelectorAll(".jme-setup h3")].some(heading => heading.textContent.includes("HTTPS works"))'), "dashboard setup check");
  } catch (error) {
    const reason = await evaluate('(document.querySelector(".jme-setup")?.textContent || document.title + " " + location.href).slice(0, 300)');
    throw new Error(error.message + " (" + reason + ")");
  }
  assert.ok(await evaluate('document.querySelector(".jme-setup").textContent.includes("user grant")'));
  const sharedAddress = () => evaluate('document.querySelector("#jme-editor-address").value');
  await seen(".jme-share:not([hidden])", "shareable editor link");
  assert.equal(await sharedAddress(), fixture.url);
  assert.equal(await evaluate('document.querySelector(".jme-editor").href'), fixture.url);
  await send("Browser.grantPermissions", {
    origin: new URL(fixture.url).origin,
    permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"]
  });
  await click(".jme-copy");
  await waitFor(() => evaluate('document.querySelector(".jme-copy-feedback").textContent === "Editor link copied."'), "copied editor link");
  assert.equal(await evaluate("navigator.clipboard.readText()"), fixture.url);

  const setPublicOrigin = origin => evaluate(`(async () => {
    const root = ${JSON.stringify(fixture.url + "admin/")};
    const headers = {
      Authorization: ${JSON.stringify(`MediaBrowser Client="Fixture", Device="Fixture", DeviceId="fixture-ui", Version="1", Token="${fixture.admin}"`)},
      "X-Requested-With": "jme", "Content-Type": "application/json"
    };
    const { settings } = await fetch(root + "state", { headers }).then(response => response.json());
    const response = await fetch(root + "settings", {
      method: "POST", headers, body: JSON.stringify({ ...settings, publicOrigin: ${JSON.stringify(origin)} })
    });
    return response.status;
  })()`);
  const configuredOrigin = "https://editor.example.invalid:8443";
  const configuredAddress = configuredOrigin + new URL(fixture.url).pathname;
  assert.equal(await setPublicOrigin(configuredOrigin), 200);
  await click(".jme-recheck");
  await waitFor(async () => await sharedAddress() === configuredAddress, "configured editor address");
  assert.equal(await evaluate('document.querySelector(".jme-editor").href'), configuredAddress);
  assert.equal(await setPublicOrigin(""), 200);
  websocket.close();
  console.log("PASS Chromium editor, responsive administration, scoped grant and revocation, settings, audit log, dashboard setup and editor link copying");
} finally {
  processBrowser.kill();
}
