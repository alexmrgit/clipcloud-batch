"use strict";
const TOKEN = document.querySelector("meta[name=token]").content;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const plural = (n, w) => n + " " + w + (n === 1 ? "" : "s");
const picUrl = (kind, f, folder) => "/" + kind + "/" + f.split("/").map(encodeURIComponent).join("/") + "?t=" + TOKEN + (folder ? "&b=" + encodeURIComponent(folder) : "");
const baseName = (p) => String(p || "").split(/[\\/]/).filter(Boolean).pop() || p;
const ICON_X = '<svg viewBox="0 0 20 20"><path d="M5 5l10 10M15 5L5 15"/></svg>';
const ICON_MORE = '<svg viewBox="0 0 20 20"><path d="M5 8l5 5 5-5"/></svg>';
const PAGE = 200;

const S = {
  view: "", routes: [], route: "direct", account: null, styles: [], prices: {}, pricesAsked: {}, keysFile: "", app: false,
  // the table being prepared
  table: null, mapping: {}, edits: {}, removed: new Set(), nextRow: 0, oneStyle: false, unknownDefault: false, onlyBad: false,
  limit: PAGE, open: new Set(), style: "HD-HQ", fmt: "png", preview: null, plan: null, planSeq: 0, pvSeq: 0, outTouched: false,
  // the open batch
  rows: new Map(), version: 0, running: false, d: null, filter: "all", search: "", mode: "grid", shown: PAGE, drafts: {},
  poll: null, rest: null, restKey: "", attAll: false, batch: "", stopping: false, notify: false,
  look: null, picking: null, browse: null,
};

// ---------------------------------------------------------------- basics
async function api(path, body) {
  let r;
  try {
    r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json", "X-Token": TOKEN}, body: JSON.stringify(body || {})});
  } catch (e) { throw new Error("The program is closed. Start it again to go on."); }
  const data = await r.json().catch(() => ({error: "Unexpected answer (HTTP " + r.status + ")"}));
  if (!r.ok) throw Object.assign(new Error(data.error || "HTTP " + r.status), {again: !!data.again});
  return data;
}
let toastTimer;
function toast(text, opts = {}) {
  const t = $("toast"), b = $("toast-act");
  $("toast-text").textContent = text;
  t.className = opts.bad ? "bad" : "";
  b.classList.toggle("hidden", !opts.action);
  if (opts.action) { b.textContent = opts.action; b.onclick = () => { hideToast(); opts.run(); }; }
  if (t.showPopover) { t.popover = "manual"; if (t.matches(":popover-open")) t.hidePopover(); t.showPopover(); }   // above open dialogs
  clearTimeout(toastTimer);
  toastTimer = setTimeout(hideToast, opts.bad ? 8000 : opts.action ? 7000 : 3500);
}
function hideToast() { const t = $("toast"); if (t.showPopover && t.matches(":popover-open")) t.hidePopover(); t.className = "hidden"; }
const fail = (e) => toast(e.message || String(e), {bad: true});
function ask(title, text, yes, no) {
  $("c-title").textContent = title; $("c-text").textContent = text;
  $("c-yes").textContent = yes || "OK"; $("c-no").textContent = no || "Cancel";
  $("d-confirm").showModal(); $("c-yes").focus();
  return new Promise((res) => { S.answer = res; });
}
function answer(v) { const f = S.answer; S.answer = null; if ($("d-confirm").open) $("d-confirm").close(); if (f) f(v); }
function ago(t) {
  const s = Date.now() / 1000 - (t || 0);
  if (s < 90) return "just now"; if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago"; return plural(Math.round(s / 86400), "day") + " ago";
}
function left(s) { if (s < 60) return "less than a minute left"; const m = Math.round(s / 60); return m < 60 ? "about " + m + " min left" : "about " + (m / 60).toFixed(1) + " h left"; }
/* Put a list of {key, html} into a box. Elements whose html did not change stay, so pictures do not
   blink and a field someone is typing in is left alone. */
function patch(box, items) {
  const old = box._items || new Map(), now = new Map(), nodes = [];
  for (const it of items) {
    let o = old.get(it.key);
    if (!o || (o.html !== it.html && !o.el.contains(document.activeElement))) {
      const t = document.createElement("template"); t.innerHTML = it.html.trim();
      o = {el: t.content.firstElementChild, html: it.html};
      if (it.ready) it.ready(o.el);
    }
    now.set(it.key, o); nodes.push(o.el);
  }
  box._items = now;
  const same = box.children.length === nodes.length && nodes.every((n, i) => box.children[i] === n);
  if (!same) {
    const keep = new Set(nodes);
    [...box.children].forEach((c) => { if (!keep.has(c)) c.remove(); });
    nodes.forEach((n, i) => { if (box.children[i] !== n) box.insertBefore(n, box.children[i] || null); });
  }
}
function setHtml(el, html) { if (el._html !== html) { el._html = html; el.innerHTML = html; } }
function show(view) {
  S.view = view;
  for (const v of ["home", "edit", "batch"]) $("v-" + v).classList.toggle("hidden", v !== view);
  window.scrollTo(0, 0);
  if (view !== "batch") document.title = "ClipCloud Batch";
}
const savePrefs = (p) => api("/api/prefs", p).catch(() => {});
const freeKey = () => S.route === "direct" && S.account && S.account.ok && S.account.usd === 0;
const freeOnly = () => freeKey() && S.account.free_left > 0;

// ---------------------------------------------------------------- account
async function boot() {
  const s = await api("/api/state");
  S.routes = s.routes.filter((r) => !r.disabled); S.keysFile = s.keys_file; S.app = s.app; S.running = s.running;
  $("menu-quit").classList.toggle("hidden", !s.can_quit || s.app);
  $("k-route").innerHTML = S.routes.map((r) => `<option value="${r.name}">${esc(r.label)}</option>`).join("");
  $("k-file").textContent = "Saved as plain text in " + s.keys_file;
  S.route = (S.routes.find((r) => r.has_key) || {name: "direct"}).name;
  const p = s.prefs || {};
  if (p.style) S.style = p.style;
  if (p.format) S.fmt = p.format;
  if (p.view) S.mode = p.view;
  if (p.names) $("names").value = p.names;
  if (p.post) $("post").value = p.post;
  seg("fmt", S.fmt); seg("view", S.mode);
  renderRecent(s.recent);
  if (s.batch) openBatch(s.batch.out_dir); else show("home");
  await refreshAccount();
}
async function refreshAccount() {
  let a;
  try { a = await api("/api/account", {route: S.route}); } catch (e) { a = {ok: false, error: e.message}; }
  S.account = a;
  const label = {direct: "ClipCloud", apimarket: "api.market", apify: "Apify"}[S.route] || S.route;
  $("acct-dot").className = "dot " + (a.ok ? "ok" : a.missing ? "" : "bad");
  $("acct-text").textContent = a.ok
    ? (a.usd == null ? label + " connected" : (a.usd > 0 ? a.usd_text : "Free key") + " · " + a.free_left + " free today")
    : a.missing ? "Add a key" : "Key problem";
  $("acct").title = a.error || "Account and key";
  $("connect").classList.toggle("hidden", a.ok);
  if (!a.ok && !a.missing) $("connect-err").textContent = a.error || "";
  S.accountAt = Date.now();
  await loadStyles();
  changed();
  if (S.view === "batch" && S.d) renderStatus(S.d);
}
// free images come back every day: a window left open overnight must notice it
const freshAccount = () => { if (S.accountAt && Date.now() - S.accountAt > 120000 && !document.hidden) refreshAccount().catch(() => {}); };
window.addEventListener("focus", freshAccount); document.addEventListener("visibilitychange", freshAccount);
setInterval(() => { if (Date.now() - (S.accountAt || 0) > 900000) freshAccount(); }, 60000);
async function loadStyles() {
  try { S.styles = (await api("/api/styles", {route: S.route})).styles; } catch (e) { return; }
  if (!S.styles.some((s) => s.name === S.style)) S.style = S.styles.some((s) => s.name === "HD-HQ") ? "HD-HQ" : (S.styles[0] || {name: "HD-HQ"}).name;
  renderSettings();
}
async function loadPrices() {
  const route = S.route;
  if (!(S.account && S.account.ok) || S.pricesAsked[route]) return;
  const asked = S.pricesAsked[route] = {};
  let all = false;
  try {
    const d = await api("/api/prices", {route});
    if (S.pricesAsked[route] === asked) { S.prices[route] = d.prices; all = d.all; }
  } catch (e) { /* asked again the next time the prices are needed */ }
  if (!all && S.pricesAsked[route] === asked) delete S.pricesAsked[route];
}
const price = (style) => (S.prices[S.route] || {})[style] || "";
const KEY_HELP = {
  direct: 'Get a free key at the <a href="https://clipcloud.cliplabs.top/panel/" target="_blank" rel="noopener">ClipCloud panel</a> or from <a href="https://t.me/clipcloudbot" target="_blank" rel="noopener">@clipcloudbot</a>. It starts with clip-.',
  apimarket: "Copy the key from your api.market dashboard. api.market charges for each image.",
  apify: "In Apify Console open Settings, then API & Integrations. The images are paid from your Apify account."};
