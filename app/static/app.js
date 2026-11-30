"use strict";
// Jellyfin Metadata Editor frontend. All data is rendered with textContent /
// DOM APIs; nothing from the server is ever interpreted as HTML.

const state = { session: null, view: null };
const $ = (sel, root = document) => root.querySelector(sel);
const main = () => $("#main");

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

class ApiError extends Error {
  constructor(status, body) { super(body?.message || `Request failed (${status})`); this.status = status; this.body = body || {}; }
}

async function api(method, path, body, opts = {}) {
  const headers = { "X-Requested-With": "jme" };
  if (state.session?.csrf) headers["X-CSRF-Token"] = state.session.csrf;
  let payload;
  if (opts.raw) { payload = body; headers["Content-Type"] = opts.contentType; }
  else if (body !== undefined) { payload = JSON.stringify(body); headers["Content-Type"] = "application/json"; }
  const res = await fetch(path.replace(/^\//, ""), { method, headers, body: payload, credentials: "same-origin", cache: "no-store" });
  let data = null;
  try { data = await res.json(); } catch { data = null; }
  if (res.status === 401 && !opts.allow401) { state.session = null; showLogin(data?.message); throw new ApiError(401, data); }
  if (!res.ok) throw new ApiError(res.status, data);
  return { status: res.status, data };
}

function toast(msg, kind = "") {
  const t = $("#toast");
  t.textContent = msg; t.className = "toast " + kind; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { t.hidden = true; }, kind === "bad" ? 7000 : 4000);
}
function fail(err) { if (err?.status !== 401) toast(err?.message || "Something went wrong.", "bad"); }

function img(itemId, type = "Primary", w = 320, index = null) {
  const q = new URLSearchParams({ w: String(w) });
  if (index !== null && index !== undefined) q.set("index", String(index));
  return `api/items/${itemId}/image/${type}?${q}`;
}
function poster(item, w = 320) {
  const box = h("div", { class: "poster" });
  if (item.hasImage) {
    const i = h("img", { src: img(item.id, "Primary", w), alt: "", loading: "lazy", decoding: "async" });
    i.addEventListener("error", () => { i.remove(); box.textContent = item.type || ""; });
    box.append(i);
  } else box.textContent = item.type || "";
  return box;
}
// replaceChildren() would render null/false as text; drop empty children.
function fill(el, ...kids) {
  el.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false && k !== ""));
  return el;
}
const spinner = () => h("div", { class: "spinner", "aria-label": "Loading" });
const fmt = (v) => v === null || v === undefined || v === "" ? "—" : Array.isArray(v) ? (v.length ? v.join(", ") : "—") : typeof v === "boolean" ? (v ? "Yes" : "No") : String(v);
const when = (ts) => { try { return new Date(ts).toLocaleString(); } catch { return ts; } };
function itemLabel(it) {
  if (it.type === "Episode") {
    const code = (it.parentIndex != null && it.index != null) ? `S${String(it.parentIndex).padStart(2, "0")}E${String(it.index).padStart(2, "0")} ` : "";
    return code + (it.name || "");
  }
  return it.name || "";
}

// ------------------------------------------------------------------ auth
function showLogin(message) {
  $("#topbar").hidden = true;
  const err = h("div", { class: "error", role: "alert", text: message || "" });
  const user = h("input", { id: "u", autocomplete: "username", required: true, maxlength: 128 });
  const pass = h("input", { id: "p", type: "password", autocomplete: "current-password", required: true, maxlength: 1024 });
  const btn = h("button", { class: "btn", type: "submit", text: "Sign in" });
  const form = h("form", { class: "login" },
    h("h1", {}, h("img", { src: "icon.svg", alt: "", width: 34, height: 34 }), "Metadata Editor"),
    h("p", { class: "muted small", text: "Sign in with your Jellyfin account. Access must be granted by the administrator." }),
    h("label", { for: "u", text: "Jellyfin user name" }), user,
    h("label", { for: "p", text: "Password" }), pass, btn, err);
  form.addEventListener("submit", async (e) => {
    e.preventDefault(); btn.disabled = true; err.textContent = "";
    try {
      const { data } = await api("POST", "/api/login", { username: user.value, password: pass.value }, { allow401: true });
      pass.value = "";
      state.session = data; await loadSession(); route();
    } catch (ex) { err.textContent = ex.message; pass.value = ""; }
    finally { btn.disabled = false; }
  });
  fill(main(), form); user.focus();
}

async function loadSession() {
  const { data } = await api("GET", "/api/session", undefined, { allow401: true });
  if (!data.authenticated) { state.session = null; return false; }
  state.session = data;
  $("#topbar").hidden = false;
  $("#who").textContent = `${data.user} · ${data.role}`;
  refreshRequestCount();
  return true;
}

async function refreshRequestCount() {
  try {
    const { data } = await api("GET", "/api/requests?status=pending");
    const n = data.requests.filter((r) => state.session.role === "reviewer" ? !r.mine : r.mine).length;
    const b = $("#request-count"); b.hidden = !n; b.textContent = String(n);
  } catch { /* ignore */ }
}

