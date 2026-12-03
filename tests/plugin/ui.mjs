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
  await evaluate(`localStorage.setItem("jellyfin_credentials", ${JSON.stringify(JSON.stringify({
    Servers: [{ Id: publicInfo.Id || publicInfo.id, AccessToken: fixture.admin }]
  }))})`);
  await evaluate("setTimeout(() => location.assign(" + JSON.stringify(fixture.url + "Administration/") + "), 30)");
  await delay(400);
  try {
    await waitFor(() => evaluate('document.getElementById("controls")?.hidden === false'), "admin state");
  } catch (error) {
    const reason = await evaluate('document.getElementById("status")?.textContent || document.title');
    throw new Error(error.message + " (" + reason + ")");
  }
  await evaluate(`(() => {
    const role = document.getElementById("role");
    role.value = "reviewer";
    role.dispatchEvent(new Event("change"));
    if (!document.getElementById("review").disabled) throw new Error("Reviewer review checkbox enabled");
    if (document.getElementById("pendingMaxRequests").valueAsNumber !== 300)
      throw new Error("Advanced settings not initialized");
  })()`);
  await evaluate('document.getElementById("verify").click()');
  await waitFor(() => evaluate('document.getElementById("result")?.textContent.includes(\'"valid": true\')'), "audit verification");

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
  websocket.close();
  console.log("PASS headless Chromium login, secure HttpOnly cookie, deep link/reload, all five item tabs, administration and dashboard setup check");
} finally {
  processBrowser.kill();
}