function openKey() {
  $("k-route").value = S.route; $("k-key").value = ""; $("k-err").textContent = "";
  keyHelp(); $("d-key").showModal(); $("k-key").focus();
}
function keyHelp() {
  const r = $("k-route").value, info = S.routes.find((x) => x.name === r) || {}, a = S.account || {};
  $("k-help").innerHTML = KEY_HELP[r] || "";
  $("k-lab").textContent = (info.has_key ? "New " : "") + (r === "apify" ? "token" : "key");
  $("k-lab").textContent = $("k-lab").textContent[0].toUpperCase() + $("k-lab").textContent.slice(1);
  $("k-key").placeholder = r === "direct" ? "clip-…" : "";
  $("k-forget").classList.toggle("hidden", !info.saved);
  const now = r === S.route && !a.missing ? (a.ok ? (a.usd == null ? "The key works." : `Balance ${a.usd_text}, ${plural(a.free_left, "free image")} left today.`) : a.error) : "";
  $("k-now").textContent = now || ""; $("k-now").className = "note" + (now ? "" : " hidden") + (a.ok ? "" : " bad");
  $("k-save").textContent = info.has_key && !$("k-key").value.trim() ? "Use this account" : "Connect";
}
const routeOfKey = (v) => v.startsWith("clip-") ? "direct" : v.startsWith("apify_api_") ? "apify" : null;
async function useKey(route, key, remember) {
  if (key) await api("/api/key", {route, key, remember});
  else if (!(S.routes.find((r) => r.name === route) || {}).has_key) throw new Error("Paste the key first.");
  S.route = route;
  S.routes = (await api("/api/state")).routes.filter((r) => !r.disabled);
  delete S.prices[route]; delete S.pricesAsked[route]; $("connect-err").textContent = "";
  await refreshAccount();
}

// ---------------------------------------------------------------- start page
function renderRecent(list) {
  $("recent-wrap").classList.toggle("hidden", !list.length);
  patch($("recent"), list.map((b) => {
    const covers = (b.covers || []).map((f) => `<img src="${esc(picUrl("thumb", f, b.path))}" alt="" loading="lazy">`).join("") || "<span>No pictures yet</span>";
    const more = b.open ? `<span>${plural(b.open, "row")} not finished</span>` : "";
    const bad = b.problems ? `<span class="st-prob">${plural(b.problems, "problem")}</span>` : "";
    return {key: b.path, html: `<div class="batch"><button class="covers" data-act="open-batch" data-path="${esc(b.path)}" aria-label="Open ${esc(baseName(b.label))}">${covers}</button>
      <div class="txt"><b title="${esc(b.label)}">${esc(baseName(b.label))}</b><span class="hint">${b.done} of ${b.total} done · ${ago(b.updated)}</span>
      <span class="hint">${[more, bad].filter(Boolean).join(" · ")}</span><button data-act="open-batch" data-path="${esc(b.path)}" ${b.open ? 'class="primary"' : ""}>${b.open ? "Continue" : "Open"}</button></div>
      <button class="icon x" data-act="forget-batch" data-path="${esc(b.path)}" title="Remove from this list. The files stay." aria-label="Remove from this list">${ICON_X}</button></div>`};
  }));
}
async function goHome() {
  if (!S.running && S.view === "batch") { clearTimeout(S.poll); await api("/api/close-batch").catch(() => {}); S.rows = new Map(); }
  show("home");
  renderNow();
  renderRecent((await api("/api/state")).recent);
}
function renderNow() {
  const d = S.d, on = S.running && d;
  $("now").classList.toggle("hidden", !on);
  if (!on) return;
  const c = d.counts, total = d.total - (c.skipped || 0);
  setHtml($("now"), `<span class="grow"><b>${esc(baseName(d.out_dir))}</b> is being made: ${c.done || 0} of ${total} done</span><span>Show</span>`);
}

// ---------------------------------------------------------------- loading a table
async function readFile(f) {
  if (!f) return;
  if (f.size > 50 * 1024 * 1024) return fail(new Error("The file is larger than 50 MB. Split it into smaller tables."));
  const data = await new Promise((res, rej) => {
    const rd = new FileReader();
    rd.onload = () => res(String(rd.result).split(",")[1] || ""); rd.onerror = () => rej(new Error("The file could not be read."));
    rd.readAsDataURL(f);
  });
  await loadTable({filename: f.name, data});
}
async function loadTable(body) {
  const d = await api("/api/table", body);
  Object.assign(S, {table: d, mapping: d.mapping, edits: {}, removed: new Set(), nextRow: d.last_line + 1, oneStyle: false, unknownDefault: false,
    onlyBad: false, limit: PAGE, open: new Set(), preview: null, plan: null, outTouched: false});
  $("out").value = d.out_dir; $("plist")._items = null; $("plist").innerHTML = "";
  $("btn-start").disabled = $("btn-test").disabled = true; $("price")._html = null; $("price").innerHTML = "";
  if (S.view !== "edit") show("edit");
  tableHead(); renderSettings();
  await preview(); plan();
}
async function rereadTable() {
  if (Object.keys(S.edits).length || S.removed.size) {
    if (!await ask("Read the table again?", "Your changes in the rows will be lost.", "Read again")) { fillColumns(); return; }
  }
  const out = $("out").value, touched = S.outTouched;
  await loadTable({again: true, sheet: $("sheet").value || null, header: $("has-header").checked ? "yes" : "no"});
  if (touched) { $("out").value = out; S.outTouched = true; }
  fillColumns();
}
function tableHead() {
  const d = S.table;
  $("e-title").textContent = d.name === "pasted prompts" ? "New batch" : d.name;
  $("btn-columns").classList.toggle("hidden", d.headers.length < 2 && !(d.sheets && d.sheets.length > 1) && !d.note);
  $("table-note").classList.toggle("hidden", !d.note);
  setHtml($("table-note"), d.note ? `<span>${esc(d.note)}</span><button data-act="columns">Columns</button>` : "");
}
const FIELDS = [["prompt", "Prompt"], ["style", "Style"], ["count", "Number of images"], ["negative", "Things to avoid"], ["name", "File name"]];
function fillColumns() {
  const d = S.table;
  $("map-row").innerHTML = FIELDS.map(([k, t]) => `<div class="f"><label class="lab" for="m-${k}">${t}</label><select id="m-${k}" data-f="${k}">` +
    (k === "prompt" ? "" : '<option value="">None</option>') + d.headers.map((h) => `<option value="${esc(h)}" ${S.mapping[k] === h ? "selected" : ""}>${esc(h)}</option>`).join("") + "</select></div>").join("");
  const many = d.sheets && d.sheets.length > 1;
  $("sheet-wrap").classList.toggle("hidden", !many);
  $("sheet").innerHTML = (d.sheets || []).map((s) => `<option ${s === d.sheet ? "selected" : ""}>${esc(s)}</option>`).join("");
  $("has-header").checked = !!d.has_header;
}