// ---------------------------------------------------------------- router
async function route() {
  if (!state.session) { if (!(await loadSession().catch(() => false))) return showLogin(); }
  const hash = location.hash.replace(/^#\/?/, "");
  const [path, qs] = hash.split("?");
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  const params = new URLSearchParams(qs || "");
  document.querySelectorAll(".nav a").forEach((a) => a.classList.toggle("active", a.getAttribute("href") === "#/" + (parts[0] || "")));
  fill(main(), spinner());
  try {
    if (!parts.length) return await viewHome();
    if (parts[0] === "library" && parts[1]) return await viewList({ library: parts[1], page: +params.get("page") || 0, title: params.get("name") });
    if (parts[0] === "search") return await viewList({ search: parts[1] || "", page: +params.get("page") || 0 });
    if (parts[0] === "item" && parts[1]) return await viewItem(parts[1], parts[2] || "metadata");
    if (parts[0] === "history") return await viewHistory();
    if (parts[0] === "requests") return await viewRequests();
    fill(main(), h("div", { class: "empty", text: "Page not found." }));
  } catch (e) {
    if (e.status !== 401) fill(main(), h("div", { class: "empty", text: e.message }));
  }
}

async function viewHome() {
  const { data } = await api("GET", "/api/libraries");
  const libs = data.libraries.map((l) => h("a", { class: "library", href: `#/library/${l.id}?name=${encodeURIComponent(l.name)}` }, l.name));
  fill(main(), 
    h("h1", { text: "Libraries" }),
    libs.length ? h("div", { class: "libraries" }, libs) : h("div", { class: "empty", text: "No movie or TV libraries are available to you." }),
    h("p", { class: "muted small", text: "Search or open a library to pick an item. Only items you can see in Jellyfin are shown." }));
}

async function viewList({ library, search, page, title }) {
  const limit = 48;
  const q = new URLSearchParams({ start: String(page * limit), limit: String(limit) });
  if (library) q.set("library", library);
  if (search) { q.set("search", search); q.set("types", "Movie,Series,Episode"); }
  const { data } = await api("GET", "/api/items?" + q);
  const cards = data.items.map((it) => h("a", { class: "card" + (it.type === "Episode" ? " wide" : ""), href: `#/item/${it.id}` },
    poster(it, it.type === "Episode" ? 480 : 320),
    h("div", { class: "title", title: it.name, text: itemLabel(it) }),
    h("div", { class: "sub", text: [it.type === "Episode" ? it.seriesName : it.type, it.year].filter(Boolean).join(" · ") })));
  const pages = Math.ceil(data.total / limit);
  const base = library ? `#/library/${library}?name=${encodeURIComponent(title || "")}&` : `#/search/${encodeURIComponent(search)}?`;
  fill(main(), 
    h("div", { class: "crumbs" }, h("a", { href: "#/", text: "Libraries" })),
    h("h1", { text: library ? (title || "Library") : `Search: ${search}` }),
    h("p", { class: "muted small", text: `${data.total} items` }),
    cards.length ? h("div", { class: "grid" }, cards) : h("div", { class: "empty", text: "Nothing found." }),
    pages > 1 ? h("div", { class: "pager" },
      page > 0 ? h("a", { class: "btn ghost small", href: `${base}page=${page - 1}`, text: "Previous" }) : null,
      h("span", { class: "muted small", text: `Page ${page + 1} of ${pages}` }),
      page + 1 < pages ? h("a", { class: "btn ghost small", href: `${base}page=${page + 1}`, text: "Next" }) : null) : null);
}

// ------------------------------------------------------------------ item
async function viewItem(id, tab) {
  const { data: v } = await api("GET", `/api/items/${id}`);
  state.view = v;
  const it = v.item;
  const crumbs = h("div", { class: "crumbs" }, h("a", { href: "#/", text: "Libraries" }));
  if (it.seriesId && it.seriesId !== it.id) crumbs.append(" / ", h("a", { href: `#/item/${it.seriesId}`, text: it.seriesName || "Series" }));
  if (it.seasonId && it.type === "Episode") crumbs.append(" / ", h("a", { href: `#/item/${it.seasonId}`, text: it.seasonName || "Season" }));
  const links = h("div", { class: "row small" },
    it.jellyfin ? h("a", { href: it.jellyfin, target: "_blank", rel: "noopener noreferrer", text: "Open in Jellyfin ↗" }) : null,
    ...it.links.map((l) => h("a", { href: l.url, target: "_blank", rel: "noopener noreferrer", text: l.name + " ↗" })));
  const values = v.values;
  const head = h("div", { class: "item-head" },
    poster({ ...it, hasImage: v.images.some((i) => i.type === "Primary") }, 480),
    h("div", {},
      h("h1", { text: itemLabel(it) }),
      h("div", { class: "meta-line", text: [it.type, values.ProductionYear, values.CommunityRating != null ? `★ ${values.CommunityRating}` : null, values.LockData ? "🔒 locked" : null].filter(Boolean).join(" · ") }),
      values.OriginalTitle && values.OriginalTitle !== values.Name ? h("div", { class: "muted", text: `Original title: ${values.OriginalTitle}` }) : null,
      h("p", { text: values.Overview || "" }),
      h("div", { class: "chips" }, (values.Genres || []).map((g) => h("span", { class: "chip", text: g }))),
      links,
      ...v.warnings.map((w) => h("div", { class: "notice info small", text: w }))));
  const tabs = [["metadata", "Metadata"]];
  if (v.can.identify) tabs.push(["identify", "Identify"]);
  if (v.can.artwork) tabs.push(["artwork", "Artwork"]);
  if (v.can.refresh) tabs.push(["refresh", "Refresh"]);
  tabs.push(["history", "History"]);
  if (!tabs.some(([k]) => k === tab)) tab = "metadata";
  const tabBar = h("div", { class: "tabs", role: "tablist" }, tabs.map(([k, label]) => h("button", {
    type: "button", role: "tab", class: k === tab ? "active" : "", "aria-selected": String(k === tab), text: label,
    onclick: () => { location.hash = `#/item/${id}/${k}`; } })));
  const body = h("div", { class: "panel" }, spinner());
  const children = (it.type === "Series" || it.type === "Season") ? h("section", {}) : null;
  fill(main(), crumbs, head, children || "", tabBar, body);
  if (children) loadChildren(id, it.type, children);
  const render = { metadata: tabMetadata, identify: tabIdentify, artwork: tabArtwork, refresh: tabRefresh, history: tabHistory }[tab];
  try { await render(id, v, body); } catch (e) { fill(body, h("div", { class: "empty", text: e.message })); }
}

async function loadChildren(id, type, box) {
  try {
    const { data } = await api("GET", `/api/items/${id}/children`);
    if (!data.items.length) return;
    box.append(h("h2", { text: type === "Series" ? "Seasons" : "Episodes" }),
      h("div", { class: "grid" }, data.items.map((c) => h("a", { class: "card" + (c.type === "Episode" ? " wide" : ""), href: `#/item/${c.id}` },
        poster(c, c.type === "Episode" ? 480 : 240), h("div", { class: "title", text: itemLabel(c) })))),
      h("div", { style: null }, h("br")));
  } catch (e) { fail(e); }
}

// Build an input for one field; returns {el, get()}.
function fieldInput(name, spec, value, onChange) {
  // Groups of controls (chips, checkboxes) use a div; nested <label>s are invalid.
  const group = ["list", "enumlist", "bool"].includes(spec.kind);
  const wrap = h(group ? "div" : "label", { class: "field" + (spec.kind === "textarea" || spec.kind === "list" || spec.kind === "enumlist" ? " full" : ""),
    role: group ? "group" : null, "aria-label": group ? spec.label : null }, h("span", { text: spec.label }));
  let get;
  if (spec.kind === "textarea") {
    const t = h("textarea", { maxlength: spec.max, oninput: onChange }); t.value = value || ""; wrap.append(t); get = () => t.value;
  } else if (spec.kind === "list") {
    let items = [...(value || [])];
    const chips = h("div", { class: "chips" });
    const input = h("input", { placeholder: `Add ${spec.label.toLowerCase()} and press Enter`, maxlength: spec.max });
    const draw = () => fill(chips, ...items.map((x, i) => h("span", { class: "chip" }, x,
      h("button", { type: "button", "aria-label": `Remove ${x}`, text: "×", onclick: () => { items.splice(i, 1); draw(); onChange(); } }))));
    const add = () => { const val = input.value.trim(); if (val && !items.some((x) => x.toLowerCase() === val.toLowerCase())) { items.push(val); draw(); onChange(); } input.value = ""; };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === ",") { e.preventDefault(); add(); } });
    input.addEventListener("blur", add);
    draw(); wrap.append(h("div", { class: "listbox" }, chips, input)); get = () => [...items];
  } else if (spec.kind === "enumlist") {
    const set = new Set(value || []);
    const boxes = spec.options.map((o) => { const c = h("input", { type: "checkbox", onchange: onChange }); c.checked = set.has(o); c.dataset.v = o; return h("label", {}, c, o); });
    wrap.append(h("div", { class: "checks" }, boxes)); get = () => boxes.map((b) => b.firstChild).filter((c) => c.checked).map((c) => c.dataset.v);
  } else if (spec.kind === "bool") {
    const c = h("input", { type: "checkbox", onchange: onChange }); c.checked = !!value;
    wrap.append(h("div", { class: "checks" }, h("label", {}, c, "Locked"))); get = () => c.checked;
  } else {
    const attrs = { oninput: onChange };
    if (spec.kind === "date") attrs.type = "date";
    else if (spec.kind === "int") Object.assign(attrs, { type: "number", min: spec.min, max: spec.max, step: 1 });
    else if (spec.kind === "rating") Object.assign(attrs, { type: "number", min: 0, max: 10, step: 0.1 });
    else attrs.maxlength = spec.max || 500;
    const i = h("input", attrs); i.value = value ?? ""; wrap.append(i);
    get = () => {
      const s = i.value.trim();
      if (spec.kind === "int") return s === "" ? null : Number.parseInt(s, 10);
      if (spec.kind === "rating") return s === "" ? null : Number.parseFloat(s);
      return s === "" ? null : s;
    };
  }
  if (spec.help) wrap.append(h("div", { class: "help", text: spec.help }));
  return { el: wrap, get };
}