// ---------------------------------------------------------------- prompts
function form() {
  return {route: S.route, mapping: S.mapping, edits: S.edits, removed: [...S.removed], one_style: S.oneStyle, style: S.style, count: count(),
    negative: $("negative").value, format: S.fmt, names: $("names").value, out_dir: $("out").value, post_concurrency: +$("post").value || 5,
    max_usd: $("cap").value === "" ? null : +$("cap").value, unknown_style: S.unknownDefault ? "default" : "skip", free_only: freeOnly()};
}
const count = () => Math.min(10, Math.max(1, Math.round(+$("count").value) || 1));
let pvTimer, planTimer;
function changed(now) {
  if (!S.table) return;
  clearTimeout(pvTimer); clearTimeout(planTimer);
  $("btn-start").disabled = $("btn-test").disabled = true;
  S.plan = null;
  pvTimer = setTimeout(preview, now ? 0 : 250); planTimer = setTimeout(plan, now ? 100 : 600);
}
function styleInfo(name) { return S.styles.find((s) => s.name === name) || {name, title: name, size: "", sample: false}; }
function stylePic(s) { return s.sample ? `<img src="/styles/${encodeURIComponent(s.name)}.webp" alt="" loading="lazy">` : '<i class="nopic"></i>'; }
async function preview() {
  if (!S.table) return;
  const seq = ++S.pvSeq;
  let p;
  try { p = await api("/api/preview", {...form(), limit: S.limit, only_bad: S.onlyBad}); }
  catch (e) { if (seq === S.pvSeq) fail(e); return; }
  if (seq !== S.pvSeq) return;
  S.preview = p;
  $("e-sub").textContent = [plural(p.total, "row"), plural(p.images, "image")].join(" · ");
  patch($("plist"), p.rows.map((r) => ({key: r.row, html: promptRow(r), ready: fillPrompt(r)})));
  // rows someone is typing in are not replaced: only their message and colour change
  const act = document.activeElement && document.activeElement.closest ? document.activeElement.closest(".prow") : null;
  if (act) { const r = p.rows.find((x) => x.row === +act.dataset.row); if (r) { act.classList.toggle("bad", !!r.error); act.querySelector(".msg").textContent = rowMessage(r); } }
  $("pmore").classList.toggle("hidden", p.shown_of <= p.rows.length);
  $("pmore").textContent = `Show more rows (${p.shown_of - p.rows.length} left)`;
  const u = p.unknown_styles;
  const name = esc(styleInfo(S.style).title), bad = p.skipped || S.onlyBad;
  $("bad-bar").classList.toggle("hidden", !bad && !S.unknownDefault);
  setHtml($("bad-bar"), `<span>${bad ? plural(p.skipped, "row") + " will be skipped." : ""}${u.length ? ` ClipCloud has no style ${u.map((x) => `“${esc(x)}”`).join(", ")}.` : ""}${S.unknownDefault ? ` Rows with an unknown style use ${name}.` : ""}</span>` +
    (u.length ? `<button data-act="unknown-default">Use ${name} instead</button>` : "") + (S.unknownDefault ? '<button data-act="unknown-skip">Skip them</button>' : "") +
    (bad ? `<button data-act="only-bad">${S.onlyBad ? "Show all rows" : "Show these rows"}</button>` : ""));
  const own = p.own_style;
  setHtml($("style-note"), S.oneStyle ? 'Used for every row. <button class="link" data-act="own-styles">Use the styles of the rows</button>'
    : own ? `${own === p.total ? "Every row has its own style" : own === 1 ? "1 row has its own style" : own + " rows have their own style"}. <button class="link" data-act="one-style">Use this one for all</button>` : "");
}
const ERRORS = {"no prompt": "No prompt. This row is skipped."};
function rowMessage(r) {
  if (r.sent) return "Already made";
  if (r.error) return ERRORS[r.error] || "Skipped: " + r.error;
  return "";
}
function promptRow(r) {
  const s = styleInfo(r.style), open = S.open.has(r.row) || (S.edits[r.row] && S.edits[r.row]._open), dis = r.sent ? "disabled" : "";
  const known = S.styles.some((x) => x.name === r.style);
  return `<div class="prow ${r.error ? "bad" : ""} ${r.sent ? "sent" : ""}" data-row="${r.row}"><span class="n">${r.row}</span>
    <div><textarea rows="1" data-k="prompt" spellcheck="false" aria-label="Prompt, row ${r.row}" placeholder="Prompt" ${dis}>${esc(r.prompt)}</textarea><div class="msg">${esc(rowMessage(r))}</div>` +
    (open ? `<div class="extra"><input type="text" data-k="negative" placeholder="Avoid" aria-label="Avoid" value="${esc(r.negative)}" ${dis}><input type="text" data-k="name" placeholder="File name" aria-label="File name" value="${esc(r.name)}" ${dis}></div>` : "") +
    `</div><button class="style-btn ${r.own && !S.oneStyle ? "" : "def"}" data-act="pick-row" data-row="${r.row}" title="${esc(r.note || (r.own ? "The style of this row" : "The style from the settings"))}" ${dis}>${stylePic(s)}<span>${esc(known ? s.title : r.style)}</span></button>
    <input type="number" class="cnt" data-k="count" min="1" max="10" value="${r.count}" aria-label="Images, row ${r.row}" title="Number of images" ${dis}>
    <div class="btns"><button class="icon" data-act="row-more" data-row="${r.row}" title="Avoid and file name" aria-label="Avoid and file name, row ${r.row}">${ICON_MORE}</button><button class="icon" data-act="row-del" data-row="${r.row}" title="Remove the row" aria-label="Remove row ${r.row}" ${dis}>${ICON_X}</button></div></div>`;
}
function fillPrompt() { return (el) => requestAnimationFrame(() => grow(el.querySelector("textarea"))); }
function grow(t) { if (!t || !t.isConnected) return; t.style.height = "auto"; t.style.height = Math.max(36, t.scrollHeight + 2) + "px"; }
function edit(row, field, value) { (S.edits[row] = S.edits[row] || {})[field] = value; changed(); }
function addRow() {
  const n = S.nextRow++;
  S.edits[n] = {prompt: ""}; S.onlyBad = false; S.limit = Math.max(S.limit, (S.preview ? S.preview.total : 0) + 1);
  preview().then(() => { const t = document.querySelector(`.prow[data-row="${n}"] textarea`); if (t) { t.scrollIntoView({block: "center"}); t.focus(); } });
  changed();
}
function removeRow(n) {
  const before = S.edits[n], isNew = n > S.table.last_line;
  if (isNew) delete S.edits[n]; else S.removed.add(n);
  changed(true);
  toast("Row " + n + " removed.", {action: "Undo", run: () => { if (isNew) S.edits[n] = before; else S.removed.delete(n); changed(true); }});
}
function renderSettings() {
  const s = styleInfo(S.style), p = price(s.name);
  setHtml($("def-style"), stylePic(s) + `<span>${esc(s.title)}<small>${esc([s.size, p].filter(Boolean).join(" · "))}</small></span>`);
}
function seg(id, v) { [...$(id).children].forEach((b) => { b.classList.toggle("on", b.dataset.v === v); b.setAttribute("aria-pressed", b.dataset.v === v); }); }