const same = (a, b) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null) || (a == null && b === "") || (b == null && a === "");

async function tabMetadata(id, v, body) {
  const inputs = {};
  const original = v.values;
  const form = h("div", { class: "form" });
  const update = () => {
    for (const [n, inp] of Object.entries(inputs)) inp.el.classList.toggle("changed", !same(inp.get(), original[n]));
    const any = Object.keys(inputs).some((n) => !same(inputs[n].get(), original[n]));
    preview.disabled = !any; reset.disabled = !any;
  };
  for (const name of v.order) {
    const inp = fieldInput(name, v.fields[name], original[name], () => update());
    if (!v.can.edit) inp.el.querySelectorAll("input,textarea").forEach((x) => { x.disabled = true; });
    inputs[name] = inp; form.append(inp.el);
  }
  const preview = h("button", { class: "btn", type: "button", text: "Preview changes", disabled: true });
  const reset = h("button", { class: "btn ghost", type: "button", text: "Discard", disabled: true, onclick: () => viewItem(id, "metadata") });
  preview.addEventListener("click", async () => {
    const changes = {};
    for (const [n, inp] of Object.entries(inputs)) { const val = inp.get(); if (!same(val, original[n])) changes[n] = { from: original[n], to: val }; }
    try { const { data } = await api("POST", `/api/items/${id}/preview`, { changes }); showPreview(id, changes, data); }
    catch (e) { fail(e); }
  });
  fill(body, 
    !v.can.edit ? h("div", { class: "notice info", text: "Editing is unavailable for this item." }) : null,
    v.reviewRequired.includes("update") ? h("div", { class: "notice info", text: "Your changes are reviewed before they are applied." }) : null,
    form, v.can.edit ? h("div", { class: "actions" }, reset, preview) : null);
}