// ---------------------------------------------------------------- price and start
const AGAIN = '<button data-act="replan">Try again</button>';
async function plan() {
  if (!S.table) return;
  const box = $("price"), start = $("btn-start"), test = $("btn-test");
  start.disabled = test.disabled = true;
  const a = S.account;
  if (!a) return;
  if (!a.ok) {
    setHtml(box, `<p class="hint">${a.missing ? "Add a key to see the price and start." : esc(a.error)}</p>`);
    start.textContent = a.missing ? "Add a key" : "Check the key"; start.disabled = false; start.dataset.act = "key"; test.classList.add("hidden");
    return;
  }
  start.dataset.act = "start";
  const seq = ++S.planSeq;
  let p;
  try { p = await api("/api/plan", form()); }
  catch (e) { if (seq === S.planSeq) { setHtml(box, e.again ? `<div class="note bad"><span>${esc(e.message)} ${AGAIN}</span></div>` : `<p class="err">${esc(e.message)}</p>`); start.textContent = "Make images"; test.classList.add("hidden"); } return; }
  if (seq !== S.planSeq) return;
  S.plan = p;
  const sm = p.summary, f = p.folder, notes = [], direct = p.route === "direct";
  const allFree = direct && sm.balance_usd === 0 && p.send_images > 0 && p.send_images <= (sm.free_left || 0);
  let blocked = false;
  let html = `<div class="sum"><span>${plural(p.send_images, "image")}</span><span>${allFree ? "Free" : esc(p.send_usd_text || "Price unknown")}</span></div>`;
  if (p.styles.length > 1 && p.styles.length <= 6) html += p.styles.map((x) => `<div class="line"><span>${esc(styleInfo(x.style).title)} × ${x.images}</span><span>${esc(x.cost)}</span></div>`).join("");
  if (p.per_job) html += `<div class="line"><span>Apify fee for each row</span><span>${esc(p.per_job)}</span></div>`;
  const panel = '<a href="https://clipcloud.cliplabs.top/panel/" target="_blank" rel="noopener">Top up</a>';
  if (direct && sm.balance_usd === 0) {
    if (!sm.free_left) { notes.push(["warn", `Today's free images are used up. ${panel} or come back tomorrow.`]); blocked = true; }
    else if (sm.left_images) notes.push(["", `${plural(sm.free_today, "image")} free today, the other ${sm.left_images} wait. Continue the batch ${sm.free_days === 1 ? "tomorrow" : "over the next " + sm.free_days + " days"}, or ${panel.replace("Top", "top")}${sm.left_usd_text ? " " + esc(sm.left_usd_text) : ""}.`]);
  } else if (direct && sm.balance_usd != null) {
    html += `<div class="line"><span>Your balance</span><span>${esc(sm.balance_usd_text)}</span></div>`;
    if (sm.left_images) notes.push(["warn", `The balance does not cover ${plural(sm.left_images, "image")}. ${panel}, or the rest will wait.`]);
  }
  const fresh = (text) => f.fresh ? ` <button data-act="fresh-folder">${text}</button>` : "", nothing = !p.send_rows && p.sent_before;
  if (nothing) html = "";
  // one message about the folder is enough: the most important one
  if (f.warning) notes.push([f.writable ? "warn" : "bad", esc(f.warning) + fresh("Use a new folder")]);
  else if (p.changed) notes.push(["warn", `${plural(p.changed, "prompt")} changed after the images were made.${nothing ? " The rest is ready." : ""} <button data-act="open-made">Show the images</button>` + fresh("Make all in a new folder")]);
  else if (nothing) notes.push(["", 'Everything in this table is already made. <button data-act="open-made">Show the images</button>' + fresh("Make again in a new folder")]);
  if (p.sent_before && !nothing) html += `<div class="line"><span>Already made</span><span>${plural(p.sent_before, "row")}</span></div>`;
  (p.notes || []).filter((n) => !n.startsWith("Free today")).forEach((n) => notes.push(["", esc(n)]));
  if (p.send_rows && !p.send_usd_text && !allFree) notes.push(["warn", `Some prices could not be read. ${AGAIN}`]);
  if (S.running) { notes.push(["", "Another batch is being made. Wait for it or stop it first."]); blocked = true; }
  setHtml(box, html + notes.map(([c, t]) => `<div class="note ${c}"><span>${t}</span></div>`).join(""));
  if (document.activeElement !== $("out")) $("out").scrollLeft = $("out").scrollWidth;      // the end of the path says more
  $("out").title = f.path;
  $("folder-note").textContent = f.note || (/^(~|\/|[A-Za-z]:)/.test($("out").value.trim()) ? "" : "Full path: " + f.path);
  const ok = p.send_rows > 0 && f.writable && !blocked;
  start.disabled = !ok;
  start.textContent = p.send_rows ? `Make ${plural(p.send_images, "image")}` : "Make images";
  test.disabled = !ok; test.classList.toggle("hidden", p.send_rows <= 3);
}
async function start(first, confirmed) {
  $("btn-start").disabled = $("btn-test").disabled = true;
  try {
    await api("/api/start", {...form(), first: first || null, confirm_other_batch: !!confirmed});
    S.running = true;
    openBatch($("out").value);
  } catch (e) {
    if (e.message === "CONFIRM_OTHER_BATCH") {
      if (await ask("Add to the batch in this folder?", S.plan ? S.plan.folder.warning : "", "Add to it")) return start(first, true);
    } else fail(e);
    plan();
  }
}

// ---------------------------------------------------------------- styles
function openStyles(current, onPick, extra) {
  S.picking = {current, onPick, extra, group: "all"};
  $("s-search").value = ""; $("d-style").showModal(); renderStyles();
  loadPrices().then(() => { if ($("d-style").open) renderStyles(); renderSettings(); });
}
function renderStyles() {
  const p = S.picking, q = $("s-search").value.trim().toLowerCase();
  const groups = [["all", "All"], ["any", "Any look"], ["photo", "Photo"], ["art", "Art"], ["square", "Square"], ["wide", "Wide"], ["tall", "Tall"]];
  $("s-filters").innerHTML = groups.map(([k, t]) => `<button class="chip ${p.group === k ? "on" : ""}" data-act="s-group" data-v="${k}">${t}</button>`).join("");
  const list = S.styles.filter((s) => (p.group === "all" || s.group === p.group || s.shape === p.group) && (!q || (s.title + " " + s.name + " " + s.size).toLowerCase().includes(q)));
  const items = list.map((s) => ({key: s.name, html: `<button class="scard ${s.name === p.current ? "on" : ""}" data-act="s-pick" data-v="${esc(s.name)}">${stylePic(s)}<b>${esc(s.title)}</b><small>${esc(s.size)}${price(s.name) ? " · " + esc(price(s.name)) : ""}<br>${esc(s.name)}</small></button>`}));
  if (p.extra && p.group === "all" && !q) items.unshift({key: " extra", html: `<button class="scard ${p.current ? "" : "on"}" data-act="s-pick" data-v="">${stylePic(styleInfo(S.style))}<b>Same as in the settings</b><small>Now ${esc(styleInfo(S.style).title)}</small></button>`});
  patch($("s-grid"), items);
  if (!items.length) { $("s-grid")._items = null; $("s-grid").innerHTML = '<p class="hint">No such style.</p>'; }
}