function diffTable(rows) {
  return h("table", { class: "diff" }, h("thead", {}, h("tr", {}, h("th", { text: "Field" }), h("th", { text: "Current" }), h("th", { text: "New" }))),
    h("tbody", {}, rows.map((r) => h("tr", {}, h("td", { text: r.label || r.field }), h("td", { class: "old", text: fmt(r.from) }), h("td", { class: "new", text: fmt(r.to) })))));
}

function openDialog(...content) {
  const d = $("#dialog");
  fill(d, ...content);
  if (!d.open) d.showModal();
  return d;
}
const closeDialog = () => $("#dialog").close();

function showPreview(id, changes, p) {
  if (!p.diff.length) { toast("Nothing changed after normalization."); return; }
  const reason = h("input", { placeholder: "Reason (optional)", maxlength: 500, style: null });
  const save = h("button", { class: "btn", type: "button", text: p.reviewRequired ? "Submit for review" : "Save changes" });
  save.addEventListener("click", async () => {
    save.disabled = true;
    try {
      const { data } = await api("POST", `/api/items/${id}/update`, { changes, reason: reason.value });
      closeDialog();
      if (data.status === "pending_review") { toast(`Submitted for review (request #${data.requestId}).`, "ok"); refreshRequestCount(); return viewItem(id, "metadata"); }
      await viewItem(id, "metadata");
      showResult(data);
    } catch (e) {
      save.disabled = false;
      if (e.status === 409) { closeDialog(); toast(e.message, "bad"); return viewItem(id, "metadata"); }
      fail(e);
    }
  });
  openDialog(h("h2", { text: "Review changes" }), diffTable(p.diff),
    ...p.warnings.map((w) => h("div", { class: "notice small", text: w })),
    p.conflicts.length ? h("div", { class: "notice small", text: `Changed by someone else meanwhile: ${p.conflicts.join(", ")}. Reload before saving.` }) : null,
    p.reviewRequired ? h("div", { class: "notice info small", text: "A reviewer must approve this change." }) : null,
    h("div", { class: "field full" }, reason),
    h("div", { class: "actions" }, h("button", { class: "btn ghost", type: "button", text: "Back", onclick: closeDialog }), save));
}

function showResult(r) {
  const msg = r.status === "applied" ? "Saved. Jellyfin now shows the new values." : "Saved, but Jellyfin adjusted some values: " + (r.differences || []).join(", ");
  toast(msg, r.status === "applied" ? "ok" : "bad");
}

async function tabIdentify(id, v, body) {
  const vals = v.values;
  const name = h("input", { value: vals.Name || "", maxlength: 200 });
  const year = h("input", { type: "number", min: 1800, max: 2200, value: vals.ProductionYear ?? "" });
  const ids = {};
  for (const k of ["Imdb", "Tmdb", "Tvdb"]) if (`ProviderIds.${k}` in vals) ids[k] = h("input", { value: vals[`ProviderIds.${k}`] || "", maxlength: 20 });
  const results = h("div", { class: "results" });
  const go = h("button", { class: "btn", type: "submit", text: "Search" });
  const form = h("form", { class: "form" },
    h("label", { class: "field" }, h("span", { text: "Title" }), name),
    h("label", { class: "field" }, h("span", { text: "Year" }), year),
    ...Object.entries(ids).map(([k, inp]) => h("label", { class: "field" }, h("span", { text: `${k} ID` }), inp)),
    h("div", { class: "actions full" }, go));
  form.addEventListener("submit", async (e) => {
    e.preventDefault(); go.disabled = true; fill(results, spinner());
    const providerIds = {};
    for (const [k, inp] of Object.entries(ids)) if (inp.value.trim()) providerIds[k] = inp.value.trim();
    try {
      const { data } = await api("POST", `/api/items/${id}/identify/search`, { name: name.value, year: year.value ? +year.value : null, providerIds });
      fill(results, ...(data.results.length ? data.results.map((r) => resultRow(r, "Choose", () => confirmIdentify(id, r, v)))
        : [h("div", { class: "empty", text: "No matches. Try another title or a provider ID." })]));
    } catch (ex) { fill(results, ); fail(ex); } finally { go.disabled = false; }
  });
  fill(body, imdbSyncBox(id, v), h("h3", { text: "Search by title" }),
    h("p", { class: "muted small", text: "Search the metadata providers configured in Jellyfin and pick the correct match. Jellyfin then replaces this item's metadata with the chosen result. File names are not changed." }), form, h("br"), results);
}

// Look up the provider records for one IMDb ID and sync the item from the chosen one.
function imdbSyncBox(id, v) {
  const input = h("input", { value: v.values["ProviderIds.Imdb"] || "", maxlength: 60, placeholder: "tt0133093 or IMDb link",
    autocomplete: "off", spellcheck: "false", "aria-label": "IMDb ID to sync from" });
  const out = h("div", { class: "results" });
  const go = h("button", { class: "btn", type: "submit", text: "Look up" });
  const form = h("form", { class: "row" }, input, go);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    // Accept a pasted IMDb link; the server validates the bare ID.
    const m = input.value.trim().match(/tt\d{7,10}/);
    const imdb = m ? m[0] : input.value.trim();
    input.value = imdb;
    go.disabled = true; fill(out, spinner());
    try {
      const { data } = await api("POST", `/api/items/${id}/identify/imdb`, { imdb });
      fill(out, ...(data.results.length ? data.results.map((r) => resultRow(r, "Sync", () => confirmIdentify(id, r, v, true)))
        : [h("div", { class: "empty", text: `No provider knows ${data.imdb}. Check the ID on imdb.com.` })]));
    } catch (ex) { fill(out); fail(ex); } finally { go.disabled = false; }
  });
  return h("section", {}, h("h3", { text: "Sync from IMDb ID" }),
    h("p", { class: "muted small", text: "Enter the item's IMDb ID (or paste its IMDb link). The editor looks up only that ID, so the title cannot pull in a wrong match. After you confirm, Jellyfin sets the provider IDs and reloads all unlocked metadata from them." }),
    form, h("br"), out, h("br"));
}

function resultRow(r, label, onclick) {
  return h("div", { class: "result" },
    r.image ? h("img", { src: r.image, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }) : h("div", { class: "ph" }),
    h("div", {}, h("strong", { text: `${r.name}${r.year ? ` (${r.year})` : ""}` }),
      h("div", { class: "muted small", text: [r.provider, ...Object.entries(r.providerIds).map(([k, x]) => `${k}: ${x}`)].join(" · ") }),
      h("div", { class: "ov", text: r.overview || "" })),
    h("button", { class: "btn small", type: "button", text: label, onclick }));
}

function confirmIdentify(id, r, v, viaImdb = false) {
  const imgs = h("input", { type: "checkbox" });
  const reason = h("input", { placeholder: "Reason (optional)", maxlength: 500 });
  const ok = h("button", { class: "btn", type: "button", text: v.reviewRequired.includes("identify") ? "Submit for review" : (viaImdb ? "Sync metadata" : "Identify") });
  ok.addEventListener("click", async () => {
    ok.disabled = true;
    try {
      const { data } = await api("POST", `/api/items/${id}/identify/apply`, { candidate: r.id, replaceImages: imgs.checked, reason: reason.value });
      closeDialog();
      toast(data.status === "pending_review" ? `Submitted for review (request #${data.requestId}).` : (data.status === "queued" ? (viaImdb ? "Sync started. Jellyfin reloads the metadata in the background." : "Identification started. Jellyfin refreshes the item in the background.") : data.status === "applied_with_differences" ? "Identification was incomplete. Check the resulting metadata and provider IDs." : "Identification completed."), "ok");
      setTimeout(() => viewItem(id, "history"), 1500);
    } catch (e) { ok.disabled = false; fail(e); }
  });
  openDialog(h("h2", { text: viaImdb ? "Sync from IMDb ID" : "Identify item" }),
    diffTable([{ label: "Title", from: v.values.Name, to: r.name }, { label: "Year", from: v.values.ProductionYear, to: r.year },
      ...Object.entries(r.providerIds).map(([k, x]) => ({ label: `${k} ID`, from: v.values[`ProviderIds.${k}`], to: x }))]),
    h("div", { class: "notice small", text: (v.boundedProviderRefresh ? "Updates supported unlocked fields with available provider data." : "All unlocked metadata fields are replaced with the provider's data.") + (v.values.LockData ? " This item is locked (Metadata tab), so Jellyfin skips it when reloading." : "") }),
    v.item.type === "Series" ? h("div", { class: "notice info small", text: "For a series, Jellyfin may also reload its seasons and episodes. This can take a few minutes." }) : null,
    h("div", { class: "checks" }, h("label", {}, imgs, v.boundedProviderRefresh ? "Also replace existing primary artwork" : "Also replace existing artwork")), h("br"), reason,
    h("div", { class: "actions" }, h("button", { class: "btn ghost", type: "button", text: "Cancel", onclick: closeDialog }), ok));
}