// ---------------------------------------------------------------- folders
async function pickFolder(title, startAt, onPick, batchOnly) {
  const n = await api("/api/pick-folder", {path: startAt});
  if (n.native) { if (n.path) await onPick(n.path); return; }
  S.browse = {onPick, batchOnly};
  $("br-title").textContent = title; $("br-new").classList.toggle("hidden", !!batchOnly); $("br-ok").textContent = batchOnly ? "Open" : "Choose";
  await browse(startAt); $("d-browse").showModal();
}
async function browse(path) {
  const d = await api("/api/browse", {path});
  Object.assign(S.browse, {path: d.path, label: d.label, parent: d.parent});
  $("br-path").value = d.label; $("br-up").disabled = !d.parent;
  $("br-places").innerHTML = d.places.map((p) => `<button class="chip ${p.path === d.path ? "on" : ""}" data-act="br-go" data-path="${esc(p.path)}">${esc(p.name)}</button>`).join("");
  $("br-list").innerHTML = d.folders.map((f) => `<button data-act="br-go" data-path="${esc(f.path)}"><span>${esc(f.name)}</span>${f.batch ? "<em>batch</em>" : ""}</button>`).join("") || `<p>${esc(d.error || "No folders here.")}</p>`;
  $("br-list").scrollTop = 0;
  $("br-ok").disabled = S.browse.batchOnly ? !d.batch : !d.writable;
}

// ---------------------------------------------------------------- a batch
const PROBLEMS = ["censored", "failed", "rejected", "uncertain", "lost"];
const WORD = {done: "Done", running: "Being made", sending: "Sending", pending: "Waiting", stalled: "Slow", skipped: "Skipped",
  censored: "Blocked", failed: "Failed", rejected: "Refused", uncertain: "Not sure", lost: "Lost"};
const bucket = (s) => s === "done" ? "done" : PROBLEMS.includes(s) ? "problems" : s === "skipped" ? "skipped" : s === "pending" ? "waiting" : "progress";
function openBatch(label) {
  Object.assign(S, {rows: new Map(), version: 0, filter: "all", search: "", shown: PAGE, drafts: {}, rest: null, restKey: "", attAll: false, d: null, stopping: false, batch: label});
  $("search").value = ""; $("gallery")._items = null; $("gallery").innerHTML = ""; $("att-list")._items = null; $("att-list").innerHTML = "";
  setHtml($("status"), ""); $("attention").classList.add("hidden"); $("empty").classList.add("hidden");
  $("b-title").textContent = baseName(label); $("b-folder").textContent = label;
  show("batch"); poll();
}
async function openFolder(path) {
  const d = await api("/api/open-batch", {out_dir: path});
  if (d.route && d.route !== S.route) { S.route = d.route; refreshAccount(); }
  openBatch(d.label || path);
  const c = d.counts || {};
  // jobs that were already sent only have to be collected: free, so no question is needed
  if (!S.running && !c.pending && (c.running || c.stalled)) resume().catch(fail);
}
function poll() { clearTimeout(S.poll); tick(); }
async function tick() {
  let d;
  const batch = S.batch;
  try { d = await api("/api/progress", {since: S.version}); }
  catch (e) {
    if (S.view === "batch") setHtml($("status"), `<b class="head">${esc(e.message)}</b>`);
    S.poll = setTimeout(tick, 5000); return;
  }
  if (d.close && !S.answer) ACT.quit().catch(fail);        // the app window was closed during a batch
  if (batch !== S.batch) return;
  if (d.full) S.rows = new Map();
  for (const r of d.rows) S.rows.set(r.row, r);
  const ended = S.running && !d.running && S.version;
  S.version = d.version; S.running = d.running; S.d = d;
  if (!d.running) S.stopping = false;
  if (ended) { finished(d); refreshAccount(); }
  if (S.view === "batch") {
    if (d.out_dir) { $("b-title").textContent = baseName(d.out_dir); $("b-folder").textContent = d.out_dir; }
    renderBatch(d.rows.length || d.full);
  } else if (S.view === "home") renderNow();
  if (S.view === "batch" || d.running) { clearTimeout(S.poll); S.poll = setTimeout(tick, d.running ? 1500 : 6000); }
}
function finished(d) {
  if (S.notify && document.hidden && window.Notification && Notification.permission === "granted")
    new Notification("ClipCloud Batch", {body: `${baseName(d.out_dir)}: ${d.counts.done || 0} of ${d.total - (d.counts.skipped || 0)} done`});
  if (S.view === "edit") plan();
}
function renderBatch(rowsChanged) { renderStatus(S.d); renderFilters(); if (rowsChanged) { renderAttention(); renderGallery(); } $("log").textContent = (S.d.log || []).join("\n"); if (S.look) renderLook(); }
function renderStatus(d) {
  const c = d.counts || {}, total = Math.max(0, (d.total || 0) - (c.skipped || 0)), done = c.done || 0;
  const prob = PROBLEMS.reduce((a, k) => a + (c[k] || 0), 0), wait = c.pending || 0, run = (c.running || 0) + (c.sending || 0), slow = c.stalled || 0;
  const open = wait + run + slow, pct = (x) => total ? 100 * x / total : 0, stop = d.stop || {};
  let head = "", text = "", btn = "";
  const spent = d.spent && d.spent !== "$0" ? `Spent ${d.spent}` : "";
  if (d.running) {
    const test = d.held === "test" && d.part;
    head = test ? `Test: ${d.part.done} of ${d.part.total} rows done` : `${done} of ${total} done`;
    text = [run ? run + " being made" : "", wait ? wait + " waiting" : "", d.eta ? left(d.eta) : (run ? "an image takes 1 to 15 minutes" : ""), spent].filter(Boolean).join(" · ");
    if (window.Notification && Notification.permission !== "denied" && !S.notify && !S.app) btn += '<button data-act="notify">Tell me when done</button>';
    btn += `<button data-act="stop" ${S.stopping ? "disabled" : ""}>${S.stopping ? "Stopping…" : "Stop"}</button>`;
    document.title = `${done}/${total} · ClipCloud Batch`;
  } else if (!open) {
    head = prob ? `${done} of ${total} done, ${plural(prob, "row")} with a problem` : `Done: ${plural([...S.rows.values()].reduce((a, r) => a + r.files.length, 0), "image")}`;
    text = spent;
    document.title = (prob ? "Finished" : "✓ Done") + " · ClipCloud Batch";
  } else {
    const rest = S.rest && S.rest.rows === wait ? S.rest : null, test = d.held === "test" && !stop.kind;
    const panel = '<a href="https://clipcloud.cliplabs.top/panel/" target="_blank" rel="noopener">Top up</a>';
    head = test ? `The first ${total - open} of ${total} rows are ready` : stop.kind === "balance" ? "The balance is used up" : stop.kind === "key" ? "The key stopped working"
      : stop.kind === "network" ? "No connection" : `${done} of ${total} done, ${plural(open, "row")} left`;
    const outOfFree = freeKey() && !S.account.free_left;
    text = test ? "Check the pictures, then make the rest." : stop.kind === "balance" || outOfFree ? `${plural(wait, "row")} wait. ${panel} or continue tomorrow with free images.`
      : stop.kind === "key" ? esc(stop.reason) : stop.kind === "network" ? "Check the internet connection, then continue. Nothing is lost."
      : stop.kind && stop.kind !== "user" ? esc(stop.reason) : d.held === "free" ? `${plural(wait, "row")} wait for more free images. ${panel} or continue tomorrow.`
      : d.held === "cap" ? `${plural(wait, "row")} are over the spending limit.` : !wait ? "They were sent before and only need to be collected." : "";
    if (spent) text += (text ? " " : "") + spent + ".";
    const cost = rest ? (freeKey() ? "" : rest.total_text ? " · " + rest.total_text : "") : "";
    const label = stop.kind === "key" ? "" : !wait ? "Collect the images" : `Make ${test ? "the other " : ""}${plural(freeOnly() && rest ? Math.min(rest.images, S.account.free_left) : (rest ? rest.images : wait), rest ? "image" : "row")}${cost}`;
    if (stop.kind === "key") btn += '<button data-act="key">Change the key</button>';
    if (d.can_edit && S.table && wait) btn += '<button data-act="edit-waiting">Change the waiting rows</button>';
    btn += stop.kind === "key" ? '<button class="primary" data-act="resume">Continue</button>' : outOfFree && wait ? "" : `<button class="primary" data-act="resume">${esc(label)}</button>`;
    document.title = "Paused · ClipCloud Batch";
    loadRest(wait);
  }
  setHtml($("status"), `<div class="top"><div><b class="head">${head}</b><p>${text}</p></div>${btn}</div><div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="${total}" aria-valuenow="${done}"><i class="b-ok"></i><i class="b-bad"></i><i class="b-run"></i></div>`);
  const bars = document.querySelectorAll("#status .progress i");
  [done, prob, run].forEach((x, i) => { bars[i].style.width = pct(x) + "%"; });
}
async function loadRest(wait) {
  if (!wait || !(S.account && S.account.ok)) return;
  const key = S.batch + "|" + wait + "|" + S.route + "|" + S.account.usd;
  if (S.restKey === key) return;
  S.restKey = key;
  try { S.rest = await api("/api/rest", {route: S.route}); if (S.view === "batch" && S.d && !S.d.running) renderStatus(S.d); } catch (e) { S.rest = null; }
}
function renderFilters() {
  const n = {all: 0, done: 0, progress: 0, waiting: 0, problems: 0, skipped: 0};
  for (const r of S.rows.values()) { n.all++; n[bucket(r.state)]++; }
  if (S.filter !== "all" && !n[S.filter]) { S.filter = "all"; renderGallery(); }
  const names = [["all", "All"], ["done", "Done"], ["progress", "Being made"], ["waiting", "Waiting"], ["problems", "Problems"], ["skipped", "Skipped"]];
  setHtml($("filters"), names.filter(([k]) => k === "all" || n[k]).map(([k, t]) => `<button class="chip ${S.filter === k ? "on" : ""}" data-act="filter" data-v="${k}">${t} ${n[k]}</button>`).join(""));
}
// Asking about a job again helps when it got lost or its images were not saved, not when ClipCloud said it failed.
const canRecheck = (r) => !!r.job && (r.state === "lost" || (r.state === "failed" && /saved|not an image|download/i.test(r.error)));
function renderAttention() {
  const rows = [...S.rows.values()].filter((r) => PROBLEMS.includes(r.state)).sort((a, b) => a.row - b.row);
  $("attention").classList.toggle("hidden", !rows.length);
  if (!rows.length) return;
  $("att-title").textContent = plural(rows.length, "row") + (rows.length === 1 ? " needs" : " need") + " your decision";
  const failed = rows.filter((r) => ["failed", "rejected"].includes(r.state) && !canRecheck(r)), again = rows.filter(canRecheck);
  setHtml($("att-bulk"), (failed.length > 1 ? `<button data-act="bulk-send">Send ${failed.length} failed rows again</button>` : "") +
    (again.length > 1 ? `<button data-act="bulk-check">Check ${again.length} rows again, free</button>` : ""));
  const shown = S.attAll ? rows : rows.slice(0, 3);
  patch($("att-list"), shown.map((r) => {
    let text, buttons, field = "";
    const check = `<button class="primary" data-act="recheck" data-row="${r.row}">Check again, free</button>`;
    const send = (pay) => `<button data-act="resend" data-row="${r.row}" ${pay ? 'data-pay="1"' : ""}>Send again</button>`;
    if (r.state === "censored") {
      const words = (r.hint.match(/often cause it: (.*)\.$/) || [])[1];
      text = "The content filter stopped this prompt. You did not pay for it." + (words ? " Possible reason: " + words + "." : "") + " Change the text and send it again.";
      field = `<textarea rows="1" data-draft="${r.row}" aria-label="New prompt for row ${r.row}"></textarea>`;
      buttons = `<button class="primary" data-act="resend" data-row="${r.row}">Send</button>`;
    } else if (r.state === "uncertain") {
      text = "The connection broke while this row was being sent. ClipCloud may have made and charged it. You can check the history in the ClipCloud panel.";
      buttons = send(true);
    } else if (r.state === "lost") {
      text = "ClipCloud keeps answering with an error about this image. It may still come.";
      buttons = check + send(true);
    } else {
      text = r.error || "The image was not made.";
      buttons = (canRecheck(r) ? check : "") + send(false);
    }
    return {key: r.row, html: `<div class="att" data-row="${r.row}"><div><b class="${r.state === "failed" || r.state === "rejected" ? "" : "soft"}">Row ${r.row}. ${WORD[r.state]}</b>${field || `<p class="q">${esc(r.prompt)}</p>`}<p class="hint">${esc(text)}</p></div><div class="a-btns">${buttons}</div></div>`,
      ready: (el) => { const t = el.querySelector("textarea"); if (t) { t.value = S.drafts[r.row] ?? r.prompt; requestAnimationFrame(() => grow(t)); } }};
  }));
  $("att-more").classList.toggle("hidden", rows.length <= 3);
  $("att-more").textContent = S.attAll ? "Show less" : `Show all ${rows.length}`;
}
function visible() {
  const q = S.search.trim().toLowerCase();
  return [...S.rows.values()].sort((a, b) => a.row - b.row).filter((r) => (S.filter === "all" || bucket(r.state) === S.filter) && (!q || r.prompt.toLowerCase().includes(q) || r.files.some((f) => f.toLowerCase().includes(q))));
}
function renderGallery() {
  const rows = visible(), items = [], list = S.mode === "list";
  const part = rows.slice(0, S.shown);
  for (const r of part) {
    const word = WORD[r.state], b = bucket(r.state), note = r.state === "done" || b === "skipped" ? r.error : "";
    if (list) {
      items.push({key: "l" + r.row, html: `<div class="lrow"><span class="n">${r.row}</span><div class="pics">${r.files.map((f) => `<button data-act="look" data-row="${r.row}" data-f="${esc(f)}" aria-label="Open the picture of row ${r.row}"><img src="${esc(picUrl("thumb", f))}" alt="" loading="lazy"></button>`).join("")}</div>
        <p>${esc(r.prompt) || '<span class="hint">Empty</span>'}${note ? `<br><span class="hint">${esc(note)}</span>` : ""}</p><span class="hint">${esc(styleInfo(r.style).title)}</span><span class="st-${b === "problems" || b === "skipped" ? "prob" : b === "done" ? "done" : b === "waiting" ? "wait" : "run"}">${word}</span></div>`});
      continue;
    }
    const cap = `<span class="cap"><i>${r.row}</i> ${esc(r.prompt)}</span>`, busy = b === "progress";
    r.files.forEach((f, i) => items.push({key: "f" + f, html: `<button class="tile ${busy && !i ? "busy" : ""}" data-act="look" data-row="${r.row}" data-f="${esc(f)}"><span class="pic"><img src="${esc(picUrl("thumb", f))}" alt="${esc(r.prompt)}" loading="lazy">${i === 0 && r.state !== "done" ? `<span class="badge">New one: ${word.toLowerCase()}</span>` : ""}</span>${cap}${note && !i ? `<span class="hint">${esc(note)}</span>` : ""}</button>`}));
    if (!r.files.length) items.push({key: "w" + r.row, html: `<div class="tile ${busy ? "busy" : ""}"><span class="pic">${word}</span>${cap}${b === "skipped" ? `<span class="hint">${esc(note)}</span>` : r.state === "stalled" ? '<span class="hint">Not ready after 30 minutes. It is checked again when you continue.</span>' : ""}</div>`});
  }
  $("gallery").classList.toggle("list", list);
  patch($("gallery"), items);
  $("gallery").classList.toggle("hidden", !items.length);
  $("empty").classList.toggle("hidden", !!items.length); $("empty").textContent = S.search ? "Nothing found." : "No rows here.";
  $("more").classList.toggle("hidden", rows.length <= S.shown); $("more").textContent = `Show more (${rows.length - S.shown} rows left)`;
}
async function resume() {
  S.stopping = false;
  await api("/api/resume", {route: S.route, free_only: freeOnly() && !!(S.d && S.d.counts.pending), post_concurrency: +$("post").value || 5});
  S.running = true; poll();
}
async function retry(body) {
  const d = await api("/api/retry", body);
  for (const n of d.rows) delete S.drafts[n];
  toast((body.mode === "recheck" ? "Checking " : "Sent again: ") + plural(d.rows.length, "row") + (d.refused.length ? ". Not sent: " + d.refused.join("; ") : ""));
  S.running = true; poll();
}