async function tabArtwork(id, v, body) {
  const current = h("div", { class: "art-grid" }, v.images.length ? v.images.map((im) => {
    const wide = im.type !== "Primary";
    return h("div", { class: "art" + (wide ? " wide" : "") },
      h("img", { src: img(id, im.type, 480, im.type === "Backdrop" ? im.index : null), alt: `${im.type} image`, loading: "lazy" }),
      h("div", { text: `${im.type}${im.type === "Backdrop" ? ` #${im.index + 1}` : ""}` }),
      h("div", { class: "muted", text: im.width ? `${im.width}×${im.height}` : "" }),
      h("div", { class: "row" },
        h("button", { class: "btn ghost small", type: "button", text: "Replace", onclick: () => pickUpload(id, im.type, im.type === "Backdrop" ? im.index : null, v) }),
        h("button", { class: "btn ghost small", type: "button", text: "Delete", onclick: () => confirmDelete(id, im, v) })));
  }) : [h("div", { class: "empty", text: "No artwork yet." })]);
  const typeSel = h("select", {}, v.imageTypes.map((t) => h("option", { value: t, text: t })));
  const remote = h("div", { class: "art-grid" });
  const find = h("button", { class: "btn", type: "button", text: "Find artwork" });
  find.addEventListener("click", () => loadRemote(id, typeSel.value, 0, remote, v));
  const upload = h("button", { class: "btn ghost", type: "button", text: "Upload image", onclick: () => pickUpload(id, typeSel.value, null, v) });
  fill(body, h("h3", { text: "Current artwork" }), current, h("br"),
    h("h3", { text: "Change artwork" }),
    h("div", { class: "row" }, typeSel, find, upload, h("span", { class: "muted small", text: "JPEG, PNG or WebP. Location and camera data are removed before upload." })),
    h("br"), remote);
}

async function loadRemote(id, type, start, box, v) {
  fill(box, spinner());
  try {
    const { data } = await api("GET", `/api/items/${id}/remote-images?type=${encodeURIComponent(type)}&start=${start}`);
    if (!data.images.length) { fill(box, h("div", { class: "empty", text: "No artwork found for this type." })); return; }
    fill(box, ...data.images.map((im) => h("div", { class: "art" + (type !== "Primary" ? " wide" : "") },
      h("img", { src: im.thumb, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }),
      h("div", { class: "muted", text: [im.provider, im.language, im.width ? `${im.width}×${im.height}` : null].filter(Boolean).join(" · ") }),
      h("div", { class: "row" }, h("button", { class: "btn small", type: "button", text: "Use", onclick: async (e) => {
        e.target.disabled = true;
        try {
          const { data: r } = await api("POST", `/api/items/${id}/remote-images/apply`, { candidate: im.id });
          toast(r.status === "pending_review" ? `Submitted for review (request #${r.requestId}).` : `${type} image updated.`, "ok");
          viewItem(id, "artwork");
        } catch (ex) { e.target.disabled = false; fail(ex); }
      } })))),
      start + data.images.length < data.total ? h("button", { class: "btn ghost", type: "button", text: "More", onclick: () => loadRemote(id, type, start + data.images.length, box, v) }) : "");
  } catch (e) { fill(box, ); fail(e); }
}

function pickUpload(id, type, index, v) {
  const input = h("input", { type: "file", accept: "image/jpeg,image/png,image/webp" });
  input.addEventListener("change", () => {
    const file = input.files[0];
    if (!file) return;
    if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) return toast("Choose a JPEG, PNG or WebP image.", "bad");
    if (file.size > 15 * 1024 * 1024) return toast("The image is larger than 15 MB.", "bad");
    const url = URL.createObjectURL(file);
    const ok = h("button", { class: "btn", type: "button", text: v.reviewRequired.includes("image_upload") ? "Submit for review" : "Upload" });
    ok.addEventListener("click", async () => {
      ok.disabled = true;
      try {
        const q = index !== null && index !== undefined ? `?index=${index}` : "";
        const { data } = await api("POST", `/api/items/${id}/images/${type}${q}`, file, { raw: true, contentType: file.type });
        closeDialog(); URL.revokeObjectURL(url);
        toast(data.status === "pending_review" ? `Submitted for review (request #${data.requestId}).` : `${type} image uploaded.`, "ok");
        viewItem(id, "artwork");
      } catch (e) { ok.disabled = false; fail(e); }
    });
    openDialog(h("h2", { text: `Upload ${type} image` }), h("img", { src: url, alt: "Preview", style: null, class: "preview", width: 240 }),
      h("p", { class: "muted small", text: `${file.name} · ${(file.size / 1024).toFixed(0)} KB` }),
      h("div", { class: "actions" }, h("button", { class: "btn ghost", type: "button", text: "Cancel", onclick: () => { closeDialog(); URL.revokeObjectURL(url); } }), ok));
  });
  input.click();
}

function confirmDelete(id, im, v) {
  const ok = h("button", { class: "btn danger", type: "button", text: "Delete image" });
  ok.addEventListener("click", async () => {
    ok.disabled = true;
    try {
      const { data } = await api("POST", `/api/items/${id}/images/${im.type}/delete`, { index: im.type === "Backdrop" ? im.index : null });
      closeDialog(); toast(data.status === "pending_review" ? `Submitted for review (request #${data.requestId}).` : "Image deleted. It can be restored from History.", "ok");
      viewItem(id, "artwork");
    } catch (e) { ok.disabled = false; fail(e); }
  });
  openDialog(h("h2", { text: `Delete ${im.type} image?` }), h("p", { class: "muted", text: "A copy is kept so the deletion can be reverted from the item's history." }),
    h("div", { class: "actions" }, h("button", { class: "btn ghost", type: "button", text: "Cancel", onclick: closeDialog }), ok));
}

async function tabRefresh(id, v, body) {
  const bulk = v.can.bulk;
  const bounded = v.boundedProviderRefresh;
  const full = h("input", { type: "radio", name: "mode", value: "full" });
  const missing = h("input", { type: "radio", name: "mode", value: "missing", checked: true });
  const imgs = h("input", { type: "checkbox" });
  const go = h("button", { class: "btn", type: "button", text: bulk ? `Refresh entire ${v.item.type.toLowerCase()}` : "Refresh item" });
  const run = async (confirm) => {
    go.disabled = true;
    try {
      const { data } = await api("POST", `/api/items/${id}/refresh`, { full: full.checked, replaceImages: imgs.checked, confirm });
      closeDialog();
      toast(data.status === "pending_review" ? `Submitted for review (request #${data.requestId}).` : data.status === "queued" ? "Refresh started. Jellyfin updates the metadata in the background." : "Refresh completed.", "ok");
    } catch (e) {
      if (e.status === 428) return askConfirm(e.body);
      fail(e);
    } finally { go.disabled = false; }
  };
  const askConfirm = (info) => {
    const typed = h("input", { placeholder: info.confirmName, autocomplete: "off" });
    const ok = h("button", { class: "btn danger", type: "button", text: "Start refresh", disabled: true });
    typed.addEventListener("input", () => { ok.disabled = typed.value.trim().toLowerCase() !== String(info.confirmName).trim().toLowerCase(); });
    ok.addEventListener("click", () => run(typed.value));
    openDialog(h("h2", { text: "Confirm bulk refresh" }),
      h("p", { text: `This refreshes ${info.episodes} episodes${full.checked ? (bounded ? " and replaces supported unlocked metadata" : " and replaces their unlocked metadata") : ""}${imgs.checked ? (bounded ? " and primary artwork" : " and artwork") : ""}.` }),
      h("p", { class: "muted small", text: "Type the name to confirm:" }), typed,
      h("div", { class: "actions" }, h("button", { class: "btn ghost", type: "button", text: "Cancel", onclick: closeDialog }), ok));
    typed.focus();
  };
  go.addEventListener("click", () => run(undefined));
  fill(body, 
    h("div", { class: "checks", style: null },
      h("label", {}, missing, bounded ? "Fill missing supported fields from providers" : "Find missing metadata (keeps existing values)"),
      h("label", {}, full, bounded ? "Replace supported unlocked fields with provider values" : "Replace all metadata (unlocked fields are overwritten)"),
      h("label", {}, imgs, v.boundedProviderRefresh ? "Replace existing primary artwork" : "Replace existing artwork")),
    bulk ? h("div", { class: "notice small", text: bounded ? "Refresh the season and its existing episodes. The server can refuse this operation while a viewer is transcoding." : "This refreshes every season and episode. It is limited in size and frequency, and it is refused while Jellyfin is transcoding for a viewer." }) : null,
    bounded ? h("div", { class: "notice small", text: "Uses enabled remote providers for supported metadata and primary artwork." }) : null,
    h("div", { class: "notice info small", text: "Lock fields or the whole item first if your manual corrections must survive a refresh." }),
    h("div", { class: "actions" }, go));
}

function historyTable(rows, showItem) {
  if (!rows.length) return h("div", { class: "empty", text: "No changes recorded yet." });
  return h("table", { class: "list" }, h("thead", {}, h("tr", {}, ...["When", "Who", showItem ? "Item" : null, "Change", "Status", ""].filter((x) => x !== null).map((x) => h("th", { text: x })))),
    h("tbody", {}, rows.map((r) => {
      const changes = r.before && r.after ? Object.keys(r.after).map((f) => `${f}: ${fmt(r.before[f])} → ${fmt(r.after[f])}`).join("\n")
        : r.detail ? Object.entries(r.detail).filter(([k]) => !["sha256"].includes(k)).map(([k, x]) => `${k}: ${typeof x === "object" ? JSON.stringify(x) : x}`).join("\n") : "";
      const revert = r.revertible && state.session.role !== "viewer" ? h("button", { class: "btn ghost small", type: "button", text: "Revert", onclick: () => doRevert(r) }) : r.reverted ? h("span", { class: "muted small", text: "reverted" }) : "";
      return h("tr", {}, h("td", { class: "small", text: when(r.ts) }), h("td", { text: r.user || "" }),
        showItem ? h("td", {}, h("a", { href: `#/item/${r.itemId}`, text: r.itemName || r.itemId })) : null,
        h("td", {}, h("strong", { text: r.action + (r.reverts ? ` of #${r.reverts}` : "") }), h("div", { class: "small muted", style: null, text: changes })),
        h("td", {}, h("span", { class: "status " + r.outcome, text: r.outcome.replace(/_/g, " ") })), h("td", {}, revert));
    })));
}

async function doRevert(r) {
  const ok = h("button", { class: "btn", type: "button", text: "Revert" });
  ok.addEventListener("click", async () => {
    ok.disabled = true;
    try {
      const { data } = await api("POST", `/api/history/${r.id}/revert`, { confirm: true });
      closeDialog(); toast(data.status === "pending_review" ? `Submitted for review (request #${data.requestId}).` : "Change reverted.", "ok"); route();
    } catch (e) { ok.disabled = false; if (e.status === 409) { closeDialog(); } fail(e); }
  });
  openDialog(h("h2", { text: `Revert change #${r.id}?` }),
    r.before && r.after ? diffTable(Object.keys(r.after).map((f) => ({ field: f, from: r.after[f], to: r.before[f] }))) : h("p", { text: r.action.startsWith("image") ? "The previous image is restored." : "The values from before this change are restored." }),
    h("div", { class: "actions" }, h("button", { class: "btn ghost", type: "button", text: "Cancel", onclick: closeDialog }), ok));
}

async function tabHistory(id, v, body) {
  const { data } = await api("GET", `/api/items/${id}/history`);
  fill(body, historyTable(data.history, false));
}

async function viewHistory() {
  const { data } = await api("GET", "/api/history");
  fill(main(), h("h1", { text: state.session.role === "reviewer" ? "Recent changes" : "My recent changes" }), h("div", { class: "panel" }, historyTable(data.history, true)));
}

async function viewRequests() {
  const { data } = await api("GET", "/api/requests?status=pending");
  const reviewer = state.session.role === "reviewer";
  const rows = data.requests.map((r) => h("div", { class: "panel", style: null },
    h("div", { class: "row" }, h("strong", {}, h("a", { href: `#/item/${r.itemId}`, text: r.itemName || r.itemId })),
      h("span", { class: "muted small", text: `#${r.id} · ${r.operation} · ${r.requester} · ${when(r.created)}` })),
    r.reason ? h("p", { class: "small", text: `Reason: ${r.reason}` }) : null,
    diffTable(r.summary),
    r.hasAttachment ? h("img", { src: "api/requests/" + r.id + "/attachment", loading: "lazy",
      width: 200, alt: "Submitted artwork" }) : null,
    r.needsResubmission ? h("p", { class: "notice small", text: "This request needs to be withdrawn or rejected and submitted again under the current policy." }) : null,
    h("div", { class: "actions" },
      r.mine || reviewer ? h("button", { class: "btn ghost small", type: "button", text: r.mine ? "Withdraw" : "Reject", onclick: () => decide(r, false) }) : null,
      reviewer && !r.mine && !r.needsResubmission ? h("button", { class: "btn small", type: "button", text: "Approve and apply", onclick: () => decide(r, true) }) : null)));
  fill(main(), h("h1", { text: "Pending change requests" }),
    rows.length ? h("div", { class: "results" }, rows) : h("div", { class: "empty", text: "No pending requests." }));
}

async function decide(r, approve) {
  try {
    await api("POST", `/api/requests/${r.id}/${approve ? "approve" : "reject"}`, { note: "" });
    toast(approve ? "Approved and applied." : "Request closed.", "ok");
  } catch (e) { fail(e); }
  refreshRequestCount(); viewRequests();
}

// ---------------------------------------------------------------- wiring
document.addEventListener("DOMContentLoaded", () => {
  $("#search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = $("#search-input").value.trim();
    if (q) location.hash = `#/search/${encodeURIComponent(q)}`;
  });
  $("#logout").addEventListener("click", async () => {
    try { await api("POST", "/api/logout", {}); } catch { /* ignore */ }
    state.session = null; showLogin("Signed out.");
  });
  window.addEventListener("hashchange", route);
  route();
});