// ---------------------------------------------------------------- one picture
const pictures = () => visible().flatMap((r) => r.files.map((f) => ({f, row: r.row})));
function look(f, row) {
  S.look = {f, row, style: null, draft: null};
  if (!$("d-view").open) $("d-view").showModal();
  renderLook(); loadPrices().then(() => S.look && renderLook());
}
function renderLook() {
  const v = S.look, r = S.rows.get(v.row);
  if (!r) return;
  const all = pictures(), i = all.findIndex((x) => x.f === v.f);
  const src = picUrl("files", v.f);
  if ($("lb-img").getAttribute("src") !== src) $("lb-img").src = src;
  $("lb-pos").textContent = `Row ${r.row}` + (all.length > 1 && i >= 0 ? ` · picture ${i + 1} of ${all.length}` : "");
  $("lb-file").textContent = v.f;
  document.querySelectorAll("#d-view .nav").forEach((b) => b.classList.toggle("hidden", all.length < 2));
  if (document.activeElement !== $("lb-prompt")) $("lb-prompt").value = v.draft ?? r.prompt;
  const s = styleInfo(v.style || r.style), p = price(s.name), busy = r.state !== "done";
  setHtml($("lb-style"), stylePic(s) + `<span>${esc(s.title)}<small>${esc(s.size)}</small></span>`);
  $("lb-again").disabled = busy;
  $("lb-again").textContent = busy ? (bucket(r.state) === "problems" ? "See the problem list" : "A new version is being made") : (r.count > 1 ? `Make ${r.count} again` : "Make again") + (p && !freeKey() ? " · " + p + (r.count > 1 ? " each" : "") : "");
}
function step(n) {
  const all = pictures(); if (!all.length) return;
  const i = all.findIndex((x) => x.f === S.look.f), x = all[(i + n + all.length) % all.length];
  look(x.f, x.row);
}
async function makeAgain() {
  const v = S.look, r = S.rows.get(v.row), text = $("lb-prompt").value.trim();
  if (!text) throw new Error("Write a prompt first.");
  await retry({rows: [v.row], mode: "again", prompts: text !== r.prompt ? {[v.row]: text} : {}, styles: v.style ? {[v.row]: v.style} : {}});
  v.draft = null; v.style = null;
}

// ---------------------------------------------------------------- actions
const ACT = {
  replan: () => { setHtml($("price"), '<p class="hint">Asking for the price…</p>'); return plan(); },
  home: goHome,
  key: openKey,
  menu: () => { const h = $("menu").classList.toggle("hidden"); $("menu-btn").setAttribute("aria-expanded", !h); },
  quit: async () => {
    if (S.running && !await ask("Quit while images are being made?", "Images already sent are finished by ClipCloud. Open the batch later to collect them and send the rest.", "Quit")) return;
    await api("/api/quit"); clearTimeout(S.poll);
    document.body.innerHTML = `<main><p class="empty">${S.app ? "Closing. Requests on the way are being saved…" : "ClipCloud Batch is closed. You can close this tab."}</p></main>`;
  },
  "show-batch": () => { show("batch"); poll(); },
  "open-folder-dialog": () => pickFolder("Open a batch folder", "~/Pictures/ClipCloud Batch", openFolder, true),
  "forget-key": async () => {
    const r = await api("/api/forget-key", {route: $("k-route").value}); $("d-key").close();
    S.routes = (await api("/api/state")).routes.filter((x) => !x.disabled);
    await refreshAccount(); toast(r.still_found ? "The saved key is removed. A key from the environment is still used." : "The key is removed from this computer.");
  },
  paste: () => loadTable({text: $("paste").value}),
  "choose-file": () => $("file").click(),
  example: () => loadTable({example: true}),
  "open-batch": (t) => openFolder(t.dataset.path),
  "forget-batch": async (t) => { await api("/api/forget-recent", {path: t.dataset.path}); renderRecent((await api("/api/state")).recent); toast("Removed from the list. The files are kept."); },
  columns: () => { fillColumns(); $("d-columns").showModal(); },
  "add-row": addRow,
  "row-del": (t) => removeRow(+t.dataset.row),
  "row-more": (t) => { const n = +t.dataset.row; S.open.has(n) ? S.open.delete(n) : S.open.add(n); t.blur(); preview(); },
  "more-prompts": () => { S.limit += PAGE; return preview(); },
  "only-bad": () => { S.onlyBad = !S.onlyBad; S.limit = PAGE; return preview(); },
  "unknown-default": () => { S.unknownDefault = true; changed(true); },
  "unknown-skip": () => { S.unknownDefault = false; changed(true); },
  "one-style": () => { S.oneStyle = true; for (const e of Object.values(S.edits)) delete e.style; changed(true); },
  "own-styles": () => { S.oneStyle = false; changed(true); },
  "pick-default": () => openStyles(S.style, (v) => { S.style = v; savePrefs({style: v}); renderSettings(); changed(true); }),
  "pick-row": (t) => { const n = +t.dataset.row, r = S.preview.rows.find((x) => x.row === n); openStyles(r.own && !S.oneStyle ? r.style : "", (v) => { edit(n, "style", v); if (!v && S.oneStyle) delete S.edits[n].style; changed(true); }, true); },
  "s-group": (t) => { S.picking.group = t.dataset.v; renderStyles(); },
  "s-pick": (t) => { const f = S.picking.onPick; $("d-style").close(); f(t.dataset.v); },
  "count-down": () => { $("count").value = Math.max(1, count() - 1); changed(); },
  "count-up": () => { $("count").value = Math.min(10, count() + 1); changed(); },
  "choose-out": () => pickFolder("Where to save the images", $("out").value, (p) => { $("out").value = p; S.outTouched = true; changed(true); }),
  "fresh-folder": () => { $("out").value = S.plan.folder.fresh; S.outTouched = true; changed(true); },
  "open-made": () => openFolder($("out").value),
  "br-go": (t) => browse(t.dataset.path),
  "br-up": () => browse(S.browse.parent),
  "br-new": () => { const i = $("br-path"); i.value = S.browse.label.replace(/[\\/]$/, "") + "/New folder"; i.focus(); i.setSelectionRange(i.value.length - 10, i.value.length); $("br-ok").disabled = false; },
  "br-ok": async () => { const p = $("br-path").value; await S.browse.onPick(p); $("d-browse").close(); },
  start: () => start(),
  test: () => start(3),
  stop: async () => { S.stopping = true; renderStatus(S.d); await api("/api/stop"); },
  resume,
  notify: async () => { S.notify = await Notification.requestPermission() === "granted"; if (!S.notify) toast("The browser does not allow notifications for this page."); renderStatus(S.d); },
  "edit-waiting": () => { show("edit"); changed(true); },
  "open-folder": () => api("/api/open", {what: "folder"}),
  "open-results": () => api("/api/open", {what: "results"}),
  filter: (t) => { S.filter = t.dataset.v; S.shown = PAGE; renderFilters(); renderGallery(); },
  more: () => { S.shown += PAGE; renderGallery(); },
  "att-more": () => { S.attAll = !S.attAll; renderAttention(); },
  recheck: (t) => retry({rows: [+t.dataset.row], mode: "recheck"}),
  "bulk-check": () => retry({rows: [...S.rows.values()].filter(canRecheck).map((r) => r.row), mode: "recheck"}),
  "bulk-send": async () => {
    const rows = [...S.rows.values()].filter((r) => ["failed", "rejected"].includes(r.state) && !canRecheck(r)).map((r) => r.row);
    if (await ask(`Send ${plural(rows.length, "row")} again?`, "Each row is a new request at the usual price.", "Send again")) await retry({rows, mode: "resend"});
  },
  resend: async (t) => {
    const n = +t.dataset.row, r = S.rows.get(n), box = document.querySelector(`[data-draft="${n}"]`);
    if (t.dataset.pay && !await ask(`Send row ${n} again?`, "If the first request did reach ClipCloud, you pay for this image twice.", "Send again")) return;
    if (r.state === "censored" && box.value.trim() === r.prompt) { box.focus(); throw new Error("Change the prompt first. The same text is blocked again."); }
    await retry({rows: [n], mode: "resend", prompts: box ? {[n]: box.value} : {}, confirm_pay_again: !!t.dataset.pay});
  },
  look: (t) => look(t.dataset.f, +t.dataset.row),
  "lb-prev": () => step(-1),
  "lb-next": () => step(1),
  "lb-open": () => api("/api/open", {what: "file", path: S.look.f}),
  "lb-reveal": () => api("/api/open", {what: "file", path: S.look.f, reveal: true}),
  "lb-copy": async () => { const t = $("lb-prompt"); try { await navigator.clipboard.writeText(t.value); } catch (e) { t.select(); document.execCommand("copy"); } toast("Copied."); },
  "pick-view": () => { const r = S.rows.get(S.look.row); openStyles(S.look.style || r.style, (v) => { S.look.style = v; renderLook(); }); },
  again: makeAgain,
  "close-dialog": (t) => t.closest("dialog").close(),
  "c-yes": () => answer(true),
  "c-no": () => answer(false),
};
document.addEventListener("click", async (ev) => {
  if (!ev.target.closest("#menu-btn")) { $("menu").classList.add("hidden"); $("menu-btn").setAttribute("aria-expanded", "false"); }
  if (ev.target.tagName === "DIALOG") {              // a click beside the dialog closes it
    const b = ev.target.getBoundingClientRect();
    if (ev.detail && (ev.clientX < b.left || ev.clientX > b.right || ev.clientY < b.top || ev.clientY > b.bottom)) ev.target.close();
    return;
  }
  const t = ev.target.closest("[data-act]");
  if (!t || t.disabled || !ACT[t.dataset.act]) return;
  if (t.closest("form") && t.type !== "submit") ev.preventDefault();
  try { await ACT[t.dataset.act](t); } catch (e) { fail(e); }
});
$("d-confirm").addEventListener("close", () => answer(false));
$("d-view").addEventListener("close", () => { S.look = null; $("lb-img").removeAttribute("src"); });
const guarded = (f) => async (e) => { try { await f(e); } catch (err) { fail(err); } };

$("key-form").addEventListener("submit", async (e) => {
  e.preventDefault(); $("k-err").textContent = ""; $("k-save").disabled = true; $("k-save").textContent = "Checking…";
  try { await useKey($("k-route").value, $("k-key").value.trim(), $("k-remember").checked); $("d-key").close(); toast("Connected."); }
  catch (err) { $("k-err").textContent = err.message; }
  $("k-save").disabled = false; keyHelp();
});
$("connect-form").addEventListener("submit", async (e) => {
  e.preventDefault(); const b = e.target.querySelector("button"), v = $("connect-key").value.trim(); $("connect-err").textContent = ""; b.disabled = true; b.textContent = "Checking…";
  try { await useKey(routeOfKey(v) || "direct", v, true); $("connect-key").value = ""; toast("Connected. The key is saved on this computer."); }
  catch (err) { $("connect-err").textContent = err.message; }
  b.disabled = false; b.textContent = "Connect";
});
$("k-route").onchange = keyHelp;
$("k-key").oninput = () => { const r = routeOfKey($("k-key").value.trim()); if (r) $("k-route").value = r; keyHelp(); };
$("paste").oninput = () => {
  const v = $("paste").value, n = v.split("\n").filter((x) => x.trim()).length;
  $("paste-go").disabled = !n; $("paste-go").textContent = n && !v.includes("\t") ? `Continue with ${plural(n, "prompt")}` : "Continue";
};
$("paste").onkeydown = (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && !$("paste-go").disabled) $("paste-go").click(); };
$("file").onchange = guarded(async () => { const f = $("file").files[0]; $("file").value = ""; await readFile(f); });
$("map-row").onchange = (e) => { S.mapping[e.target.dataset.f] = e.target.value || null; changed(true); };
$("sheet").onchange = guarded(rereadTable); $("has-header").onchange = guarded(rereadTable);
$("plist").addEventListener("input", (e) => {
  const k = e.target.dataset.k; if (!k) return;
  if (k === "prompt") grow(e.target);
  edit(+e.target.closest(".prow").dataset.row, k, e.target.value);
});
$("plist").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.target.dataset.k !== "prompt") return;
  e.preventDefault();
  const next = e.target.closest(".prow").nextElementSibling, t = next && next.querySelector("textarea");
  if (t) t.focus(); else addRow();
});
$("plist").addEventListener("focusout", () => setTimeout(() => { if (S.preview && !$("plist").contains(document.activeElement)) changed(); }, 60));
for (const id of ["count", "negative", "cap"]) $(id).addEventListener("input", () => changed());
$("count").addEventListener("change", () => { $("count").value = count(); });
$("post").onchange = () => savePrefs({post: +$("post").value || 5});
$("names").onchange = () => { savePrefs({names: $("names").value}); };
$("out").addEventListener("input", () => { S.outTouched = true; changed(); });
$("fmt").onclick = (e) => { const v = e.target.dataset.v; if (v) { S.fmt = v; seg("fmt", v); savePrefs({format: v}); } };
$("view").onclick = (e) => { const v = e.target.dataset.v; if (v) { S.mode = v; seg("view", v); savePrefs({view: v}); renderGallery(); } };
$("search").oninput = () => { S.search = $("search").value; S.shown = PAGE; renderGallery(); };
$("s-search").oninput = renderStyles;
$("br-path").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); browse($("br-path").value).catch(fail); } };
$("att-list").addEventListener("input", (e) => { if (e.target.dataset.draft) { S.drafts[e.target.dataset.draft] = e.target.value; grow(e.target); } });
$("att-list").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.dataset.draft) { e.preventDefault(); e.target.closest(".att").querySelector("button").click(); } });
$("lb-prompt").oninput = () => { if (S.look) S.look.draft = $("lb-prompt").value; };
$("d-view").addEventListener("keydown", (e) => {
  if (e.target.tagName === "TEXTAREA") return;
  if (e.key === "ArrowLeft") step(-1); if (e.key === "ArrowRight") step(1);
});
let dragDepth = 0;
const hasFile = (e) => e.dataTransfer && [...e.dataTransfer.types].includes("Files");
document.addEventListener("dragenter", (e) => { if (hasFile(e)) { e.preventDefault(); dragDepth++; $("dropzone").classList.toggle("hidden", S.view === "batch"); } });
document.addEventListener("dragleave", () => { if (dragDepth && !--dragDepth) $("dropzone").classList.add("hidden"); });
document.addEventListener("dragover", (e) => { if (hasFile(e)) e.preventDefault(); });
document.addEventListener("drop", guarded(async (e) => { if (!hasFile(e)) return; e.preventDefault(); dragDepth = 0; $("dropzone").classList.add("hidden"); if (S.view !== "batch") await readFile(e.dataTransfer.files[0]); }));
window.addEventListener("resize", () => document.querySelectorAll("#plist textarea").forEach(grow));

boot().catch(fail);
